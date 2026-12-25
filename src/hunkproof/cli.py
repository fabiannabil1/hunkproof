import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path

from . import __version__, check, patchfile, symbols

COLOURS = {check.WRONG: "31", check.REJECTED: "35", check.CHECK: "33", check.OK: "32"}


def _paint(text, code, on):
    return f"\033[{code}m{text}\033[0m" if on else text


def _group(findings):
    """Merges changes of one hunk that have the same problem."""
    groups = {}
    for finding in findings:
        key = finding.path, finding.hunk, finding.verdict, finding.reason
        groups.setdefault(key, []).append(finding)
    return groups


def _print(findings, problems, verbose, colour):
    path = None
    for (name, hunk, verdict, reason), group in _group(findings).items():
        if verdict == check.OK and not verbose:
            continue
        if name != path:
            path = name
            print(f"\n{_paint(path, '1', colour)}")
        first = group[0]
        where = f"line {first.landed.line}" if first.landed else "not applied"
        fuzz = f", fuzz {first.fuzz}" if first.fuzz else ""
        print(f"  {_paint(f'{verdict:8}', COLOURS[verdict], colour)} hunk #{hunk} ({where}{fuzz})"
              + (f": {reason}" if reason else ""))
        print(f"           {first.first_line[:90]}")
        for suggestion in dict.fromkeys(f.suggestion for f in group if f.suggestion):
            print(f"           -> {suggestion}")
    if problems:
        print(f"\n{_paint('Used by the patch, different in this tree', '1', colour)}")
        for problem in problems:
            print(f"  {problem.detail}  [{problem.path}]")
    hunks = {}
    order = [check.OK, check.CHECK, check.WRONG, check.REJECTED]
    for finding in findings:
        key = finding.path, finding.hunk
        hunks[key] = max(hunks.get(key, check.OK), finding.verdict, key=order.index)
    count = Counter(hunks.values())
    print(f"\n{len(hunks)} hunks: " + ", ".join(f"{count[v]} {v}" for v in order))


def _json(findings, problems):
    def place(value):
        return value and {"line": value.line, "function": value.name, "after": value.after,
                          "comment": value.comment}
    return json.dumps({
        "changes": [{"path": f.path, "hunk": f.hunk, "change": f.change, "verdict": f.verdict,
                     "reason": f.reason, "written_for": f.meant, "landed": place(f.landed),
                     "fuzz": f.fuzz, "first_line": f.first_line, "suggestion": f.suggestion,
                     "suggested": place(f.suggested)} for f in findings],
        "symbols": [vars(p) for p in problems],
    }, indent=2)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="hunkproof", description="Checks that `patch` put every hunk in the function it was "
        "written for. The tree is not changed.")
    parser.add_argument("patch", help="unified diff, or - for standard input")
    parser.add_argument("tree", type=Path, help="source tree to port the patch to, without the patch")
    parser.add_argument("--base", type=Path, help="tree the patch was written for, makes the check "
                        "more precise and compares function signatures")
    parser.add_argument("-F", "--fuzz", type=int, default=3, help="as in patch -F (default 3)")
    parser.add_argument("-p", "--strip", type=int, default=1, help="as in patch -p (default 1)")
    parser.add_argument("--no-symbols", action="store_true", help="skip the search for missing functions")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("-v", "--verbose", action="store_true", help="also list hunks that are fine")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)
    try:
        for tree in filter(None, (args.tree, args.base)):
            if not tree.is_dir():
                raise patchfile.PatchError(f"{tree} is not a directory")
        raw = sys.stdin.buffer.read() if args.patch == "-" else Path(args.patch).read_bytes()
        files = patchfile.parse(raw.decode("utf-8", "surrogateescape"), args.strip)
        findings = check.check(files, args.tree, args.base, args.fuzz)
        problems = [] if args.no_symbols else symbols.compare(files, args.tree, args.base)
    except (patchfile.PatchError, OSError) as error:
        print(f"hunkproof: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(_json(findings, problems))
    else:
        _print(findings, problems, args.verbose, sys.stdout.isatty() and "NO_COLOR" not in os.environ)
    return int(any(f.verdict in (check.WRONG, check.REJECTED) for f in findings))
