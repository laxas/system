from pathlib import Path

from system.projects import advise, django_label, django_version

UV_LOCK = """\
version = 1

[[package]]
name = "asgiref"
version = "3.9.1"

[[package]]
name = "django"
version = "5.2.8"
"""


def venv_dist(project: Path, *names: str) -> None:
    site = project / ".venv" / "lib" / "python3.14" / "site-packages"
    for name in names:
        (site / name).mkdir(parents=True)


def test_no_django(tmp_path: Path) -> None:
    venv_dist(tmp_path, "requests-2.32.5.dist-info")
    assert django_version(tmp_path, None) is None
    assert django_label(None) == ""


def test_venv_version_wins_over_lock(tmp_path: Path) -> None:
    (tmp_path / "uv.lock").write_text(UV_LOCK)
    venv_dist(tmp_path, "django-5.2.9.dist-info")
    django = django_version(tmp_path, "uv.lock")
    assert django == {
        "version": "5.2.9",
        "source": ".venv",
        "installed": "5.2.9",
        "locked": "5.2.8",
    }
    assert django_label(django) == "5.2.9"


def test_django_plugins_are_not_django(tmp_path: Path) -> None:
    venv_dist(
        tmp_path,
        "django_filter-26.1.dist-info",
        "django-stubs-5.2.0.dist-info",
        "Django-4.2.11.dist-info",  # older installers keep the capital D
    )
    assert django_label(django_version(tmp_path, None)) == "4.2.11"


def test_lock_only(tmp_path: Path) -> None:
    (tmp_path / "uv.lock").write_text(UV_LOCK)
    assert django_label(django_version(tmp_path, "uv.lock")) == "5.2.8 (lock)"


def test_poetry_lock(tmp_path: Path) -> None:
    (tmp_path / "poetry.lock").write_text(
        '[[package]]\nname = "Django"\nversion = "3.2.25"\n'
    )
    assert django_label(django_version(tmp_path, "poetry.lock")) == "3.2.25 (lock)"


def test_broken_lock_is_ignored(tmp_path: Path) -> None:
    (tmp_path / "uv.lock").write_text("not [ toml")
    assert django_version(tmp_path, "uv.lock") is None


def test_venv_out_of_sync_with_lock_is_flagged(tmp_path: Path) -> None:
    (tmp_path / "uv.lock").write_text(UV_LOCK)
    venv_dist(tmp_path, "django-5.2.9.dist-info")
    row = {
        "lock_age_days": 1,
        "lock_file": "uv.lock",
        "venv_bytes": 1,
        "has_git": True,
        "has_commits": True,
        "has_remote": True,
        "uncommitted": 0,
        "unpushed": 0,
        "django": django_version(tmp_path, "uv.lock"),
    }
    notes = advise("active", row, {"active": 90, "grey": 180}, False, [])
    assert notes == [".venv has Django 5.2.9, uv.lock pins 5.2.8: sync the venv"]
