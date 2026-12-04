"""Unit test for the OSM proxy client's connection pool (api/main.py lifespan)."""

import httpx

import api.core.security as sec
import api.main as main


async def test_osm_client_keeps_idle_connections_for_the_configured_time(monkeypatch):
    made: list[dict] = []

    class Recording(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            made.append(kwargs)
            super().__init__(*args, **kwargs)

    # Every client the lifespan builds (OSM proxy, TDEI, JSON schema) goes
    # through httpx.AsyncClient, so one patch records them all.
    monkeypatch.setattr(httpx, "AsyncClient", Recording)
    monkeypatch.setattr(sec.settings, "WS_HTTP_KEEPALIVE_SECONDS", 42.0)

    async with main.lifespan(main.app):
        pass

    osm = [kw for kw in made if kw.get("base_url") == main.settings.WS_OSM_HOST]
    assert len(osm) == 1
    limits = osm[0]["limits"]
    assert limits.keepalive_expiry == 42.0
    # Enough to keep the connections one map view's burst of tiles opened.
    assert limits.max_keepalive_connections == 50
