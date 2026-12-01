"""Tests for the OSM token bridge in ``api/core/security.py``.

``_bridge_token_to_osm`` mirrors a validated TDEI token into the OSM database's
``oauth_access_tokens`` table so osm-rails (doorkeeper) and cgimap authenticate
it through their standard OAuth2 path. It auto-provisions everything it needs:

- a dedicated *system* ``users`` row that owns the doorkeeper application,
- the doorkeeper ``oauth_applications`` row (idempotent by the client uid),
- the caller's ``users`` row (owns the token),
- the plaintext ``oauth_access_tokens`` row (expires_in from the JWT exp).

We cover: the no-op when disabled, the full provisioning chain when enabled,
the wiring of ids between rows, best-effort failure handling, and revocation.
"""

import time
from typing import cast
from uuid import uuid4

from sqlmodel.ext.asyncio.session import AsyncSession

import api.core.security as security
from api.core.config import settings


class RecordingSession:
    """Async session stand-in that records (sql, params) and answers the two id
    lookups: ``users`` (system vs caller, by auth_uid) and ``oauth_applications``.

    It also answers whether a display name is taken (``taken_names``, compared
    case-insensitively) and, when the caller's display name is a placeholder
    (their email or "TDEI user <id>" fallback), what it is
    (``placeholder_display_name``), and raises on SQL containing ``fail_on``."""

    def __init__(
        self,
        system_user_id=1,
        caller_user_id=42,
        app_id=7,
        taken_names=(),
        placeholder_display_name=None,
        fail_on=None,
    ):
        self.calls: list[tuple[str, dict]] = []
        self.commits = 0
        self.rollbacks = 0
        self._system_user_id = system_user_id
        self._caller_user_id = caller_user_id
        self._app_id = app_id
        self._taken_names = {n.lower() for n in taken_names}
        self._placeholder_display_name = placeholder_display_name
        self._fail_on = fail_on

    async def execute(self, statement, params=None):
        params = params or {}
        sql = str(statement)
        self.calls.append((sql, params))

        class _R:
            def __init__(self, rows):
                self._rows = rows

            def first(self):
                return self._rows[0] if self._rows else None

        if self._fail_on and self._fail_on in sql:
            raise RuntimeError("db error")
        if "NORMALIZE(display_name, NFKC)" in sql:
            return _R([(1,)] if params["name"].lower() in self._taken_names else [])
        if "lower(display_name) = lower(email)" in sql and sql.startswith("SELECT"):
            placeholder = self._placeholder_display_name
            return _R([(placeholder,)] if placeholder else [])
        if "SELECT id FROM public.users" in sql:
            if params.get("auth_uid") == settings.WS_OSM_SYSTEM_USER_AUTH_UID:
                return _R([(self._system_user_id,)])
            return _R([(self._caller_user_id,)])
        if "SELECT id FROM public.oauth_applications" in sql:
            return _R([(self._app_id,)])
        return _R([])

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1

    def sql_for(self, needle):
        return [c for c in self.calls if needle in c[0]]


async def test_bridge_is_noop_when_disabled(monkeypatch):
    """With the bridge disabled the bridge touches no DB."""
    monkeypatch.setattr(settings, "WS_OSM_TOKEN_BRIDGE_ENABLED", False)
    session = RecordingSession()

    await security._bridge_token_to_osm(
        cast(AsyncSession, session),
        user_uuid=uuid4(),
        name="Alice Example",
        email="alice@example.com",
        token="tok",
        exp=None,
    )

    assert session.calls == []
    assert session.commits == 0


async def test_bridge_provisions_app_users_and_token(monkeypatch):
    """Enabled: system user -> application -> caller user -> mirrored token,
    with the ids wired between rows."""
    monkeypatch.setattr(settings, "WS_OSM_TOKEN_BRIDGE_ENABLED", True)
    monkeypatch.setattr(settings, "WS_OSM_OAUTH_CLIENT_UID", "workspaces-backend")
    monkeypatch.setattr(settings, "WS_OSM_OAUTH_SCOPES", "write_api read_prefs")
    uid = uuid4()
    exp = int(time.time()) + 3600
    session = RecordingSession(system_user_id=1, caller_user_id=42, app_id=7)

    await security._bridge_token_to_osm(
        cast(AsyncSession, session),
        user_uuid=uid,
        name="Alice Example",
        email="alice@example.com",
        token="jwt-token",
        exp=exp,
    )

    # System user provisioned (owns the app) and caller user provisioned.
    user_inserts = session.sql_for("INSERT INTO public.users")
    inserted_auth_uids = {c[1]["auth_uid"] for c in user_inserts}
    assert settings.WS_OSM_SYSTEM_USER_AUTH_UID in inserted_auth_uids
    assert str(uid) in inserted_auth_uids

    # Application created idempotently by uid, owned by the system user (id 1).
    app_inserts = session.sql_for("INSERT INTO public.oauth_applications")
    assert app_inserts and "ON CONFLICT (uid)" in app_inserts[0][0]
    assert app_inserts[0][1]["uid"] == "workspaces-backend"
    assert app_inserts[0][1]["owner_id"] == 1
    assert app_inserts[0][1]["scopes"] == "write_api read_prefs"

    # Token mirrored: app id from the lookup, resource_owner = caller (42),
    # self-healing upsert, exp-derived TTL.
    token_inserts = session.sql_for("oauth_access_tokens")
    assert token_inserts
    sql, params = token_inserts[0]
    assert "DO UPDATE" in sql and "revoked_at = NULL" in sql
    assert params["app_id"] == 7
    assert params["user_id"] == 42
    assert params["token"] == "jwt-token"
    assert params["scopes"] == "write_api read_prefs"
    assert 3590 <= params["expires_in"] <= 3600

    assert session.commits == 1
    assert session.rollbacks == 0


async def test_bridge_synthesises_email_when_absent(monkeypatch):
    """A caller without an email claim still provisions (email is UNIQUE/NOT NULL)."""
    monkeypatch.setattr(settings, "WS_OSM_TOKEN_BRIDGE_ENABLED", True)
    uid = uuid4()
    session = RecordingSession()

    await security._bridge_token_to_osm(
        cast(AsyncSession, session),
        user_uuid=uid,
        name="Alice Example",
        email=None,
        token="jwt-token",
        exp=None,
    )

    caller_insert = next(
        c
        for c in session.sql_for("INSERT INTO public.users")
        if c[1]["auth_uid"] == str(uid)
    )
    assert caller_insert[1]["email"] == f"{uid}@tdei.invalid"

    params = session.sql_for("oauth_access_tokens")[0][1]
    assert params["expires_in"] is None


async def test_bridge_is_best_effort_on_db_error(monkeypatch):
    """A DB failure must not propagate out of validation; it rolls back."""
    monkeypatch.setattr(settings, "WS_OSM_TOKEN_BRIDGE_ENABLED", True)

    class BoomSession(RecordingSession):
        async def execute(self, statement, params=None):
            raise RuntimeError("db down")

    session = BoomSession()

    await security._bridge_token_to_osm(
        cast(AsyncSession, session),
        user_uuid=uuid4(),
        name="Alice Example",
        email=None,
        token="tok",
        exp=None,
    )

    assert session.rollbacks == 1
    assert session.commits == 0


async def test_revoke_is_noop_when_disabled(monkeypatch):
    """With the bridge off, revoking a rotated token touches no DB."""
    monkeypatch.setattr(settings, "WS_OSM_TOKEN_BRIDGE_ENABLED", False)
    session = RecordingSession()

    await security._revoke_osm_token(cast(AsyncSession, session), "old-token")

    assert session.calls == []
    assert session.commits == 0


async def test_revoke_marks_only_the_superseded_token(monkeypatch):
    """Revocation flips revoked_at for exactly the given token, if not already."""
    monkeypatch.setattr(settings, "WS_OSM_TOKEN_BRIDGE_ENABLED", True)
    session = RecordingSession()

    await security._revoke_osm_token(cast(AsyncSession, session), "old-token")

    updates = session.sql_for("UPDATE public.oauth_access_tokens")
    assert updates and "revoked_at" in updates[0][0]
    assert "WHERE token = :token AND revoked_at IS NULL" in updates[0][0]
    assert updates[0][1]["token"] == "old-token"
    assert session.commits == 1


async def test_revoke_is_best_effort_on_db_error(monkeypatch):
    """A DB failure during revocation must not propagate; it rolls back."""
    monkeypatch.setattr(settings, "WS_OSM_TOKEN_BRIDGE_ENABLED", True)

    class BoomSession(RecordingSession):
        async def execute(self, statement, params=None):
            raise RuntimeError("db down")

    session = BoomSession()

    await security._revoke_osm_token(cast(AsyncSession, session), "tok")

    assert session.rollbacks == 1
    assert session.commits == 0


# --- display names: the person's name, never their email -------------------


def _caller_insert(session, uid):
    return next(
        c
        for c in session.sql_for("INSERT INTO public.users")
        if c[1]["auth_uid"] == str(uid)
    )


async def _bridge(session, uid, name):
    await security._bridge_token_to_osm(
        cast(AsyncSession, session),
        user_uuid=uid,
        name=name,
        email="alice@example.com",
        token="jwt-token",
        exp=None,
    )


def test_osm_display_name_keeps_a_name_osm_accepts():
    assert security.osm_display_name_from("Alice Example") == "Alice Example"
    assert security.osm_display_name_from("Audrey@T") == "Audrey@T"


def test_osm_display_name_replaces_characters_osm_rejects():
    assert security.osm_display_name_from("J. R. R. Tolkien") == "J R R Tolkien"
    assert security.osm_display_name_from("  Smith,  Jr.  ") == "Smith Jr"
    assert security.osm_display_name_from("a/b;c?d%e#f") == "a b c d e f"
    # Control characters and the noncharacters OSM rejects, too.
    assert security.osm_display_name_from("Alice\x07 \ufffeExample") == "Alice Example"


def test_osm_display_name_rejects_unusable_names():
    for name in [
        None,
        "",
        "   ",
        "alice@example.com",
        " alice@example.com ",
        "Al",
        "J.",
        "new",
        "Suspended",
        "user_12",
    ]:
        assert security.osm_display_name_from(name) is None, name


async def test_choose_osm_display_name_uses_the_name_when_free():
    session = RecordingSession()
    name = await security.choose_osm_display_name(
        cast(AsyncSession, session),
        name="Alice Example",
        auth_uid="1abfdb85-54c0-449b-965c-0abfd835d6fa",
    )
    assert name == "Alice Example"


async def test_choose_osm_display_name_adds_part_of_the_id_when_taken():
    session = RecordingSession(taken_names=["alice example"])
    name = await security.choose_osm_display_name(
        cast(AsyncSession, session),
        name="Alice Example",
        auth_uid="1abfdb85-54c0-449b-965c-0abfd835d6fa",
    )
    assert name == "Alice Example 1abfdb85"
    # Other users' names are compared, not the caller's own row.
    assert session.calls[0][1]["auth_uid"] == "1abfdb85-54c0-449b-965c-0abfd835d6fa"


async def test_choose_osm_display_name_falls_back_without_a_usable_name():
    session = RecordingSession()
    name = await security.choose_osm_display_name(
        cast(AsyncSession, session),
        name="alice@example.com",
        auth_uid="1abfdb85-54c0-449b-965c-0abfd835d6fa",
    )
    assert name == "TDEI user 1abfdb85"


