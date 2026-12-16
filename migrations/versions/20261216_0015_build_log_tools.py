"""record the tools each release added or changed, to judge a week later whether they got used"""

import sqlalchemy as sa
from alembic import op

revision = "20261216_0015"
down_revision = "20261028_0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("build_log", sa.Column("tools", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("build_log", "tools")
