"""Migration fa999ee63d39 renames OSM users named after their own email,
against a real database.

The name comes from the ``name`` claim of the user's latest stored token; with
no such token, or no usable name in it, the user gets ``TDEI user <id>``.
"""

import base64
import importlib.util
import json
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = pytest.mark.integration

_MIGRATION = (
    Path(__file__).parents[2]
    / "alembic_osm/versions/fa999ee63d39_rename_email_display_names.py"
)
_spec = importlib.util.spec_from_file_location("rename_email_names", _MIGRATION)
assert _spec and _spec.loader
migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migration)

# Just the columns the migration reads. Real tokens have more, and created_at
# is set by the bridge on each mirror.
_TOKENS_DDL = (
    "CREATE TABLE public.oauth_access_tokens (id bigserial PRIMARY KEY,"
    " resource_owner_id bigint, token varchar, created_at timestamp)"
)


def _jwt(claims: dict) -> str:
    def part(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'RS256'})}.{part(claims)}.signature"


def _short(auth_uid: str) -> str:
    return auth_uid.replace("-", "")[:8]


async def _insert_user(conn, *, auth_uid, email, display_name) -> int:
    return (
        await conn.execute(
            text(
                "INSERT INTO users (auth_uid, email, display_name, auth_provider) "
                "VALUES (:auth_uid, :email, :display_name, 'TDEI') RETURNING id"
            ),
            {"auth_uid": auth_uid, "email": email, "display_name": display_name},
        )
    ).scalar_one()


async def _insert_token(conn, *, user_id, token, created_at):
    await conn.execute(
        text(
            "INSERT INTO public.oauth_access_tokens "
            "(resource_owner_id, token, created_at) "
            "VALUES (:user_id, :token, :created_at)"
        ),
        {"user_id": user_id, "token": token, "created_at": created_at},
    )


async def _display_names(conn, uids) -> dict[str, str]:
    rows = await conn.execute(
        text("SELECT auth_uid, display_name FROM users WHERE auth_uid = ANY(:uids)"),
        {"uids": uids},
    )
    return {auth_uid: name for auth_uid, name in rows.all()}


async def test_renames_from_the_latest_token_else_falls_back(_migrated_db):
    _task_url, osm_url = _migrated_db
    tag = uuid4().hex[:6]
    from_token, email_name, no_token, taken, other_sub, kept, holder = (
        str(uuid4()) for _ in range(7)
    )
    uids = [from_token, email_name, no_token, taken, other_sub, kept, holder]
    engine = create_async_engine(osm_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(_TOKENS_DDL))

            def email(uid):
                return f"{_short(uid)}.{tag}@example.com"

            ids = {
                uid: await _insert_user(
                    conn, auth_uid=uid, email=email(uid), display_name=email(uid)
                )
                for uid in [from_token, email_name, no_token, taken, other_sub]
            }
            await _insert_user(
                conn,
                auth_uid=kept,
                email=f"kept.{tag}@example.com",
                display_name=f"Kept {tag}",
            )
            # Someone else already has this name, in other case and full-width
            # letters (OSM compares after NFKC, case-insensitively).
            await _insert_user(
                conn,
                auth_uid=holder,
                email=f"holder.{tag}@example.com",
                display_name=f"ＴＡＫＥＮ NAME {tag}",
            )

            # The latest token wins over an older one.
            for name, created_at in [
                (f"Old Name {tag}", datetime(2025, 1, 1)),
                (f"Alice Example {tag}", datetime(2026, 6, 1)),
            ]:
                await _insert_token(
                    conn,
                    user_id=ids[from_token],
                    token=_jwt({"sub": from_token, "name": name}),
                    created_at=created_at,
                )
            await _insert_token(
                conn,
                user_id=ids[email_name],
                token=_jwt({"sub": email_name, "name": email(email_name)}),
                created_at=datetime(2026, 6, 1),
            )
            await _insert_token(
                conn,
                user_id=ids[taken],
                token=_jwt({"sub": taken, "name": f"Taken Name {tag}"}),
                created_at=datetime(2026, 6, 1),
            )
            # A token whose subject is someone else is not trusted for a name.
            await _insert_token(
                conn,
                user_id=ids[other_sub],
                token=_jwt({"sub": str(uuid4()), "name": f"Mallory {tag}"}),
                created_at=datetime(2026, 6, 1),
            )

            await conn.run_sync(migration.rename_email_display_names)

        async with engine.connect() as conn:
            assert await _display_names(conn, uids) == {
                from_token: f"Alice Example {tag}",
                email_name: f"TDEI user {_short(email_name)}",
                no_token: f"TDEI user {_short(no_token)}",
                taken: f"Taken Name {tag} {_short(taken)}",
                other_sub: f"TDEI user {_short(other_sub)}",
                kept: f"Kept {tag}",
                holder: f"ＴＡＫＥＮ NAME {tag}",
            }

        # Re-running finds nothing of these left to rename.
        async with engine.begin() as conn:
            await conn.run_sync(migration.rename_email_display_names)
            assert (await _display_names(conn, [from_token]))[from_token] == (
                f"Alice Example {tag}"
            )
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM users WHERE auth_uid = ANY(:uids)"), {"uids": uids}
            )
            await conn.execute(text("DROP TABLE IF EXISTS public.oauth_access_tokens"))
        await engine.dispose()


async def test_a_user_that_fails_is_left_as_it_was_and_the_rest_still_run(
    _migrated_db,
):
    _task_url, osm_url = _migrated_db
    tag = uuid4().hex[:6]
    failing, fine = str(uuid4()), str(uuid4())
    engine = create_async_engine(osm_url)
    try:
        async with engine.begin() as conn:
            for uid in (failing, fine):
                address = f"{_short(uid)}.{tag}@example.com"
                await _insert_user(
                    conn, auth_uid=uid, email=address, display_name=address
                )
            # Without a tokens table every user falls back; the update of the
            # failing one raises, as a unique-index race would.
            await conn.execute(
                text(
                    "CREATE FUNCTION pg_temp_fail_rename() RETURNS trigger AS $$ "
                    f"BEGIN IF NEW.auth_uid = '{failing}' THEN "
                    "RAISE EXCEPTION 'simulated failure'; END IF; "
                    "RETURN NEW; END $$ LANGUAGE plpgsql"
                )
            )
            await conn.execute(
                text(
                    "CREATE TRIGGER fail_rename BEFORE UPDATE ON users "
                    "FOR EACH ROW EXECUTE FUNCTION pg_temp_fail_rename()"
                )
            )

            renamed = await conn.run_sync(migration.rename_email_display_names)
            assert renamed >= 1

            names = await _display_names(conn, [failing, fine])
            assert names[failing] == f"{_short(failing)}.{tag}@example.com"
            assert names[fine] == f"TDEI user {_short(fine)}"
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DROP TRIGGER IF EXISTS fail_rename ON users"))
            await conn.execute(text("DROP FUNCTION IF EXISTS pg_temp_fail_rename()"))
            await conn.execute(
                text("DELETE FROM users WHERE auth_uid = ANY(:uids)"),
                {"uids": [failing, fine]},
            )
        await engine.dispose()
