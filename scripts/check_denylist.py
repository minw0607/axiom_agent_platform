#!/usr/bin/env python3
"""Refuse a commit that contains a term from your local denylist (confidentiality, phase 0).

The list lives in `.denylist.local` at the repository root, one term per line (blank lines
and lines starting with # are skipped). Git ignores the file, so the terms themselves never
reach the repository: put client, product, people and host names there, and any engagement
codes. Matching ignores case. A finding prints the file, the line and the term's line number
in your list, never the term, so the output is safe to paste into an issue.

    python3 scripts/check_denylist.py          # the staged changes (what a commit would add)
    python3 scripts/check_denylist.py --all    # every tracked file

Install as a pre-commit hook, once per clone:

    printf '#!/bin/sh\\nexec python3 scripts/check_denylist.py\\n' > .git/hooks/pre-commit
    chmod +x .git/hooks/pre-commit

Standard library only. Exit 1 on a finding, 0 otherwise (including when there is no list).
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

LIST = ".denylist.local"


def git(*args: str, cwd: Path) -> bytes:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout


def load_terms(path: Path) -> list[tuple[int, str]]:
    terms = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        term = line.strip()
        if term and not term.startswith("#"):
            terms.append((n, term.lower()))
    return terms


def files(root: Path, everything: bool) -> list[tuple[str, bytes]]:
    """(path, content) for each file to scan: the index's copy, so what would be committed."""
    if everything:
        names = git("ls-files", "-z", cwd=root).split(b"\0")
    else:
        names = git("diff", "--cached", "--name-only", "-z", "--diff-filter=ACMR", cwd=root).split(
            b"\0"
        )
    out = []
    for raw in names:
        if not raw:
            continue
        name = raw.decode("utf-8", "replace")
        if name == LIST:
            continue
        out.append((name, git("show", f":{name}", cwd=root)))
    return out


def scan(root: Path, terms: list[tuple[int, str]], everything: bool) -> list[str]:
    findings = []
    for name, content in files(root, everything):
        if b"\0" in content[:8000]:
            continue  # binary
        text = content.decode("utf-8", "replace").lower()
        lowered_name = name.lower()
        for n, term in terms:
            if term in lowered_name:
                findings.append(f"{name}: the file name has denylist term #{n}")
        for lineno, line in enumerate(text.splitlines(), 1):
            for n, term in terms:
                if term in line:
                    findings.append(f"{name}:{lineno}: denylist term #{n}")
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--all", action="store_true", help="scan every tracked file")
    args = parser.parse_args(argv)
    root = Path(git("rev-parse", "--show-toplevel", cwd=Path.cwd()).decode().strip())
    path = root / LIST
    if not path.exists():
        print(f"No {LIST}: nothing to check. Create it to turn the check on.", file=sys.stderr)
        return 0
    ignored = subprocess.run(["git", "check-ignore", "-q", LIST], cwd=root).returncode == 0
    if not ignored:
        print(f"{LIST} is not ignored by git; add it to .gitignore first.", file=sys.stderr)
        return 1
    findings = scan(root, load_terms(path), args.all)
    for f in findings:
        print(f)
    if findings:
        print(f"{len(findings)} denylist match(es); the commit is refused.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
