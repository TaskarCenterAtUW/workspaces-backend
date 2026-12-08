"""Where a proxied request's time goes, for its Server-Timing header and log line.

Phases, in milliseconds (a phase is left out when it didn't happen or wasn't
observed):

- ``deps``: from the request reaching this app to the proxy handler starting:
  token validation and the handler's other dependencies.
- ``app``: the handler's own work before calling the gateway.
- ``pool``: from calling the gateway to the request going out: waiting for a
  connection in httpx's pool, plus httpx's own overhead.
- ``connect``: opening a new connection to the gateway (TCP, plus TLS for
  https). Absent when a kept-alive connection was reused.
- ``upstream``: from sending the request to the gateway's response headers:
  the gateway's own time plus the network round trip.
- ``total``: from the request reaching this app to the response headers.

The response body streams afterwards and isn't counted.
"""

import time
from collections.abc import Callable
from typing import Any


# @test: Test that a request on a new connection reports deps, app, pool, connect, upstream and total
# @test: Test that a request on a reused connection reports no connect phase
# @test: Test that the TLS handshake counts toward connect when the gateway is https
# @test: Test that without trace events (e.g. a mock transport) upstream spans the whole call
# @test: Test that deps is 0 when the request's arrival time is unknown
# @test: Test that the Server-Timing value and log summary list the phases in order
class ProxyTiming:
    def __init__(
        self,
        received_at: float | None = None,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._clock = clock
        self._entered = clock()
        self._received = received_at if received_at is not None else self._entered
        self._sending: float | None = None
        self._answered: float | None = None
        self._events: dict[str, float] = {}

    async def trace(self, event: str, info: dict[str, Any]) -> None:
        """httpx's ``trace`` request extension: note when each event first happens."""
        self._events.setdefault(event, self._clock())

    def sending(self) -> None:
        """Call just before handing the request to httpx."""
        self._sending = self._clock()

    def answered(self) -> None:
        """Call once httpx returns the response headers."""
        self._answered = self._clock()

    def _event(self, suffix: str) -> float | None:
        # http11.* or http2.*, depending on the connection.
        for name, at in self._events.items():
            if name.endswith(suffix):
                return at
        return None

    def phases(self) -> dict[str, float]:
        def ms(start: float, end: float) -> float:
            return round((end - start) * 1000, 1)

        phases = {"deps": ms(self._received, self._entered)}
        if self._sending is None:
            return phases
        phases["app"] = ms(self._entered, self._sending)

        connecting = self._events.get("connection.connect_tcp.started")
        request_out = self._event(".send_request_headers.started")
        first_io = connecting if connecting is not None else request_out
        if first_io is not None:
            phases["pool"] = ms(self._sending, first_io)
        if connecting is not None:
            connected = self._events.get(
                "connection.start_tls.complete",
                self._events.get("connection.connect_tcp.complete"),
            )
            if connected is not None:
                phases["connect"] = ms(connecting, connected)

        if self._answered is not None:
            headers_in = self._event(".receive_response_headers.complete")
            phases["upstream"] = ms(
                request_out if request_out is not None else self._sending,
                headers_in if headers_in is not None else self._answered,
            )
            phases["total"] = ms(self._received, self._answered)
        return phases

    def server_timing(self) -> str:
        return ", ".join(f"{name};dur={dur}" for name, dur in self.phases().items())

    def summary(self) -> str:
        return " ".join(f"{name}={dur}ms" for name, dur in self.phases().items())
