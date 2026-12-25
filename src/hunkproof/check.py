"""Compares where each change was meant to go with where patch put it."""

import re
from collections import Counter
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path

from . import patchfile
from .source import Place, Source, blank_comments, name_of

WRONG, REJECTED, CHECK, OK = "wrong", "rejected", "check", "ok"


@dataclass
class Finding:
    path: str
    hunk: int
    change: int  # which run of +/- lines in the hunk, from 1
    verdict: str
    reason: str
    meant: str | None
    landed: Place | None
    fuzz: int
    first_line: str
    suggestion: str | None = None
    suggested: Place | None = None
    added: list[str] = field(default_factory=list, repr=False)


def read(path):
    return path.read_bytes().decode("utf-8", "surrogateescape")


def _plain(line):
    return " ".join(line.split())


def _telling(line):
    """False for lines found everywhere, which say nothing about the location."""
    return bool(re.search(r"\w{3}", line)) and _plain(line) not in {
        "return 0;", "return ret;", "return err;", "goto out;", "break;", "continue;", "#endif",
        "else", "rcu_read_unlock();", "return -EFAULT;", "return -EINVAL;", "return error;"}


def _similar(a, b):
    a, b = _plain(a), _plain(b)
    return 1.0 if a == b else SequenceMatcher(None, a, b, autojunk=False).ratio()


def _neighbours(hunk, change):
    """The nearest lines of the old file above and below a change, blank ones left out."""
    above = [line[1:] for line in hunk.lines[:change.index] if line[0] != "+" and line[1:].strip()]
    rest = hunk.lines[change.index + len(change.added) + len(change.removed):]
    below = [line[1:] for line in rest if line[0] != "+" and line[1:].strip()]
    return above[::-1], below


def _is_definition(added):
    """Whether added code belongs at file level: its first statement starts in column one."""
    for line in blank_comments("\n".join(added)).split("\n"):
        if line.strip() and line[0] != "#":
            return bool(re.match(r"[A-Za-z_]", line)) and not re.match(r"\w+\s*:", line)
    return None


@dataclass
class Meant:
    """The place a hunk was written for."""

    name: str | None  # definition it belongs in, None for file level or unknown
    after: str | None = None
    certain: bool = False
    label: str | None = None
    label_known: bool = False

    def __str__(self):
        if self.name:
            return str(Place(0, self.name, None))
        return str(Place(0, None, self.after)) if self.certain else "unknown"


def meant_from_hunk(hunk, change):
    """Works out the intended function from the hunk itself.

    The text after @@ names the last definition that starts above the hunk. The change may still
    be past the end of it, so the hunk's own lines are followed from there.
    """
    name, after, certain, pending = name_of(hunk.header), None, False, []
    label, label_known = None, False
    old = [line[1:] for line in hunk.lines[:change.index] if line[0] != "+"]
    for line in blank_comments("\n".join(old)).split("\n") if old else []:
        if line.startswith("}"):
            name, after, certain, pending, label = None, name, True, [], None
        elif re.match(r"[A-Za-z_]", line) and not re.match(r"\w+\s*:", line):
            pending = [line]
            if line.rstrip().endswith("{"):
                name, certain = name_of(line.split("{")[0]) or name, True
        elif line.startswith("{") and pending:
            name, certain = name_of(" ".join(pending)) or name, True
        elif match := re.match(r" ?(\w+)\s*:(?!:)", line):
            label, label_known = match[1], True
        elif pending:
            pending.append(line)
    if not certain and _is_definition(change.added):
        return Meant(None, name, True)
    return Meant(name, after, certain, label, label_known)


def _locate(file_patch, applied, original):
    """Yields every applied change with its place in the file before patching."""
    source, growth = Source(original), 0
    for hunk in file_patch.hunks:
        if hunk.number not in applied.lines:
            continue
        start = applied.lines[hunk.number] - growth
        for change in hunk.changes:
            yield hunk, change, source.place(start + change.old_offset)
        growth += hunk.growth


def _best_line(source, first, last, above, below):
    """The line in a range where the neighbours of a change fit best, and how well they do."""
    above, below = above[:3], below[:3]
    lines = [(n, source.lines[n - 1]) for n in range(first, last + 1) if source.lines[n - 1].strip()]
    best = (0.0, None)
    for index in range(len(lines) + 1):
        score = 0.0
        for distance, text in enumerate(above):
            if _telling(text) and index - 1 - distance >= 0:
                score += max(_similar(text, lines[i][1]) / (1 + abs(index - 1 - distance - i))
                             for i in range(max(0, index - 4), index)) / (1 + distance)
        for distance, text in enumerate(below):
            if _telling(text) and index + distance < len(lines):
                score += max(_similar(text, lines[i][1]) / (1 + abs(index + distance - i))
                             for i in range(index, min(len(lines), index + 4))) / (1 + distance)
        if score > best[0]:
            line = lines[index][0] if index < len(lines) else lines[-1][0] + 1
            best = (score, line)
    return best


def _rank(source, hunk, name):
    """Scores every definition by how much of the hunk's old code is in it. Rare lines count more."""
    old = {_plain(line[1:]) for line in hunk.lines if line[0] != "+" and _telling(line[1:])}
    everywhere = Counter(_plain(line) for line in source.lines)
    scores = {}
    for span in source.spans:
        body = {_plain(line) for line in source.lines[span.first - 1:span.last]}
        if score := sum(1 / everywhere[line] for line in old & body):
            scores[span] = score + 0.5 * _similar(span.name, name)
    return scores


