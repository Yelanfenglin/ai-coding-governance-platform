"""A1b 0010：users.is_platform_admin（SQL 内联，镜像无需 infra/）。"""

from __future__ import annotations

from alembic import op

revision = "0010_platform_admin"
down_revision = "0009_git_integrations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "alter table control.users "
        "add column if not exists is_platform_admin boolean not null default false"
    )


def downgrade() -> None:
    op.execute("alter table control.users drop column if exists is_platform_admin")
