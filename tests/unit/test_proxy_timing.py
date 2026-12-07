"""Tests for api/core/proxy_timing.py: the phases of a proxied request."""

import asyncio

import httpx

from api.core.proxy_timing import ProxyTiming


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


async def _at(timing: ProxyTiming, clock: _Clock, now: float, *events: str) -> None:
    clock.now = now
    for event in events:
        await timing.trace(event, {})


async def test_a_new_https_connection_reports_every_phase():
    clock = _Clock(10.000)
    timing = ProxyTiming(received_at=9.990, clock=clock)

    clock.now = 10.002
    timing.sending()
    await _at(timing, clock, 10.003, "connection.connect_tcp.started")
    await _at(timing, clock, 10.004, "connection.connect_tcp.complete")
    await _at(timing, clock, 10.005, "connection.start_tls.started")
    await _at(timing, clock, 10.020, "connection.start_tls.complete")
    await _at(timing, clock, 10.021, "http11.send_request_headers.started")
    await _at(timing, clock, 10.321, "http11.receive_response_headers.complete")
    clock.now = 10.322
    timing.answered()

    assert timing.phases() == {
        "deps": 10.0,
        "app": 2.0,
        "pool": 1.0,
        "connect": 17.0,  # TCP + TLS
        "upstream": 300.0,
        "total": 332.0,
    }


async def test_a_reused_connection_reports_no_connect_phase():
    clock = _Clock(1.000)
    timing = ProxyTiming(received_at=1.000, clock=clock)

    clock.now = 1.001
    timing.sending()
    await _at(timing, clock, 1.041, "http2.send_request_headers.started")
    await _at(timing, clock, 1.141, "http2.receive_response_headers.complete")
    clock.now = 1.142
    timing.answered()

    phases = timing.phases()
    assert "connect" not in phases
    assert phases["pool"] == 40.0  # waited for a connection
    assert phases["upstream"] == 100.0


async def test_a_plain_tcp_connection_counts_until_connected():
    clock = _Clock(0.0)
    timing = ProxyTiming(received_at=0.0, clock=clock)
    timing.sending()
    await _at(timing, clock, 0.001, "connection.connect_tcp.started")
    await _at(timing, clock, 0.004, "connection.connect_tcp.complete")

    assert timing.phases()["connect"] == 3.0


async def test_without_trace_events_upstream_spans_the_whole_call():
    clock = _Clock(5.000)
    timing = ProxyTiming(received_at=5.000, clock=clock)
    clock.now = 5.001
    timing.sending()
    clock.now = 5.051
    timing.answered()

    assert timing.phases() == {"deps": 0.0, "app": 1.0, "upstream": 50.0, "total": 51.0}


def test_deps_is_zero_when_the_arrival_time_is_unknown():
    timing = ProxyTiming(received_at=None, clock=_Clock(3.0))

    assert timing.phases() == {"deps": 0.0}


async def test_the_header_and_log_summary_list_the_phases_in_order():
    clock = _Clock(2.000)
    timing = ProxyTiming(received_at=1.999, clock=clock)
    clock.now = 2.001
    timing.sending()
    await _at(timing, clock, 2.001, "http11.send_request_headers.started")
    await _at(timing, clock, 2.201, "http11.receive_response_headers.complete")
    timing.answered()

    assert timing.server_timing() == (
        "deps;dur=1.0, app;dur=1.0, pool;dur=0.0, upstream;dur=200.0, total;dur=202.0"
    )
    assert timing.summary() == (
        "deps=1.0ms app=1.0ms pool=0.0ms upstream=200.0ms total=202.0ms"
    )


async def test_real_httpx_requests_are_traced_as_expected():
    """Guards the event names this module relies on against httpx/httpcore upgrades."""

    async def server(reader, writer):
        while True:
            request = b""
            while b"\r\n\r\n" not in request:
                chunk = await reader.read(1024)
                if not chunk:
                    writer.close()
                    return
                request += chunk
            await asyncio.sleep(0.05)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain()

    listener = await asyncio.start_server(server, "127.0.0.1", 0)
    port = listener.sockets[0].getsockname()[1]
    phases = []
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            for _ in range(2):
                timing = ProxyTiming()
                request = client.build_request(
                    "GET", "/", extensions={"trace": timing.trace}
                )
                timing.sending()
                response = await client.send(request, stream=True)
                timing.answered()
                await response.aread()
                await response.aclose()
                phases.append(timing.phases())
    finally:
        listener.close()
        await listener.wait_closed()

    first, second = phases
    assert set(first) == {"deps", "app", "pool", "connect", "upstream", "total"}
    assert set(second) == {"deps", "app", "pool", "upstream", "total"}  # reused
    assert first["upstream"] >= 45 and second["upstream"] >= 45  # the server's 50 ms
