"""Scores hunkproof on real backports from a Linux stable branch.

Every stable commit names the upstream commit it came from. The upstream patch is applied to the
stable tree as it was just before the backport, and hunkproof judges where the hunks landed. The
backport that the maintainers merged is the answer key.

    uv run python scripts/stable_benchmark.py --commits 300

The commits are fetched into .cache/stable.git, without the files that are not needed.
"""

import argparse
import re
import subprocess
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from hunkproof import check, patchfile

REPO = Path(__file__).parent.parent / ".cache/stable.git"
STABLE = "https://github.com/gregkh/linux"  # mirrors mainline and the stable branches


def git(*args):
    done = subprocess.run(["git", "-C", str(REPO), *args], check=True, capture_output=True)
    return done.stdout.decode("utf-8", "surrogateescape")


def fetch(*what):
    git("fetch", "-q", "--filter=blob:none", "--no-tags", "origin", *what)


def commits(branch, count):
    """The newest backports of a branch, as (stable commit, upstream commit)."""
    if not REPO.exists():
        REPO.mkdir(parents=True)
        git("init", "-q", "--bare")
        git("remote", "add", "origin", STABLE)
    fetch(f"--depth={count + 1}", f"+{branch}:refs/heads/{branch}")
    pairs = []
    for entry in git("log", f"-{count}", "--format=%H%n%B%x00", branch).split("\0"):
        sha, _, message = entry.strip().partition("\n")
        if match := re.search(r"commit ([0-9a-f]{40}) upstream|Upstream commit ([0-9a-f]{40})", message):
            pairs.append((sha, match[1] or match[2]))
    known = set(git("for-each-ref", "--format=%(refname:lstrip=2)", "refs/upstream").split())
    missing = sorted({upstream for _, upstream in pairs} - known)
    for i in range(0, len(missing), 100):
        fetch("--depth=2", *(f"{sha}:refs/upstream/{sha}" for sha in missing[i:i + 100]))
    return pairs


def show(revision, path):
    try:
        return git("show", f"{revision}:{path}")
    except subprocess.CalledProcessError:
        return None


def telling(lines):
    return {" ".join(x.split()) for x in lines if re.search(r"\w{3}", x) and not x.startswith("#")}


def spot(place):
    return place.name, place.label if place.name else place.after, place.comment


def score(commit):
    stable, upstream = commit
    options = "diff-tree", "-p", "--no-commit-id", "--no-renames"
    try:
        answers = {f.path: f for f in patchfile.parse(git(*options, stable))}
        patch = patchfile.parse(git(*options, upstream))
    except patchfile.PatchError:
        return []  # no text changes
    out = []
    with tempfile.TemporaryDirectory() as tmp:
        files = []
        for file_patch in patch:
            text = None
            if file_patch.path.endswith((".c", ".h")) and file_patch.path in answers and file_patch.hunks:
                text = show(f"{stable}^", file_patch.path)
            if text is None or file_patch.created or file_patch.deleted:
                continue
            target = Path(tmp) / file_patch.path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(text.encode("utf-8", "surrogateescape"))
            files.append(file_patch)
        key = {}
        for file_patch in files:
            answer = answers[file_patch.path]
            text = check.read(Path(tmp) / file_patch.path)
            applied = patchfile.apply(answer, text, 0)
            key[file_patch.path] = [(telling(change.added), place)
                                    for _, change, place in check._locate(answer, applied, text)]
        for finding in check.check(files, tmp):
            mine = telling(finding.added)
            overlaps = [(len(mine & lines) / len(mine), place)
                        for lines, place in key[finding.path]] if mine else []
            top = max((o for o, _ in overlaps), default=0)
            if top < 0.5:
                continue  # nothing to look for, or the maintainers left it out
            right = {spot(place) for overlap, place in overlaps if overlap >= top - 0.01}
            placed = finding.landed and spot(finding.landed) in right
            suggested = finding.suggested and spot(finding.suggested)[:2] in {r[:2] for r in right}
            out.append((upstream[:12], finding, None if not finding.landed else bool(placed),
                        bool(suggested), sorted(map(str, right))))
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--branch", default="linux-4.19.y")
    parser.add_argument("--commits", type=int, default=300)
    args = parser.parse_args()
    todo = commits(args.branch, args.commits)
    with ThreadPoolExecutor(8) as pool:
        results = [row for rows in pool.map(score, todo) for row in rows]
    table, hints = Counter(), Counter()
    for upstream, finding, placed, suggested, right in results:
        state = {None: "rejected by patch", True: "right place", False: "wrong place"}[placed]
        table[state, finding.verdict] += 1
        if finding.verdict in (check.WRONG, check.REJECTED):
            hints[suggested] += 1
        if placed is False or placed and finding.verdict == check.WRONG:
            print(f"{state}, judged {finding.verdict}: {upstream} {finding.path} #{finding.hunk} "
                  f"fuzz {finding.fuzz}: {finding.reason} | in {finding.landed} | answer {right}")
    print(f"\n{len(todo)} backports, {len(results)} changes with an answer")
    for (state, verdict), count in sorted(table.items()):
        print(f"{state:18} {verdict:9} {count}")
    print(f"suggested location correct: {hints[True]} of {sum(hints.values())}")


if __name__ == "__main__":
    main()
