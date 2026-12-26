"""v5.89.354: users.email_verified_at (mailbox proof required for admin) + stripe_events ledger

Revision ID: a4c7e1b9d2f6
Revises: f1a9c3e7b5d2

Admin rights used to be "session email is in ADMIN_EMAILS". /auth/register could
create or claim such an account with no mailbox proof. This column is set by the
flows that do prove it (OAuth callbacks, magic link, completed password reset)
and is_admin() requires it. Backfill: users who ever signed in through OAuth or
a magic link already proved the mailbox, so they are marked at upgrade time.
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = 'a4c7e1b9d2f6'
down_revision: Union[str, None] = 'f1a9c3e7b5d2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table, column):
    bind = op.get_bind()
    insp = sa.inspect(bind)
    return column in {c['name'] for c in insp.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table('stripe_events'):
        op.create_table(
            'stripe_events',
            sa.Column('event_id', sa.String(64), primary_key=True),
            sa.Column('event_type', sa.String(80)),
            sa.Column('received_at', sa.DateTime()),
        )
    if not _has_column('users', 'email_verified_at'):
        op.add_column('users', sa.Column('email_verified_at', sa.DateTime(), nullable=True))
    op.execute(sa.text(
        "UPDATE users SET email_verified_at = COALESCE(last_login, created_at) "
        "WHERE email_verified_at IS NULL AND ("
        "google_id IS NOT NULL OR auth_provider IN ('google','facebook','apple','github','magic_link'))"))


def downgrade() -> None:
    if _has_column('users', 'email_verified_at'):
        op.drop_column('users', 'email_verified_at')
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table('stripe_events'):
        op.drop_table('stripe_events')
