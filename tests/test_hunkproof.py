import difflib
import json
import re

import pytest

from hunkproof import check, cli, patchfile, symbols
from hunkproof.source import Source, name_of

# The same small file in a new kernel and in an old one.
NEW = """\
#include <linux/fs.h>

struct walk {
	int depth;
	int state;
};

static int helper(struct walk *w)
{
	return w->depth;
}

/*
 * Opens a file.
 */
static long do_open(int fd, const char *name, int flags)
{
	int ret = -EINVAL;

	if (!name)
		goto out;
	ret = lookup(fd, name, flags);
	audit(ret);
out:
	put_name(name);
	return ret;
}

int last(void)
{
	return 0;
}
"""


def edit(text, old, new):
    assert text.count(old) == 1
    return text.replace(old, new)


def diff(old, new, path="fs/open.c"):
    lines = list(difflib.unified_diff(old.split("\n"), new.split("\n"), "a/" + path, "b/" + path, lineterm=""))
    source = Source(old)
    for index, line in enumerate(lines):
        if match := re.match(r"@@ -(\d+)", line):
            above = [x for x in source.lines[:int(match[1]) - 1] if re.match(r"[A-Za-z_$]", x)]
            lines[index] = line + (" " + above[-1] if above else "")
    return "\n".join(lines) + "\n"


def run(tmp_path, patch, old, base=None, path="fs/open.c"):
    trees = []
    for name, text in (("tree", old), ("base", base)):
        if text is not None:
            file = tmp_path / name / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text)
            trees.append(tmp_path / name)
    return check.check(patchfile.parse(patch), *trees)


HOOK = diff(NEW, edit(NEW, "\taudit(ret);\n", "\taudit(ret);\n\thook_after_lookup(ret);\n"))


def test_clean_patch_is_ok(tmp_path):
    [finding] = run(tmp_path, HOOK, NEW)
    assert (finding.verdict, finding.meant, finding.landed.name) == (check.OK, "do_open()", "do_open")


def test_offset_alone_is_ok(tmp_path):
    [finding] = run(tmp_path, HOOK, "/* one\n * two\n */\n" * 30 + NEW)
    assert finding.verdict == check.OK and finding.fuzz == 0


@pytest.mark.parametrize("with_base", [True, False])
def test_wrong_function_is_found_and_the_right_one_suggested(tmp_path, with_base):
    old = edit(NEW, "\tret = lookup(fd, name, flags);\n\taudit(ret);\n", "\tret = old_lookup(name);\n")
    old = edit(old, "static int helper", "\n" * 40 + "static int helper")
    patch = HOOK.replace("\n \taudit(ret);", "\n \taudit(ret);", 1)
    [finding] = run(tmp_path, patch, old, NEW if with_base else None)
    assert finding.landed.name != "do_open"
    assert finding.verdict == check.WRONG
    assert finding.suggested.name == "do_open"


def test_landing_in_a_comment(tmp_path):
    old = edit(NEW, " * Opens a file.\n", " * Opens a file.\n" + " * More about it.\n" * 9)
    old = edit(old, "\tret = lookup(fd, name, flags);\n\taudit(ret);\nout:\n\tput_name(name);\n", "\tret = 1;\nout:\n")
    [finding] = run(tmp_path, HOOK, old)
    assert finding.verdict == check.WRONG and finding.reason == "landed inside a comment"


def test_wrong_side_of_a_label(tmp_path):
    old = edit(NEW, "\tif (!name)\n\t\tgoto out;\n\tret = lookup(fd, name, flags);\n\taudit(ret);\nout:\n",
               "out:\n\tone();\n\ttwo();\n\tthree();\n\tfour();\n")
    [finding] = run(tmp_path, HOOK, old, NEW)
    assert finding.landed.label == "out"
    assert finding.verdict == check.WRONG and "after out:" in finding.reason


def test_file_level_code_inside_a_function(tmp_path):
    patch = diff(NEW, edit(NEW, "/*\n * Opens a file.\n", "extern int hook;\n\n/*\n * Opens a file.\n"))
    old = edit(NEW, "\treturn w->depth;\n}\n\n/*\n * Opens a file.\n */\n",
               "\ta();\n\tb();\n\tc();\n\td();\n\te();\n\tf();\n\tg();\n}\n\n").replace("}\n\n", "}\n")
    [finding] = run(tmp_path, patch, old)
    assert finding.landed.name == "helper"
    assert finding.verdict == check.WRONG and "file level" in finding.reason


def test_renamed_function_is_only_a_check(tmp_path):
    [finding] = run(tmp_path, HOOK, NEW.replace("do_open", "ksys_open"))
    assert finding.verdict == check.CHECK


