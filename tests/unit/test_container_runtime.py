"""How the container runs the server; specified by the @test lines in the Dockerfile."""

import importlib.util
import json
import re
from pathlib import Path

DOCKERFILE = Path(__file__).resolve().parents[2] / "Dockerfile"


def _instructions() -> list[str]:
    """The Dockerfile's instructions, continuation lines joined, comments dropped."""
    text = re.sub(r"\\\n", " ", DOCKERFILE.read_text())
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def test_the_environment_is_built_into_the_image_and_not_synced_at_start():
    lines = _instructions()
    env = next(
        i
        for i, line in enumerate(lines)
        if line.startswith("ENV UV_PROJECT_ENVIRONMENT=")
    )
    syncs = [
        i
        for i, line in enumerate(lines)
        if line.startswith("RUN") and "uv sync" in line
    ]
    assert syncs, "no `uv sync` step"
    assert env < min(syncs), "UV_PROJECT_ENVIRONMENT must be set before `uv sync`"

    cmd = json.loads(next(line for line in lines if line.startswith("CMD"))[3:])
    assert cmd[:3] == ["uv", "run", "--no-sync"]


def test_uvicorn_uses_httptools_and_uvloop():
    from uvicorn.protocols.http.auto import AutoHTTPProtocol
    from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol

    assert AutoHTTPProtocol is HttpToolsProtocol
    # uvicorn's loop="auto" uses uvloop whenever it can be imported.
    assert importlib.util.find_spec("uvloop") is not None


def test_uvicorn_runs_without_an_access_log():
    lines = _instructions()
    cmd = json.loads(next(line for line in lines if line.startswith("CMD"))[3:])
    assert "uvicorn" in cmd and "--no-access-log" in cmd
