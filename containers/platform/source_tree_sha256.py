#!/usr/bin/env python3
"""Source-tree hash of the platform images (CONT-15; containers/platform/Dockerfile).

The Dockerfile's ``source`` stage computes, inside the image::

    find pyproject.toml uv.lock src scripts -type f -print0 | LC_ALL=C sort -z \\
      | xargs -0 sha256sum | sha256sum | cut -d' ' -f1

over the files the build context lets in. This script computes the same value on the host,
so the build can declare it (build arg ``SOURCE_TREE_SHA256``, Compose variable
``PHI_SOURCE_TREE_SHA256``) and the image records whether it matches
(``/app/VERSIONS.json`` ``source_tree.matches_declared``).

Which files: the allowlist and the exclusions are read from
``containers/platform/Dockerfile.dockerignore`` itself, so the two cannot drift apart.

Modes:
  --rev REV     (default HEAD) a clean checkout of REV, read with ``git archive`` (the same
                line-ending conversion a checkout applies). This is the value to declare.
  --worktree    the files of the working tree as the Docker build context would send them,
                tracked or not. Equal to --rev only when the tree is clean for those paths.

Usage (Git Bash, PowerShell or Linux; standard library only, Python 3.9 or newer):
  python containers/platform/source_tree_sha256.py              # clean HEAD
  python containers/platform/source_tree_sha256.py --rev 1e09e0e
  python containers/platform/source_tree_sha256.py --worktree --list

Prints the 64-hex hash (``--list`` prints the ``sha256sum`` lines first, to stderr).
Exit codes: 0 ok, 2 usage or git error, 3 unsupported .dockerignore or file name.
No network access, no writes.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import io
import subprocess
import sys
import tarfile
from pathlib import Path, PurePosixPath

HERE = Path(__file__).resolve().parent
DEFAULT_ROOT = HERE.parents[1]
DOCKERIGNORE = HERE / "Dockerfile.dockerignore"


class Unsupported(Exception):
    """The .dockerignore or a file name is outside what this script reproduces exactly."""


def read_rules(path: Path = DOCKERIGNORE) -> tuple[list[str], list[str], list[str]]:
    """(files, directories, excluded name globs) from the allowlist-style .dockerignore.

    Supported shape, in this order: ``**`` (exclude everything), then ``!file`` or ``!dir/**``
    lines, then ``**/<glob>`` lines whose glob has no ``/``. Anything else is refused, because
    Docker's last-match-wins semantics would then need a full reimplementation.
    """
    files: list[str] = []
    directories: list[str] = []
    excluded: list[str] = []
    stage = 0
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line == "**" and stage == 0:
            stage = 1
        elif line.startswith("!") and stage == 1:
            entry = line[1:].strip("/")
            if entry.endswith("/**"):
                directories.append(entry[:-3])
            elif "*" in entry or "?" in entry or "[" in entry:
                raise Unsupported(f"allowlist glob {line!r}")
            else:
                files.append(entry)
        elif line.startswith("**/") and "/" not in line[3:] and stage >= 1:
            stage = 2
            excluded.append(line[3:])
        else:
            raise Unsupported(f".dockerignore line {line!r}")
    if stage == 0 or not (files or directories):
        raise Unsupported(".dockerignore is not an allowlist")
    return files, directories, excluded


def selected(path: str, rules: tuple[list[str], list[str], list[str]]) -> bool:
    files, directories, excluded = rules
    if path not in files and not any(path.startswith(d + "/") for d in directories):
        return False
    return not any(
        fnmatch.fnmatchcase(part, glob) for part in PurePosixPath(path).parts for glob in excluded
    )


def _check_name(path: str) -> None:
    # GNU sha256sum escapes such names (leading backslash); refuse instead of guessing.
    if "\\" in path or "\n" in path or "\r" in path:
        raise Unsupported(f"file name {path!r}")


def files_at_revision(root: Path, rev: str, rules) -> dict[str, bytes]:
    files, directories, _ = rules
    argv = ["git", "-C", str(root), "archive", "--format=tar", rev, "--", *files, *directories]
    done = subprocess.run(argv, capture_output=True, check=False)
    if done.returncode != 0:
        sys.stderr.write(done.stderr.decode("utf-8", "replace"))
        raise SystemExit(2)
    out: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(done.stdout), mode="r:") as archive:
        for member in archive:
            if not member.isreg():  # find -type f: no links, no directories
                continue
            if selected(member.name, rules):
                _check_name(member.name)
                handle = archive.extractfile(member)
                assert handle is not None
                out[member.name] = handle.read()
    return out


def files_in_worktree(root: Path, rules) -> dict[str, bytes]:
    files, directories, _ = rules
    out: dict[str, bytes] = {}
    candidates = [root / f for f in files]
    for directory in directories:
        base = root / directory
        if base.is_dir():
            candidates.extend(p for p in base.rglob("*"))
    for path in candidates:
        if path.is_symlink() or not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if selected(relative, rules):
            _check_name(relative)
            out[relative] = path.read_bytes()
    return out


def sha256sum_lines(contents: dict[str, bytes]) -> list[str]:
    ordered = sorted(contents, key=lambda name: name.encode("utf-8"))  # LC_ALL=C sort -z
    return [f"{hashlib.sha256(contents[name]).hexdigest()}  {name}\n" for name in ordered]


def tree_hash(lines: list[str]) -> str:
    return hashlib.sha256("".join(lines).encode("utf-8")).hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--rev", default="HEAD", help="git revision (default HEAD)")
    mode.add_argument("--worktree", action="store_true", help="hash the working tree instead")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="checkout root")
    parser.add_argument("--list", action="store_true", help="print sha256sum lines to stderr")
    args = parser.parse_args(argv)
    try:
        rules = read_rules()
        if args.worktree:
            contents = files_in_worktree(args.root.resolve(), rules)
        else:
            contents = files_at_revision(args.root.resolve(), args.rev, rules)
    except Unsupported as error:
        print(f"unsupported: {error}", file=sys.stderr)
        return 3
    if not contents:
        print("no files selected", file=sys.stderr)
        return 2
    lines = sha256sum_lines(contents)
    if args.list:
        sys.stderr.write("".join(lines))
    print(tree_hash(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
