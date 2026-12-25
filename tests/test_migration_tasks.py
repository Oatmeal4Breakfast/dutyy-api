import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    shutil.which("just") is None, reason="just not installed"
)


def dry_run(*args: str) -> str:
    result = subprocess.run(
        ["just", "--dry-run", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout + result.stderr


def test_apply_migrations_does_not_generate_revisions_or_start_api():
    commands = dry_run("migrate-up").splitlines()
    assert commands == [
        "docker compose -f docker-compose.dev.yml up -d --wait db",
        "uv run alembic upgrade head",
    ]


def test_autogeneration_applies_pending_revisions_first():
    commands = dry_run("migrate", "schema change").splitlines()
    assert commands == [
        "docker compose -f docker-compose.dev.yml up -d --wait db",
        "uv run alembic upgrade head",
        'uv run alembic revision --autogenerate -m "schema change"',
        "uv run alembic upgrade head",
    ]


def test_test_database_cleanup_is_isolated_from_dev_project():
    commands = dry_run("test")
    compose_commands = [
        line for line in commands.splitlines() if "docker compose" in line
    ]
    assert len(compose_commands) == 3
    assert all(
        "docker compose -p dutyy-api-tests -f docker-compose.test.yml" in command
        for command in compose_commands
    )