async def test_bridge_names_a_new_user_from_the_name_claim(monkeypatch):
    monkeypatch.setattr(settings, "WS_OSM_TOKEN_BRIDGE_ENABLED", True)
    uid = uuid4()
    session = RecordingSession()

    await _bridge(session, uid, "Alice Example")

    assert _caller_insert(session, uid)[1]["name"] == "Alice Example"


async def test_bridge_never_names_a_new_user_after_their_email(monkeypatch):
    monkeypatch.setattr(settings, "WS_OSM_TOKEN_BRIDGE_ENABLED", True)
    uid = uuid4()
    session = RecordingSession()

    await _bridge(session, uid, "alice@example.com")

    name = _caller_insert(session, uid)[1]["name"]
    assert name == f"TDEI user {uid.hex[:8]}"
    assert "@" not in name


async def test_bridge_replaces_an_email_display_name_after_the_token(monkeypatch):
    monkeypatch.setattr(settings, "WS_OSM_TOKEN_BRIDGE_ENABLED", True)
    uid = uuid4()
    session = RecordingSession(placeholder_display_name="alice@example.com")

    await _bridge(session, uid, "Alice Example")

    updates = session.sql_for("UPDATE public.users SET display_name")
    assert len(updates) == 1
    sql, params = updates[0]
    assert "lower(display_name) = lower(email)" in sql
    assert params["display_name"] == "Alice Example"
    assert params["auth_uid"] == str(uid)
    # Mirrored token first, then the rename, each committed.
    sqls = [c[0] for c in session.calls]
    token_at = next(i for i, s in enumerate(sqls) if "oauth_access_tokens" in s)
    rename_at = next(i for i, s in enumerate(sqls) if "UPDATE public.users" in s)
    assert token_at < rename_at
    assert session.commits == 2


async def test_bridge_keeps_a_display_name_that_is_not_the_email(monkeypatch):
    monkeypatch.setattr(settings, "WS_OSM_TOKEN_BRIDGE_ENABLED", True)
    session = RecordingSession()

    await _bridge(session, uuid4(), "Alice Example")

    assert session.sql_for("UPDATE public.users SET display_name") == []
    assert session.commits == 1


async def test_bridge_replaces_its_own_fallback_once_the_name_is_usable(monkeypatch):
    monkeypatch.setattr(settings, "WS_OSM_TOKEN_BRIDGE_ENABLED", True)
    uid = uuid4()
    session = RecordingSession(placeholder_display_name=f"TDEI user {uid.hex[:8]}")

    await _bridge(session, uid, "Alice Example")

    # Only the caller's own fallbacks count as placeholders.
    select = next(c for c in session.calls if c[0].startswith("SELECT display_name"))
    assert select[1]["short_fallback"] == f"TDEI user {uid.hex[:8]}"
    assert select[1]["full_fallback"] == f"TDEI user {uid}"
    updates = session.sql_for("UPDATE public.users SET display_name")
    assert len(updates) == 1
    assert updates[0][1]["display_name"] == "Alice Example"


async def test_bridge_leaves_its_fallback_while_the_name_is_unusable(monkeypatch):
    monkeypatch.setattr(settings, "WS_OSM_TOKEN_BRIDGE_ENABLED", True)
    uid = uuid4()
    session = RecordingSession(placeholder_display_name=f"TDEI user {uid.hex[:8]}")

    await _bridge(session, uid, "alice@example.com")

    assert session.sql_for("UPDATE public.users SET display_name") == []
    assert session.commits == 1


async def test_bridge_rename_failure_keeps_the_mirrored_token(monkeypatch):
    monkeypatch.setattr(settings, "WS_OSM_TOKEN_BRIDGE_ENABLED", True)
    session = RecordingSession(
        placeholder_display_name="alice@example.com",
        fail_on="UPDATE public.users SET display_name",
    )

    await _bridge(session, uuid4(), "Alice Example")

    assert session.sql_for("oauth_access_tokens")
    assert session.commits == 1
    assert session.rollbacks == 1
