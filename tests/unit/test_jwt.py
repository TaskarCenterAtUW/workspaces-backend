"""Tests for api/core/jwt.py token validation.

The module's job is to validate a JWT's RS256 signature against TDEI's JWKS
and decode its payload, without blocking the event loop. We cover:
- a properly-signed token validates and its payload is returned
- a malformed token raises (rather than returning a payload)
- a token signed by the wrong key raises (no false-positive validation)
- JWKS/network failures propagate as a typed error (not a bare Exception)
- the key cache: TTL reuse, single-flight fetches, stale-while-refresh,
  a hard maximum age, and rate-limited refetches for unknown key IDs
- other requests keep being served while the keys are fetched
"""

import asyncio

import httpx
import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from jwt.exceptions import PyJWKClientConnectionError, PyJWKClientError, PyJWTError

import api.core.jwt as jwtmod
from api.core.jwt import (
    JWKS_MAX_AGE_SECONDS,
    JWKS_RETRY_SECONDS,
    JWKS_TTL_SECONDS,
    JWKSCache,
)


def _key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def rsa_key():
    return _key()


def _jwk(private_key, kid, use: str | None = "sig"):
    jwk = RSAAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk.update(kid=kid, alg="RS256")
    if use is not None:
        jwk["use"] = use
    return jwk


def _jwks(*jwks):
    return {"keys": list(jwks)}


def _token(private_key, kid="k1", **claims):
    headers = {"kid": kid} if kid else None
    return pyjwt.encode(
        claims or {"sub": "user-abc"}, private_key, algorithm="RS256", headers=headers
    )


