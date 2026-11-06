import shutil
import subprocess
from pathlib import Path

import pytest

from system import leaks

pytestmark = pytest.mark.skipif(
    shutil.which("gitleaks") is None, reason="gitleaks not installed"
)

# Built at runtime so this file does not trip the scanners itself.
GITHUB_PAT = "ghp_" + "1234567890abcdefghijABCDEFGHIJ123456"
GITLAB_PAT = "glpat-" + "Abcdefghij1234567890"


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.email", "test@example.com")
    git(tmp_path, "config", "user.name", "test")
    git(tmp_path, "config", "core.hooksPath", "/dev/null")  # no hooks in the test repo
    (tmp_path / ".gitignore").write_text(".env\n")
    (tmp_path / "app.py").write_text("x = 1\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "init")
    return tmp_path


def test_clean(repo: Path) -> None:
    assert leaks.scan_project(repo) == {"status": "clean", "findings": []}


def test_no_git(tmp_path: Path) -> None:
    assert leaks.scan_project(tmp_path)["status"] == "skipped"


def test_committed_uncommitted_and_untracked(repo: Path) -> None:
    (repo / "committed.py").write_text(f'token = "{GITHUB_PAT}"\n')
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "leak")
    (repo / "app.py").write_text(f'x = 1\ntoken = "{GITHUB_PAT}"\n')
    (repo / "sub").mkdir()
    (repo / "sub" / "new.py").write_text(f'token = "{GITLAB_PAT}"\n')
    (repo / ".env").write_text(f"TOKEN={GITLAB_PAT}\n")  # ignored: not reported

    result = leaks.scan_project(repo)

    assert result["status"] == "leaks"
    found = {
        (
            f["file"],
            f["where"] if f["where"] in ("uncommitted", "untracked") else "commit",
        )
        for f in result["findings"]
    }
    assert found == {
        ("committed.py", "commit"),
        ("app.py", "uncommitted"),
        ("sub/new.py", "untracked"),
    }
    assert GITHUB_PAT not in str(result) and GITLAB_PAT not in str(result)


def test_summarize_lists_committed_first() -> None:
    findings = [
        {"rule": "r", "file": f"u{i}.py", "line": 1, "where": "untracked"}
        for i in range(6)
    ] + [{"rule": "r", "file": "c.py", "line": 2, "where": "abcd1234"}]
    notes = leaks.summarize(findings, limit=2)
    assert notes == [
        "secrets: 1 committed, 6 untracked",
        "secret: r in c.py:2 (abcd1234)",
        "secret: r in u0.py:1 (untracked)",
        "secret: ... 5 more in the JSON report",
    ]
