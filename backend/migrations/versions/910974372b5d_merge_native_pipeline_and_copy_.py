"""merge native pipeline and copy optimization heads

Revision ID: 910974372b5d
Revises: a9b7c4d2e610, d6e7f8a9b012
Create Date: 2026-12-01 16:58:02.864101

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by other data.
revision: str = '910974372b5d'
down_revision: Union[str, None] = ('a9b7c4d2e610', 'd6e7f8a9b012')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass