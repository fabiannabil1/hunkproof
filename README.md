# hunkproof

**`patch` says "Hunk #4 succeeded". hunkproof tells you it went into the wrong function.**

When you port a patch to an older kernel, `patch` uses fuzz: it ignores context lines until the hunk fits somewhere. Sometimes that is a different function, a comment, or the wrong side of an `out:` label. It often still compiles.

hunkproof works out which function each hunk was written for, looks where `patch` put it, and suggests where it belongs. It works on a scratch copy and never changes your tree.

```console
$ hunkproof 50_add_susfs_in_gki-android12-5.10.patch kernel-4.19 --base kernel-5.10

fs/exec.c
  wrong    hunk #4 (line 2011, fuzz 3): written for do_execveat_common(), landed in set_binfmt()
           if (unlikely(is_su_session)) {
           -> do_execveat_common() has other code here, try __do_execve_file() near line 1921

fs/namespace.c
  wrong    hunk #9 (line 3473, fuzz 3): written for copy_mnt_ns(), landed in current_chrooted()
           copy_flags |= CL_COPY_MNT_NS;
           -> copy_mnt_ns() is here, near line 3077

fs/proc/base.c
  wrong    hunk #4 (line 2516, fuzz 3): written for before any label, landed after out:
           if (SUSFS_IS_INODE_SUS_MAP(file_inode(vma->vm_file)))
           -> proc_map_files_readdir() is here, near line 2483
...
Used by the patch, different in this tree
  open_last_lookups() does not exist here, in the original at fs/namei.c:3263  [fs/namei.c]
  struct kstat has no member mnt_id here (include/linux/stat.h:24)  [fs/stat.c]
...
129 hunks: 103 ok, 5 check, 11 wrong, 10 rejected
```

This is real output, shortened. It comes from porting [SUSFS](https://gitlab.com/simonpunk/susfs4ksu) from Android's 5.10 kernel to a 4.19 phone kernel.

## Install

You need Python 3.11 or newer, GNU `patch` and `grep`. There are no Python dependencies.

```bash
git clone https://github.com/fabiannabil1/hunkproof
uv tool install ./hunkproof
```

## Use

```bash
hunkproof fix.patch path/to/old-kernel
```

Run it on the tree **before** applying the patch. If you also have the tree the patch was written for, add `--base path/to/new-kernel`. hunkproof then reads the intended place from that source instead of guessing it from the hunk, and also compares function signatures.

| Verdict | Meaning |
|---|---|
| `wrong` | Landed in another function, in a comment, or on the wrong side of a label |
| `rejected` | `patch` found no place for it |
| `check` | Probably fine, but look at it: the function has another name here, or the surrounding code differs |
| `ok` | Right function. Only listed with `-v` |

The exit code is 1 if anything is `wrong` or `rejected`, and 2 if hunkproof could not run. `--json` prints everything for scripts, and `hunkproof --help` lists the other options.

**`ok` is not a review.** It means the code is in the right function. Whether the code is still correct on the older kernel is up to you.

## How well does it work?

Two tests, each with an answer key written by people. Counts are changes, meaning runs of added or removed lines. A hunk can hold several.

| | SUSFS, 5.10 to 4.19 | Linux 4.14 stable |
|---|---|---|
| Answer key | [A port](https://github.com/fabiannabil1/susfs-4.19-nongki) that boots on an LG V60 | 386 backports merged by the stable maintainers |
| Put in the wrong place by `patch` | 9 | 8 |
| of those, reported `wrong` | 9 | 7 |
| of those, reported `check` | 0 | 1 |
| of those, missed | **0** | **0** |
| Put in the right place by `patch` | 122 | 682 |
| of those, reported `wrong` (false alarm) | 2 | 3 |
| Suggested place was correct | 20 of 24 | 33 of 37 |

The SUSFS numbers use `--base`. Without it, one of the nine is reported as `check` instead of `wrong`.

The rules were tuned on SUSFS and on 4.19 stable, so the 4.14 column is the fairer one. Misplaced hunks are rare in stable backports, so eight is still a small sample. Repeat that test with:

```bash
uv run python scripts/stable_benchmark.py --branch linux-4.14.y --commits 400
```

## How it works

1. Each file is copied to a temporary directory and patched there with your real `patch -F3`.
2. The patched line numbers are mapped back to the original file, to see which function each change is in.
3. The intended function comes from the `--base` tree, or from the `@@ ... @@ function` text and the hunk's own lines.
4. For misplaced and rejected hunks, functions are ranked by how many of the hunk's rare lines they contain.
5. Functions and struct members used by the added code are looked up in the tree.

Function boundaries are found from braces in the first column, as in the kernel coding style. That survives macros and `#ifdef` branches that confuse real C parsers.

## Limits

- Code that does not keep function braces in the first column is not understood.
- File level code that lands between two other functions is reported as `ok`.
- Struct members are only checked when the variable's type is visible in the hunk or its function.
- Not being told about a missing function does not mean the patch will compile.

## Development

```bash
uv sync
uv run pytest
```

## License

[Apache-2.0](LICENSE)
