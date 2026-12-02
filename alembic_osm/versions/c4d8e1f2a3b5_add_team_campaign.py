"""link a TDEI campaign to a team

A workspace lead can link a TDEI campaign (referral code) to a team. The team's
invite QR then carries the code, so someone not yet in the workspace's project
group can join the group and the team from one scan (AB#4680). Both columns are
nullable: a team without a campaign keeps the existing join flow.

Only ``public.teams`` changes. Its copies in the ``workspace-<id>`` schemas are
empty, never read, and dropped (see ``SERVICE_TABLES``), so this migration does
not visit them.

Revision ID: c4d8e1f2a3b5
Revises: a7f3c9e2d1b8
Create Date: 2026-12-02 00:00:00.000000

"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

# revision identifiers, used by Alembic.
revision: str = "c4d8e1f2a3b5"
down_revision: Union[str, None] = "a7f3c9e2d1b8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("teams", sa.Column("campaign_id", UUID(as_uuid=True), nullable=True))
    op.add_column("teams", sa.Column("campaign_code", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("teams", "campaign_code")
    op.drop_column("teams", "campaign_id")