def suggest(source, hunk, change, meant):
    """Looks for the place the change belongs in: (explanation, place) or (None, None)."""
    above, below = _neighbours(hunk, change)
    if not meant.name:
        for span in source.find(meant.after) if meant.after else ():
            return f"file level after line {span.last}, below {meant.after}", source.place(span.last + 1)
        for text, step in [(t, 0) for t in below] + [(t, 1) for t in above]:
            matches = [n for n, line in enumerate(source.lines, 1) if _plain(line) == _plain(text)]
            if len(matches) == 1 and _telling(text):
                line = matches[0] + step
                return f"near line {line}, next to `{_plain(text)}`", source.place(line)
        return None, None

    wanted = Place(0, meant.name, None)
    same_name = source.find(meant.name)
    scores = _rank(source, hunk, meant.name)
    span = max(scores, key=scores.get, default=None)
    if same_name:
        # Older kernels often have the function, but as a wrapper around the code in question.
        own = max(same_name, key=lambda s: scores.get(s, 0))
        if span is None or scores.get(own, 0) >= 0.4 * scores[span]:
            span = own
    if span is None:
        return f"{wanted} does not exist here", None
    _, line = _best_line(source, span.open + 1, span.last, above, below)
    place = source.place(line or span.open + 1)
    if span.name == meant.name:
        return f"{wanted} is here, near line {place.line}", place
    state = "has other code here" if same_name else "does not exist here"
    return f"{wanted} {state}, try {Place(0, span.name, None)} near line {place.line}", place


def _judge(hunk, change, meant, landed, fuzz, source):
    added_definition = _is_definition(change.added)
    if fuzz and landed.comment and any(line.strip() for line in change.added):
        above, _ = _neighbours(hunk, change)
        if not (above and re.match(r"\s*(/\*|\*(?!/))", above[0])):
            return WRONG, "landed inside a comment"
    if added_definition and landed.name:
        inside = Place(0, landed.name, None)
        if meant.name != landed.name:
            return WRONG, f"adds file level code, but landed inside {inside}"
    if meant.name and landed.name != meant.name:
        # Without the original file, the hunk header may name a function that ended before it.
        if not (not meant.certain and landed.name is None and landed.after == meant.name):
            if not fuzz:
                # All context lines match: most likely the same code under another name.
                return CHECK, f"written for {meant}, landed in the same lines in {landed}"
            if landed.name and not source.find(meant.name):
                scores = _rank(source, hunk, meant.name)
                if scores and max(scores, key=scores.get).name == landed.name:
                    return CHECK, f"{meant} does not exist here, {landed} looks like the same code"
            return WRONG, f"written for {meant}, landed in {landed}"
    if not meant.name and meant.certain and landed.name and not added_definition:
        return WRONG, f"written for {meant}, landed in {landed}"
    if meant.label_known and meant.name and landed.name and meant.label != landed.label:
        known = {match[1] for span in source.find(landed.name)
                 for text in source.code[span.open:span.last]
                 if (match := re.match(r" ?(\w+)\s*:(?!:)", text))}
        if landed.label and not meant.label:
            return WRONG, f"written for before any label, landed after {landed.label}:"
        if meant.label in known:
            return WRONG, f"written for after {meant.label}:, landed before it"
    if fuzz:
        above, below = _neighbours(hunk, change)
        around = [next((source.lines[i] for i in order if 0 <= i < len(source.lines)
                        and source.lines[i].strip()), "")
                  for order in (range(landed.line - 2, landed.line - 12, -1),
                                range(landed.line - 1 + len(change.removed), landed.line + 12))]
        pairs = [(a[0], b) for a, b in zip((above, below), around) if a]
        if pairs and all(_similar(a, b) < 0.6 for a, b in pairs):
            return CHECK, "right function, but the code around it is different"
        if not meant.name and not meant.certain:
            return CHECK, "the hunk does not say which function it is for"
    return OK, ""


def check(files, tree, base=None, fuzz=3):
    """Returns a finding for every change of the patch, good or bad."""
    findings = []
    for file_patch in files:
        if file_patch.created or file_patch.deleted:
            continue
        target = Path(tree) / file_patch.path

        def finding(hunk, change, number, verdict, reason, meant=None, landed=None, used=0):
            lines = change.added or change.removed
            first = next((x for x in lines if _telling(x) and not x.startswith("#")), lines[0])
            return Finding(file_patch.path, hunk.number, number, verdict, reason,
                           str(meant) if meant else None, landed, used, _plain(first),
                           added=change.added)

        if not target.is_file():
            for hunk in file_patch.hunks:
                for number, change in enumerate(hunk.changes, 1):
                    findings.append(finding(hunk, change, number, REJECTED, "the file does not exist",
                                            meant_from_hunk(hunk, change)))
            continue

        original = read(target)
        source = Source(original)
        applied = patchfile.apply(file_patch, original, fuzz)
        places = {(hunk.number, change.index): place
                  for hunk, change, place in _locate(file_patch, applied, original)}
        origin = {}
        if base and (Path(base) / file_patch.path).is_file():
            text = read(Path(base) / file_patch.path)
            for hunk, change, place in _locate(file_patch, patchfile.apply(file_patch, text, 0), text):
                origin[hunk.number, change.index] = Meant(place.name, place.after, True, place.label, True)

        for hunk in file_patch.hunks:
            for number, change in enumerate(hunk.changes, 1):
                key = hunk.number, change.index
                meant = origin.get(key) or meant_from_hunk(hunk, change)
                if key in places:
                    used = applied.fuzz[hunk.number]
                    verdict, reason = _judge(hunk, change, meant, places[key], used, source)
                    result = finding(hunk, change, number, verdict, reason, meant, places[key], used)
                else:
                    result = finding(hunk, change, number, REJECTED, "patch found no place for it", meant)
                if result.verdict in (WRONG, REJECTED):
                    result.suggestion, result.suggested = suggest(source, hunk, change, meant)
                findings.append(result)
    return findings