class _Fetch:
    """A JWKS endpoint stand-in: counts calls; can be gated or made to fail."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = 0
        self.gate: asyncio.Event | None = None

    async def __call__(self):
        self.calls += 1
        if self.gate is not None:
            await self.gate.wait()
        response = self.responses[min(self.calls, len(self.responses)) - 1]
        if isinstance(response, Exception):
            raise response
        return response


def _cache(fetch, clock):
    return JWKSCache(fetch, clock=lambda: clock[0])


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


def _install(monkeypatch, fetch, clock=None):
    clock = clock or [0.0]
    monkeypatch.setattr(jwtmod, "_jwks_cache", _cache(fetch, clock))


def _mock_transport(monkeypatch, handler):
    real_client = httpx.AsyncClient

    def client(**kwargs):
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(jwtmod.httpx, "AsyncClient", client)


# --- validate_and_decode_token ---------------------------------------------


async def test_valid_token_decodes_payload(monkeypatch, rsa_key):
    _install(monkeypatch, _Fetch(_jwks(_jwk(rsa_key, "k1"))))
    token = _token(rsa_key, sub="user-abc", jti="j1", preferred_username="alice")

    payload = await jwtmod.validate_and_decode_token(token)

    assert payload["sub"] == "user-abc"
    assert payload["preferred_username"] == "alice"


async def test_malformed_token_raises(monkeypatch, rsa_key):
    fetch = _Fetch(_jwks(_jwk(rsa_key, "k1")))
    _install(monkeypatch, fetch)

    with pytest.raises(PyJWTError):
        await jwtmod.validate_and_decode_token("not-a-real-jwt")
    assert fetch.calls == 0  # rejected before any key lookup


async def test_token_signed_with_wrong_key_raises(monkeypatch, rsa_key):
    # The JWKS publishes rsa_key under k1, but the token was signed by another
    # key claiming to be k1 -> the signature check must fail.
    _install(monkeypatch, _Fetch(_jwks(_jwk(rsa_key, "k1"))))

    with pytest.raises(PyJWTError):
        await jwtmod.validate_and_decode_token(_token(_key(), kid="k1"))


async def test_jwks_network_error_propagates_typed(monkeypatch, rsa_key):
    _install(monkeypatch, _Fetch(PyJWKClientConnectionError("could not fetch JWKS")))

    with pytest.raises(PyJWKClientError):
        await jwtmod.validate_and_decode_token(_token(rsa_key))


async def test_other_requests_are_served_while_the_keys_are_fetched(
    monkeypatch, rsa_key
):
    """The real fetch path, against an endpoint that answers only when told."""
    answer = asyncio.Event()

    async def slow_endpoint(request):
        await answer.wait()
        return httpx.Response(200, json=_jwks(_jwk(rsa_key, "k1")))

    _mock_transport(monkeypatch, slow_endpoint)
    monkeypatch.setattr(jwtmod, "_jwks_cache", None)

    verifying = asyncio.create_task(jwtmod.validate_and_decode_token(_token(rsa_key)))
    await _settle()
    assert not verifying.done()  # waiting on the endpoint...

    # ...while this coroutine kept running. A blocking fetch would never have
    # yielded, and the endpoint (served on this same loop) could never answer.
    answer.set()
    payload = await asyncio.wait_for(verifying, timeout=5)
    assert payload["sub"] == "user-abc"


# --- fetch_jwks --------------------------------------------------------------


async def test_fetch_returns_the_key_set(monkeypatch, rsa_key):
    body = _jwks(_jwk(rsa_key, "k1"))
    seen = []

    def endpoint(request):
        seen.append(str(request.url))
        return httpx.Response(200, json=body)

    _mock_transport(monkeypatch, endpoint)

    assert await jwtmod.fetch_jwks("https://tdei.example/certs") == body
    assert seen == ["https://tdei.example/certs"]


def _unreachable(request):
    raise httpx.ConnectError("connection refused", request=request)


@pytest.mark.parametrize(
    "endpoint",
    [
        pytest.param(lambda r: httpx.Response(503), id="http-error"),
        pytest.param(_unreachable, id="unreachable"),
    ],
)
async def test_a_failing_endpoint_raises_a_connection_error(monkeypatch, endpoint):
    _mock_transport(monkeypatch, endpoint)

    with pytest.raises(PyJWKClientConnectionError):
        await jwtmod.fetch_jwks("https://tdei.example/certs")


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(httpx.Response(200, text="<html>oops</html>"), id="not-json"),
        pytest.param(httpx.Response(200, json=["a", "b"]), id="not-an-object"),
    ],
)
async def test_a_response_that_is_not_a_key_set_object_raises(monkeypatch, response):
    _mock_transport(monkeypatch, lambda r: response)

    with pytest.raises(PyJWKClientError) as exc:
        await jwtmod.fetch_jwks("https://tdei.example/certs")
    assert not isinstance(exc.value, PyJWKClientConnectionError)


def test_jwks_url_is_the_realm_certs_endpoint(monkeypatch):
    monkeypatch.setattr(jwtmod.settings, "TDEI_OIDC_URL", "https://auth.example/")
    monkeypatch.setattr(jwtmod.settings, "TDEI_OIDC_REALM", "tdei")

    assert (
        jwtmod.jwks_url()
        == "https://auth.example/realms/tdei/protocol/openid-connect/certs"
    )


# --- signing_keys ------------------------------------------------------------


def test_only_signing_keys_with_an_id_are_kept(rsa_key):
    no_kid = _jwk(rsa_key, "x")
    del no_kid["kid"]

    keys = jwtmod.signing_keys(
        _jwks(
            _jwk(rsa_key, "sig-key"),
            _jwk(rsa_key, "no-use", use=None),
            _jwk(rsa_key, "enc-key", use="enc"),
            no_kid,
        )
    )

    assert sorted(keys) == ["no-use", "sig-key"]


@pytest.mark.parametrize(
    "data",
    [
        pytest.param({"keys": []}, id="empty"),
        pytest.param({"nope": 1}, id="no-keys-member"),
        pytest.param({"keys": [{"kty": "nonsense"}]}, id="unusable"),
    ],
)
def test_a_set_with_no_usable_keys_raises(data):
    with pytest.raises(PyJWKClientError):
        jwtmod.signing_keys(data)


def test_a_set_with_only_encryption_keys_raises(rsa_key):
    with pytest.raises(PyJWKClientError):
        jwtmod.signing_keys(_jwks(_jwk(rsa_key, "enc-key", use="enc")))


# --- JWKSCache ---------------------------------------------------------------


async def test_keys_within_the_ttl_are_reused(rsa_key):
    clock = [0.0]
    fetch = _Fetch(_jwks(_jwk(rsa_key, "k1")))
    cache = _cache(fetch, clock)

    await cache.get_signing_key("k1")
    clock[0] = JWKS_TTL_SECONDS - 1
    await cache.get_signing_key("k1")

    assert fetch.calls == 1


async def test_concurrent_first_requests_share_one_fetch(rsa_key):
    fetch = _Fetch(_jwks(_jwk(rsa_key, "k1")))
    fetch.gate = asyncio.Event()
    cache = _cache(fetch, [0.0])

    waiting = [asyncio.create_task(cache.get_signing_key("k1")) for _ in range(5)]
    await _settle()
    fetch.gate.set()
    keys = await asyncio.gather(*waiting)

    assert fetch.calls == 1
    assert {k.key_id for k in keys} == {"k1"}


async def test_stale_keys_are_used_while_one_background_refresh_runs(rsa_key):
    clock = [0.0]
    rotated = _key()
    fetch = _Fetch(_jwks(_jwk(rsa_key, "k1")), _jwks(_jwk(rotated, "k2")))
    cache = _cache(fetch, clock)
    await cache.get_signing_key("k1")

    fetch.gate = asyncio.Event()  # the refresh will hang until released
    clock[0] = JWKS_TTL_SECONDS + 1
    assert (await cache.get_signing_key("k1")).key_id == "k1"  # no waiting
    await _settle()  # let the refresh start (and block on the gate)
    assert (await cache.get_signing_key("k1")).key_id == "k1"
    await _settle()
    assert fetch.calls == 2  # one refresh, not one per request

    fetch.gate.set()
    await _settle()
    assert (await cache.get_signing_key("k2")).key_id == "k2"
    assert fetch.calls == 2


async def test_a_failed_background_refresh_is_retried_after_the_retry_gap(
    rsa_key, caplog
):
    clock = [0.0]
    fetch = _Fetch(
        _jwks(_jwk(rsa_key, "k1")),
        PyJWKClientConnectionError("TDEI down"),
        PyJWKClientConnectionError("TDEI down"),
    )
    cache = _cache(fetch, clock)
    await cache.get_signing_key("k1")

    clock[0] = JWKS_TTL_SECONDS + 1
    assert (await cache.get_signing_key("k1")).key_id == "k1"
    await _settle()
    assert fetch.calls == 2
    assert "Refreshing TDEI signing keys failed" in caplog.text

    clock[0] += JWKS_RETRY_SECONDS - 1
    await cache.get_signing_key("k1")
    await _settle()
    assert fetch.calls == 2  # too soon to retry

    clock[0] += 1
    await cache.get_signing_key("k1")
    await _settle()
    assert fetch.calls == 3


async def test_keys_past_the_max_age_are_not_used_when_the_refresh_fails(rsa_key):
    clock = [0.0]
    fetch = _Fetch(_jwks(_jwk(rsa_key, "k1")), PyJWKClientConnectionError("down"))
    cache = _cache(fetch, clock)
    await cache.get_signing_key("k1")

    clock[0] = JWKS_MAX_AGE_SECONDS
    with pytest.raises(PyJWKClientConnectionError):
        await cache.get_signing_key("k1")


async def test_an_unknown_key_id_refetches_at_most_once_per_retry_gap(rsa_key):
    clock = [0.0]
    rotated = _key()
    fetch = _Fetch(
        _jwks(_jwk(rsa_key, "k1")),
        _jwks(_jwk(rsa_key, "k1")),
        _jwks(_jwk(rsa_key, "k1"), _jwk(rotated, "k2")),
    )
    cache = _cache(fetch, clock)
    await cache.get_signing_key("k1")

    clock[0] = JWKS_RETRY_SECONDS - 1
    with pytest.raises(PyJWKClientError):
        await cache.get_signing_key("junk")
    assert fetch.calls == 1  # too soon after the last fetch

    clock[0] = JWKS_RETRY_SECONDS
    with pytest.raises(PyJWKClientError):
        await cache.get_signing_key("junk")
    assert fetch.calls == 2

    clock[0] += 1
    with pytest.raises(PyJWKClientError):
        await cache.get_signing_key("k2")
    assert fetch.calls == 2  # still rate-limited

    clock[0] += JWKS_RETRY_SECONDS
    assert (await cache.get_signing_key("k2")).key_id == "k2"  # TDEI rotated
    assert fetch.calls == 3


async def test_a_token_without_a_key_id_never_triggers_a_refetch(rsa_key):
    clock = [0.0]
    fetch = _Fetch(_jwks(_jwk(rsa_key, "k1")))
    cache = _cache(fetch, clock)

    for t in (0.0, 100.0, 200.0):
        clock[0] = t
        with pytest.raises(PyJWKClientError):
            await cache.get_signing_key(None)

    assert fetch.calls == 1  # the initial load only


async def test_a_caller_that_gives_up_does_not_cancel_the_shared_fetch(rsa_key):
    fetch = _Fetch(_jwks(_jwk(rsa_key, "k1")))
    fetch.gate = asyncio.Event()
    cache = _cache(fetch, [0.0])

    quitter = asyncio.create_task(cache.get_signing_key("k1"))
    stayer = asyncio.create_task(cache.get_signing_key("k1"))
    await _settle()
    quitter.cancel()
    await _settle()
    fetch.gate.set()

    assert (await stayer).key_id == "k1"
    assert fetch.calls == 1
