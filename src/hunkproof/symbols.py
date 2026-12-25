"""Finds functions and struct members that the patch uses but the target tree does not have."""

import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .check import read
from .source import Source, blank_comments, name_of

_KEYWORDS = {"if", "while", "for", "switch", "return", "sizeof", "typeof", "defined", "do", "else",
             "__attribute__", "asm", "case", "__typeof__", "_Alignof", "__alignof__",
             "void", "int", "long", "bool", "char", "short", "unsigned", "goto"}
_CALL = re.compile(r"(?<![\w.>])([A-Za-z_]\w*)\s*\(")
_MEMBER = re.compile(r"\b([A-Za-z_]\w*)\s*(?:->|\.)\s*([A-Za-z_]\w*)")
BATCH = 200


@dataclass
class Problem:
    kind: str  # "missing", "signature" or "member"
    name: str
    path: str  # file of the patch that uses it
    detail: str


def _search(tree, pattern):
    """Lines of the tree's C files matching an extended regular expression: (path, line number)."""
    program = shutil.which("grep")
    done = subprocess.run([program, "-rnE", "--include=*.[chS]", "-e", pattern, "."],
                          cwd=tree, capture_output=True, env={"LC_ALL": "C"})
    for line in done.stdout.decode("utf-8", "surrogateescape").splitlines():
        path, number, text = line.split(":", 2)
        yield path.removeprefix("./"), int(number), text


def _parameters(tree, path, number):
    """The parameter list of a declaration, or None when this is not one."""
    lines = read(Path(tree) / path).split("\n")[number - 1:number + 14]
    text = blank_comments("\n".join(lines))
    start = text.find("(")
    depth = 0
    for index in range(start, len(text)):
        depth += (text[index] == "(") - (text[index] == ")")
        if depth == 0:
            return [" ".join(p.split()) for p in _split(text[start + 1:index])]
    return None


def _split(text):
    parts, depth, current = [], 0, ""
    for char in text:
        depth += (char == "(") - (char == ")")
        if char == "," and depth == 0:
            parts.append(current)
            current = ""
        else:
            current += char
    return [p for p in [*parts, current] if p.strip()]


def _type(parameter):
    """A parameter without its name, so that prototypes with and without names compare equal."""
    parameter = re.sub(r"\b(__user|__maybe_unused|const|extern)\b", " ", parameter)
    words = re.findall(r"\w+|\*|\(|\)|\.\.\.|\[", parameter)
    if len([w for w in words if w[0].isalpha() or w[0] == "_"]) > 1 and re.fullmatch(r"\w+", words[-1]) \
            and words[-1] not in {"int", "long", "char", "short", "unsigned"} \
            and words[-2] not in {"struct", "union", "enum"}:
        words.pop()
    if words == ["unsigned"]:
        words = ["unsigned", "int"]
    return " ".join(words)


def _declarations(tree, names):
    """name -> {signature types: (path, line, parameters)}. Macros have the signature None."""
    found = {}
    names = sorted(names)
    for i in range(0, len(names), BATCH):
        group = "|".join(names[i:i + BATCH])
        pattern = rf"^([A-Za-z_].*[ *])?({group})[ ]*\(|^#[ \t]*define[ \t]+({group})\b|" \
                  rf"^(SYM_FUNC_START|ENTRY)\(({group})\)"
        wanted = re.compile(rf"\b({group})\b\s*(\(?)")
        for path, number, text in _search(tree, pattern):
            match = wanted.search(text)
            if not match:
                continue
            entry = found.setdefault(match[1], {})
            if text.startswith("#") or not match[2]:
                entry.setdefault(None, (path, number, None))
                continue
            lead = text[:match.start()]
            if "=" in lead or "(" in lead or "return" in lead.split():
                entry.setdefault(None, (path, number, None))
                continue
            offset = _parameters(tree, path, number)
            if offset is not None:
                entry.setdefault(tuple(map(_type, offset)), (path, number, offset))
    return found


def _tidy(name, parameters):
    return f"{name}({', '.join(parameters)})"


