"""run_migrations runs ``alembic upgrade head`` for each database in a subprocess.

subprocess.run is stubbed, so no Alembic or database is involved.
"""

import subprocess
import sys

import pytest

from api.utils import migrations


class _FakeRun:
    """Records each command; raises CalledProcessError for ``fail_on``."""

    def __init__(self, fail_on: str | None = None):
        self.commands: list[list[str]] = []
        self.fail_on = fail_on

    def __call__(self, cmd, **kwargs):
        self.commands.append(cmd)
        if cmd[cmd.index("-n") + 1] == self.fail_on:
            raise subprocess.CalledProcessError(1, cmd, output="", stderr="boom")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


@pytest.fixture(autouse=True)
def _keep_sys_path(monkeypatch):
    # run_migrations prepends its own directory to sys.path.
    monkeypatch.setattr(sys, "path", list(sys.path))


def test_upgrades_the_task_database_then_the_osm_database(monkeypatch):
    run = _FakeRun()
    monkeypatch.setattr(migrations.subprocess, "run", run)

    migrations.run_migrations()

    assert run.commands == [
        [sys.executable, "-m", "alembic", "-n", "task", "upgrade", "head"],
        [sys.executable, "-m", "alembic", "-n", "osm", "upgrade", "head"],
    ]


def test_a_failed_task_upgrade_reraises_and_skips_the_osm_database(monkeypatch, capsys):
    run = _FakeRun(fail_on="task")
    monkeypatch.setattr(migrations.subprocess, "run", run)

    with pytest.raises(subprocess.CalledProcessError):
        migrations.run_migrations()

    assert [cmd[cmd.index("-n") + 1] for cmd in run.commands] == ["task"]
    assert "boom" in capsys.readouterr().out
