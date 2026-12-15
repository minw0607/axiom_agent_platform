"""The local denylist check (scripts/check_denylist.py): finds terms, never prints them."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_denylist.py"


def repo(tmp_path: Path) -> Path:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / ".gitignore").write_text(".denylist.local\n")
    (tmp_path / ".denylist.local").write_text("# private\n\nAcme Widgets\nhost-07\n")
    git("add", ".gitignore")
    return tmp_path


def run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], cwd=root, capture_output=True, text=True
    )


def stage(root: Path, name: str, text: str) -> None:
    (root / name).write_text(text)
    subprocess.run(["git", "add", name], cwd=root, check=True, capture_output=True)


def test_a_staged_term_is_refused_by_line_without_printing_it(tmp_path: Path) -> None:
    root = repo(tmp_path)
    stage(root, "notes.md", "fine\nworked with ACME widgets on the pilot\n")
    r = run(root)
    assert r.returncode == 1
    assert "notes.md:2: denylist term #3" in r.stdout
    assert "acme" not in (r.stdout + r.stderr).lower()


def test_clean_changes_pass_and_unstaged_files_are_not_read(tmp_path: Path) -> None:
    root = repo(tmp_path)
    stage(root, "ok.md", "nothing to see\n")
    (root / "draft.md").write_text("host-07 is mentioned in an unstaged file\n")
    assert run(root).returncode == 0
    assert run(root, "--all").returncode == 0  # untracked files are not scanned either


def test_a_term_in_a_file_name_is_refused(tmp_path: Path) -> None:
    root = repo(tmp_path)
    stage(root, "host-07-runbook.md", "steps\n")
    r = run(root)
    assert r.returncode == 1 and "file name has denylist term #4" in r.stdout


def test_no_list_means_no_check_and_an_unignored_list_is_refused(tmp_path: Path) -> None:
    root = repo(tmp_path)
    (root / ".gitignore").write_text("")
    assert run(root).returncode == 1  # the list would be committable
    (root / ".denylist.local").unlink()
    assert run(root).returncode == 0