def test_rejected_and_missing_files(tmp_path):
    # -F0 semantics are up to patch: with changed context there is no place for the hunk.
    old = edit(NEW, "\tret = lookup(fd, name, flags);\n\taudit(ret);\n", "\tret = 1;\n")
    trees = tmp_path / "tree/fs"
    trees.mkdir(parents=True)
    (trees / "open.c").write_text(old)
    files = patchfile.parse(HOOK + HOOK.replace("open.c", "gone.c"))
    first, second = check.check(files, tmp_path / "tree", fuzz=0)
    assert first.verdict == second.verdict == check.REJECTED
    assert first.suggested.name == "do_open"
    assert second.reason == "the file does not exist"


def test_symbols(tmp_path, capsys):
    changed = edit(NEW, "\taudit(ret);\n", "\taudit(ret);\n\tw->state = notify(fd, name);\n\tgone();\n\tlast();\n")
    changed = edit(changed, "\tint ret = -EINVAL;\n", "\tint ret = -EINVAL;\n\tstruct walk *w = get();\n")
    base = NEW + "void notify(int fd, const char *name);\nvoid gone(void);\nstruct walk *get(void);\n"
    old = edit(NEW, "\tint state;\n", "") + "void notify(const char *name)\n{\n}\nstruct walk *get(void);\n"
    patch = diff(NEW, changed)
    run(tmp_path, patch, old, base)
    found = {p.name: p for p in symbols.compare(patchfile.parse(patch), tmp_path / "tree", tmp_path / "base")}
    assert {name: p.kind for name, p in found.items()} == {
        "notify": "signature", "gone": "missing", "walk.state": "member"}
    assert "notify(int fd, const char *name) is notify(const char *name) here" in found["notify"].detail

    (tmp_path / "p.patch").write_text(patch)
    code = cli.main([str(tmp_path / "p.patch"), str(tmp_path / "tree"), "--json"])
    data = json.loads(capsys.readouterr().out)
    assert code == 0 and {c["verdict"] for c in data["changes"]} <= {"ok", "check"}
    assert {s["name"] for s in data["symbols"]} == {"gone", "walk.state"}


def test_members_added_by_the_patch_are_not_missing(tmp_path):
    old = edit(NEW, "\tint state;\n", "")
    new = edit(NEW, "\treturn w->depth;\n", "\tw->state = 1;\n\treturn w->depth;\n")
    run(tmp_path, HOOK, old)
    assert symbols.compare(patchfile.parse(diff(old, new)), tmp_path / "tree") == []
    problem, = symbols.compare(patchfile.parse(diff(NEW, new)), tmp_path / "tree")
    assert problem.name == "walk.state"


def test_prototypes_without_names_compare_equal():
    named = ["int dfd", "const char __user *name", "struct kstat *stat", "u32 mask", "unsigned int flags", "void"]
    bare = ["int", "const char __user *", "struct kstat *", "u32", "unsigned", "void"]
    assert [symbols._type(p) for p in named] == [symbols._type(p) for p in bare]


@pytest.mark.parametrize("header, name", [
    ("static long do_faccessat(int dfd, const char __user *filename, int mode, int fla", "do_faccessat"),
    ("COMPAT_SYSCALL_DEFINE3(getdents, unsigned int, fd,", "COMPAT_SYSCALL_DEFINE(getdents)"),
    ("struct nameidata {", "struct nameidata"),
    ("static const struct file_operations sel_transition_ops = {", "sel_transition_ops"),
    ("static ssize_t (*const write_op[])(struct file *, char *, size_t) = {", "write_op"),
    ("static struct security_hook_list selinux_hooks[] __lsm_ro_after_init = {", "selinux_hooks"),
    ("EXPORT_SYMBOL(vfs_statx);", None),
    ("out:", None),
    ("", None),
])
def test_names(header, name):
    assert name_of(header) == name


def test_bad_input(tmp_path, capsys):
    (tmp_path / "p").write_text("hello\n")
    assert cli.main([str(tmp_path / "p"), str(tmp_path)]) == 2
    assert cli.main([str(tmp_path / "none"), str(tmp_path)]) == 2
    assert cli.main([str(tmp_path / "p"), str(tmp_path / "none")]) == 2
    (tmp_path / "p").write_text("--- a/x\n+++ b/x\n@@ -1,3 +1,3 @@\n a\n")
    assert cli.main([str(tmp_path / "p"), str(tmp_path)]) == 2
    assert "cut short" in capsys.readouterr().err
