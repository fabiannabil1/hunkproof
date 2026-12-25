"""Reads unified diffs and applies them with GNU patch."""

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path


class PatchError(Exception):
    pass


@dataclass
class Change:
    """A run of added and removed lines inside a hunk."""

    old_offset: int  # lines of the hunk's old side before it
    new_offset: int  # lines of the hunk's new side before it
    index: int  # position in hunk.lines
    removed: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)


@dataclass
class Hunk:
    number: int  # within the file, as patch counts them
    old_start: int
    header: str
    lines: list[str] = field(default_factory=list)

    @property
    def growth(self):
        return sum((line[0] == "+") - (line[0] == "-") for line in self.lines)

    @property
    def changes(self):
        changes, current, old, new = [], None, 0, 0
        for index, line in enumerate(self.lines):
            if line[0] == " ":
                current = None
                old, new = old + 1, new + 1
                continue
            if current is None:
                current = Change(old, new, index)
                changes.append(current)
            if line[0] == "-":
                current.removed.append(line[1:])
                old += 1
            else:
                current.added.append(line[1:])
                new += 1
        return changes


@dataclass
class FilePatch:
    path: str
    hunks: list[Hunk] = field(default_factory=list)
    created: bool = False
    deleted: bool = False


_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)")


def _path(line, strip):
    name = line[4:].split("\t")[0].strip()
    return None if name == "/dev/null" else "/".join(name.split("/")[strip:])


def parse(text, strip=1):
    files, current, old_path = [], None, None
    lines = iter(text.split("\n"))
    for line in lines:
        if line.startswith("--- "):
            old_path, current = line, None
        elif line.startswith("+++ ") and old_path:
            old, new = _path(old_path, strip), _path(line, strip)
            if not (old or new):
                raise PatchError(f"cannot read the file name in {line!r}")
            current = FilePatch(new or old, created=old is None, deleted=new is None)
            files.append(current)
            old_path = None
        elif current and (match := _HUNK.match(line)):
            hunk = Hunk(len(current.hunks) + 1, int(match[1]), match[5].rstrip())
            old, new = int(match[2] or 1), int(match[4] or 1)
            while old > 0 or new > 0:
                body = next(lines, None)
                if body is None or body[:1] not in ("", " ", "+", "-", "\\"):
                    raise PatchError(f"{current.path}: hunk #{hunk.number} is cut short")
                if body.startswith("\\"):
                    continue
                body = body or " "  # some mailers strip the space of empty context lines
                old -= body[0] != "+"
                new -= body[0] != "-"
                hunk.lines.append(body)
            current.hunks.append(hunk)
    if not files:
        raise PatchError("no changes found, is this a unified diff?")
    return files


@dataclass
class Applied:
    """What patch did with one file."""

    lines: dict[int, int]  # hunk number -> line of the new file where the hunk starts
    fuzz: dict[int, int]
    text: str  # the patched file


_RESULT = re.compile(r"Hunk #(\d+) (succeeded|FAILED) at (\d+)(?: with fuzz (\d+))?")


def _write(file_patch):
    out = [f"--- a/{file_patch.path}", f"+++ b/{file_patch.path}"]
    for hunk in file_patch.hunks:
        old = sum(line[0] != "+" for line in hunk.lines)
        new = sum(line[0] != "-" for line in hunk.lines)
        out.append(f"@@ -{hunk.old_start},{old} +{hunk.old_start},{new} @@")
        out += hunk.lines
    return "\n".join(out) + "\n"


def apply(file_patch, original, fuzz=3):
    """Applies one file's hunks to a scratch copy, exactly as `patch -F<fuzz>` would."""
    program = shutil.which("patch")
    if not program:
        raise PatchError("GNU patch is not installed")
    with tempfile.TemporaryDirectory(prefix="hunkproof-") as tmp:
        target = Path(tmp) / "file"
        target.write_bytes(original.encode("utf-8", "surrogateescape"))
        done = subprocess.run(
            [program, "--verbose", "--force", "--no-backup-if-mismatch", f"-F{fuzz}",
             "--reject-file=-", str(target)],
            input=_write(file_patch).encode("utf-8", "surrogateescape"),
            capture_output=True, cwd=tmp, env={**os.environ, "LC_ALL": "C"})
        output = done.stdout.decode(errors="replace")
        if done.returncode > 1:
            raise PatchError(f"{file_patch.path}: {output.strip()} {done.stderr.decode().strip()}")
        text = target.read_bytes().decode("utf-8", "surrogateescape")
    lines, fuzzes = {}, {}
    for match in _RESULT.finditer(output):
        if match[2] == "succeeded":
            lines[int(match[1])] = int(match[3])
            fuzzes[int(match[1])] = int(match[4] or 0)
    return Applied(lines, fuzzes, text)
