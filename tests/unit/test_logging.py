"""Tests for api/core/logging.py: which per-request lines are left out."""

import logging

import httpx
import pytest

import api.core.logging as logmod


@pytest.fixture
def httpx_logger():
    """httpx's logger with no level of its own; its level is restored after."""
    logger = logging.getLogger("httpx")
    saved = logger.level
    logger.setLevel(logging.NOTSET)
    yield logger
    logger.setLevel(saved)


def _send_one_request():
    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200))
    ) as c:
        c.get("http://osm-web/api/0.6/map.json")


def test_httpx_request_lines_are_left_out_outside_debug(
    monkeypatch, caplog, httpx_logger
):
    monkeypatch.setattr(logmod.settings, "DEBUG", False)
    logmod.setup_logging()

    with caplog.at_level(logging.INFO):
        _send_one_request()
        httpx_logger.warning("upstream trouble")

    assert [
        (r.levelno, r.getMessage()) for r in caplog.records if r.name == "httpx"
    ] == [(logging.WARNING, "upstream trouble")]


def test_httpx_logging_is_left_alone_in_debug(monkeypatch, caplog, httpx_logger):
    monkeypatch.setattr(logmod.settings, "DEBUG", True)
    logmod.setup_logging()

    assert httpx_logger.level == logging.NOTSET
    with caplog.at_level(logging.DEBUG):
        _send_one_request()
    assert any(
        r.name == "httpx" and r.getMessage().startswith("HTTP Request:")
        for r in caplog.records
    )
