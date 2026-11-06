"""Secret scanning with gitleaks: committed history, uncommitted changes and untracked files.

Files matched by .gitignore (.env, local settings) are left out on purpose: keeping secrets there
is the intended practice. What matters is what is or could end up in git, and so on a remote.

Findings are always redacted (--redact), so reports never contain the secret itself. A finding
that is not a real secret is silenced in the project, not here: add its fingerprint to
.gitleaksignore, or a `gitleaks:allow` comment on the line.
"""

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

GITLEAKS = "gitleaks"
BASE = ["--no-banner", "--redact", "--log-level", "error"]
REPORT = ["--report-format", "json", "--report-path", "-"]
# Big files (committed access logs, data dumps) cost minutes per repo and rarely hold a real
# secret, only random-looking strings. Untracked data files are left out from a lower size on.
MAX_COMMITTED_MB = 10
MAX_UNTRACKED_BYTES = 1_000_000


class GitleaksError(Exception):
    """gitleaks ran but produced no report."""


def run_gitleaks(project: Path, *args: str) -> list[dict]:
    """Findings of one gitleaks run. Raises GitleaksError if gitleaks fails."""
    result = subprocess.run(
        [GITLEAKS, *args, *BASE, *REPORT],
        check=False,  # exit code 1 also means "leaks found"
        cwd=project,  # gitleaks reads .gitleaksignore / .gitleaks.toml from here
        capture_output=True,
        text=True,
        timeout=300,
    )
    # Exit code 1 means leaks were found, but also some errors: trust the JSON, not the code.
    try:
        findings = json.loads(result.stdout or "null")
    except json.JSONDecodeError:
        findings = None
    if not isinstance(findings, list):
        reason = (result.stderr.strip().splitlines() or ["no output"])[-1]
        raise GitleaksError(f"gitleaks {args[0]}: {reason}")
    return findings


def untracked_files(project: Path) -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        check=False,
        cwd=project,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return [f for f in result.stdout.split("\0") if f]


def finding(f: dict, where: str) -> dict:
    return {
        "rule": f["RuleID"],
        "file": f["File"],
        "line": f["StartLine"],
        "where": where,  # short commit hash, "uncommitted" or "untracked"
        "fingerprint": f["Fingerprint"],
    }


def scan_untracked(project: Path) -> list[dict]:
    """Untracked files not matched by .gitignore, in one gitleaks run.

    `gitleaks dir` ignores .gitignore and takes a single path, so link the untracked files into a
    temporary tree and scan that (one process per file is far too slow for projects with
    thousands of untracked files). gitleaks reports the link targets, i.e. the real paths.
    """
    files = [
        p
        for p in untracked_files(project)
        if (project / p).is_file()
        and not (project / p).is_symlink()
        and (project / p).stat().st_size <= MAX_UNTRACKED_BYTES
    ]
    if not files:
        return []
    root = project.resolve()
    with tempfile.TemporaryDirectory(prefix="leaks-") as tmp:
        for p in files:
            link = Path(tmp, p)
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(root / p)
        results = run_gitleaks(project, "dir", "--follow-symlinks", tmp)
    found = []
    for f in results:
        rel = str(Path(f["File"]).relative_to(root))
        f = {**f, "File": rel, "Fingerprint": f"{rel}:{f['RuleID']}:{f['StartLine']}"}
        found.append(finding(f, "untracked"))
    return found


def scan_project(project: Path) -> dict:
    if not shutil.which(GITLEAKS):
        return {"status": "error", "reason": "gitleaks not installed"}
    if not (project / ".git").exists():
        return {"status": "skipped", "reason": "no git"}
    found = []
    try:
        cap = ["--max-target-megabytes", str(MAX_COMMITTED_MB)]
        for f in run_gitleaks(project, "git", *cap, "."):
            found.append(finding(f, f["Commit"][:8]))
        for f in run_gitleaks(project, "git", "--pre-commit", *cap, "."):
            found.append(finding(f, "uncommitted"))
        found += scan_untracked(project)
    except (OSError, subprocess.TimeoutExpired, GitleaksError) as exc:
        return {"status": "error", "reason": str(exc) or "timed out"}
    return {
        "status": "leaks" if found else "clean",
        "findings": found,
    }


def describe(f: dict) -> str:
    return f"{f['rule']} in {f['file']}:{f['line']} ({f['where']})"


def summarize(findings: list[dict], limit: int = 5) -> list[str]:
    """Notes for the report: committed findings first (they may be on a remote already), then
    uncommitted and untracked ones; the full list stays in the JSON report."""
    local = ("uncommitted", "untracked")
    committed = [f for f in findings if f["where"] not in local]
    counts = [f"{len(committed)} committed"] if committed else []
    counts += [
        f"{n} {w}" for w in local if (n := sum(f["where"] == w for f in findings))
    ]
    ordered = committed + [f for f in findings if f["where"] in local]
    notes = [f"secrets: {', '.join(counts)}"]
    notes += [f"secret: {describe(f)}" for f in ordered[:limit]]
    if len(ordered) > limit:
        notes.append(f"secret: ... {len(ordered) - limit} more in the JSON report")
    return notes
