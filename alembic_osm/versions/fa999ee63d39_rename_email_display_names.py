"""rename OSM users whose display name is their own email

The OSM display name is public. Older code named TDEI users after their email:
the token bridge took the token's ``preferred_username``, which in TDEI is the
email, and tasking projects named the members they added after TDEI's
``username``, also the email. #173 fixed both, and renames such a user when
they next present a token, but users who never come back keep their email.

This renames them now, as #173 would:

* After the ``name`` claim of the user's latest token in
  ``public.oauth_access_tokens``. The token bridge stores each token it
  mirrors there as the raw JWT, and old ones are kept, so a user who has ever
  used Workspaces has one. The bridge mirrors only tokens it has verified, so
  the claims are read without verifying the token again.
* To ``TDEI user <id>`` when there is no such token or its name isn't usable
  (e.g. it is itself an email). That is mostly members added to a tasking
  project who have never signed in. The token bridge replaces it with their
  name when they do.

The naming rules are a snapshot of ``osm_display_name_from`` and
``choose_osm_display_name`` (``api/core/security.py``) as of this revision.

Each user is renamed in its own savepoint, so one that fails (e.g. a name
taken by someone signing up at the same moment) is reported and left as it
was, without failing startup. Re-running only touches rows still named after
their email.

Revision ID: fa999ee63d39
Revises: a7f3c9e2d1b8
Create Date: 2026-12-01 00:00:00.000000

"""

import base64
import json
import re
from typing import Sequence, Union

from alembic import op
from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection

# revision identifiers, used by Alembic.
revision: str = "fa999ee63d39"
down_revision: Union[str, None] = "a7f3c9e2d1b8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# osm_display_name_from's rules as of this revision.
_BAD_CHARS = re.compile(r"[/;.,?%#\x00-\x08\x0b\x0c\x0e-\x1f\x7f￾￿]")
_RESERVED = frozenset(
    {
        "new",
        "terms",
        "save",
        "confirm",
        "confirm-email",
        "go_public",
        "reset-password",
        "forgot-password",
        "suspended",
    }
)
_USER_N = re.compile(r"^user_\d+$", re.IGNORECASE)
_EMAIL_SHAPED = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def display_name_from(name: str | None) -> str | None:
    """A display name OSM will accept, made from a person's name, or None."""
    if not name or _EMAIL_SHAPED.match(name.strip()):
        return None
    cleaned = " ".join(_BAD_CHARS.sub(" ", name).split())[:255].rstrip()
    if len(cleaned) < 3 or cleaned.lower() in _RESERVED or _USER_N.match(cleaned):
        return None
    return cleaned


def name_claim(token: str | None, auth_uid: str) -> str | None:
    """The ``name`` claim of a stored token, if it is this user's JWT."""
    if not token:
        return None
    try:
        payload = token.split(".")[1]
        claims = json.loads(
            base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        )
    except (IndexError, ValueError):
        return None
    if not isinstance(claims, dict) or str(claims.get("sub")) != auth_uid:
        return None
    name = claims.get("name")
    return name if isinstance(name, str) else None


def choose_display_name(conn: Connection, name: str | None, auth_uid: str) -> str:
    """choose_osm_display_name as of this revision: the name if no other user
    has it, compared as OSM does, else a fallback with part of the id."""
    short_id = auth_uid.replace("-", "")[:8]
    base = display_name_from(name)
    if base:
        candidates = [base, f"{base[:246]} {short_id}"]
    else:
        candidates = [f"TDEI user {short_id}", f"TDEI user {auth_uid}"]
    for candidate in candidates:
        taken = conn.execute(
            text(
                "SELECT 1 FROM public.users "
                "WHERE lower(NORMALIZE(display_name, NFKC)) "
                "= lower(NORMALIZE(:name, NFKC)) "
                "AND auth_uid IS DISTINCT FROM :auth_uid LIMIT 1"
            ),
            {"name": candidate, "auth_uid": auth_uid},
        ).first()
        if taken is None:
            return candidate
    # The last candidate holds the whole auth_uid, so it is as good as unique.
    return candidates[-1]


def rename_email_display_names(conn: Connection) -> int:
    """Rename every TDEI user whose display name is their own email. Returns
    how many were renamed."""
    if inspect(conn).has_table("oauth_access_tokens", schema="public"):
        latest_token = (
            "(SELECT t.token FROM public.oauth_access_tokens t "
            "WHERE t.resource_owner_id = u.id "
            "ORDER BY t.created_at DESC, t.id DESC LIMIT 1)"
        )
    else:
        latest_token = "NULL"
    rows = conn.execute(
        text(
            f"SELECT u.auth_uid, {latest_token} FROM public.users u "
            "WHERE u.auth_provider = 'TDEI' AND lower(u.display_name) = lower(u.email)"
        )
    ).all()

    renamed = 0
    for auth_uid, token in rows:
        try:
            with conn.begin_nested():
                display_name = choose_display_name(
                    conn, name_claim(token, auth_uid), auth_uid
                )
                conn.execute(
                    text(
                        "UPDATE public.users SET display_name = :display_name "
                        "WHERE auth_provider = 'TDEI' AND auth_uid = :auth_uid "
                        "AND lower(display_name) = lower(email)"
                    ),
                    {"display_name": display_name, "auth_uid": auth_uid},
                )
            renamed += 1
        except Exception as e:
            print(f"OSM user {auth_uid}: not renamed: {type(e).__name__}: {e}")
    print(f"Renamed {renamed} of {len(rows)} OSM user(s) named after their email")
    return renamed


def upgrade() -> None:
    bind = op.get_bind()
    # `users` is owned by the OSM Rails website, not this tree; guard so the
    # migration is a no-op if it hasn't been created yet.
    if not inspect(bind).has_table("users", schema="public"):
        return
    rename_email_display_names(bind)


def downgrade() -> None:
    # Putting the email addresses back would publish them again.
    pass