def _used(files):
    """What the added code calls, and what the patch itself defines."""
    calls, own = {}, set()
    for file_patch in files:
        for hunk in file_patch.hunks:
            added = "\n".join(line[1:] if line[0] == "+" else "" for line in hunk.lines)
            code = blank_comments(added)
            own.update(re.findall(r"^[ \t]*#[ \t]*define[ \t]+(\w+)", code, re.M))
            for line in code.split("\n"):
                if re.match(r"[A-Za-z_]", line) and (match := _CALL.search(line)):
                    own.add(match[1])  # a definition or declaration
                own.update(re.findall(r"\(\s*\*\s*(\w+)\s*\)\s*\(", line))  # function pointers
                if not line.startswith("#") and not re.match(r"[A-Za-z_]", line):
                    for match in _CALL.finditer(line):
                        calls.setdefault(match[1], file_patch.path)
    return {name: path for name, path in calls.items() if name not in own and name not in _KEYWORDS}


def _struct_members(tree, names):
    """struct name -> set of identifiers in its body, for structs defined exactly once."""
    found, twice = {}, set()
    group = "|".join(sorted(names))
    for path, number, text in _search(tree, rf"^struct[ \t]+({group})[ \t]*\{{"):
        name = text.split()[1].rstrip("{")
        lines = Source(read(Path(tree) / path)).code[number - 1:]
        end = next((i for i, line in enumerate(lines) if i and line.startswith("}")), len(lines))
        if name in found:
            twice.add(name)
        found[name] = set(re.findall(r"\w+", "\n".join(lines[:end]))), f"{path}:{number}"
    return {name: value for name, value in found.items() if name not in twice}


def _members_added(hunk):
    """(struct, member) pairs that the hunk adds to struct definitions."""
    struct, own = name_of(hunk.header), set()
    for line in hunk.lines:
        if match := re.match(r"struct\s+(\w+)\s*\{", line[1:]):
            struct = f"struct {match[1]}"
        elif re.match(r"[A-Za-z_}]", line[1:]):
            struct = None
        elif struct and struct.startswith("struct ") and line[0] == "+":
            if match := re.match(r"\s+[\w\s*]*[\s*](\w+)(?:\[[^]]*\])?\s*;", line[1:]):
                own.add((struct.split()[1], match[1]))
    return own


def _members_used(files, tree):
    """(struct, member) -> path, where the type of the variable is written nearby."""
    used, own = {}, set()
    for file_patch in files:
        target = Path(tree) / file_patch.path
        source = Source(read(target)) if target.is_file() and not file_patch.created else None
        for hunk in file_patch.hunks:
            code = blank_comments("\n".join(line[1:] for line in hunk.lines if line[0] != "-"))
            added = blank_comments("\n".join(line[1:] for line in hunk.lines if line[0] == "+"))
            own |= _members_added(hunk)
            scope = hunk.header + "\n" + code
            if source:
                for span in source.find(name_of(hunk.header)):
                    scope += "\n" + "\n".join(source.code[span.first - 1:span.last])
            for variable, member in set(_MEMBER.findall(added)):
                types = set(re.findall(rf"\bstruct\s+(\w+)\s+\**\s*{variable}\b", scope))
                if len(types) == 1:
                    used.setdefault((types.pop(), member), file_patch.path)
    # The patch may add the member to the struct itself.
    return {key: path for key, path in used.items() if key not in own}


def compare(files, tree, base=None):
    """Lists what the patch needs and the tree lacks. With `base`, signatures are compared too."""
    problems = []
    calls = _used(files)
    here = _declarations(tree, calls) if calls else {}
    there = _declarations(base, calls) if base and calls else {}
    for name, path in sorted(calls.items()):
        if name not in here:
            if base and name not in there:
                continue  # a local macro or function pointer, not something the kernel provides
            origin = next(iter(there.get(name, {}).values()), None)
            where = f", in the original at {origin[0]}:{origin[1]}" if origin else ""
            problems.append(Problem("missing", name, path, f"{name}() does not exist here{where}"))
        elif base and name in there and None not in here[name] and None not in there[name] \
                and not set(here[name]) & set(there[name]):
            old, new = next(iter(there[name].values())), next(iter(here[name].values()))
            problems.append(Problem("signature", name, path,
                                    f"{_tidy(name, old[2])} is {_tidy(name, new[2])} here "
                                    f"({new[0]}:{new[1]})"))
    members = _members_used(files, tree)
    if members:
        structs = {struct for struct, _ in members}
        here, there = _struct_members(tree, structs), _struct_members(base, structs) if base else {}
        for (struct, member), path in sorted(members.items()):
            if struct in here and member not in here[struct][0]:
                if base and (struct not in there or member not in there[struct][0]):
                    continue
                problems.append(Problem("member", f"{struct}.{member}", path,
                                        f"struct {struct} has no member {member} here "
                                        f"({here[struct][1]})"))
    return problems
