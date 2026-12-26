"""v5.89.356: ON DELETE rules for every FK into users / properties / analyses, plus hot indexes

Revision ID: b8d2f4a6c9e1
Revises: a4c7e1b9d2f6

Deleting a property or an account failed on PostgreSQL whenever a child row
existed in one of roughly thirty tables whose foreign keys carried no ON DELETE
rule (reasoning_*, property_watches, consent_records, share_links, ...). The
ORM only cascaded Property -> Analysis/Document. Rule: a NOT NULL child column
cannot exist without its parent, so CASCADE; a nullable column is telemetry or
an optional link, so SET NULL. Data-driven at migration time from the live
schema so nothing is missed. SQLite is skipped (constraints cannot be altered
in place; create_all with the updated models covers new dev databases).
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = 'b8d2f4a6c9e1'
down_revision: Union[str, None] = 'a4c7e1b9d2f6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PARENTS = ('users', 'properties', 'analyses',
           # second-level parents: rows in these tables are themselves removed by a
           # cascade from the three above, so their children need rules too or the
           # cascade stops with an FK error (found by SQLite with foreign_keys=ON).
           'property_watches', 'agents', 'inspectors', 'agent_briefings', 'agent_shares',
           'inspector_reports', 'documents', 'referrals', 'scout_profiles')


def _is_postgres(bind):
    return bind.dialect.name == 'postgresql'


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if _is_postgres(bind):
        for table in inspector.get_table_names():
            cols = {c['name']: c for c in inspector.get_columns(table)}
            for fk in inspector.get_foreign_keys(table):
                if fk.get('referred_table') not in PARENTS or not fk.get('name'):
                    continue
                if len(fk['constrained_columns']) != 1:
                    continue
                col = fk['constrained_columns'][0]
                want = 'SET NULL' if cols[col].get('nullable', True) else 'CASCADE'
                have = (fk.get('options') or {}).get('ondelete')
                if have and have.upper() == want:
                    continue
                op.drop_constraint(fk['name'], table, type_='foreignkey')
                op.create_foreign_key(fk['name'], table, fk['referred_table'],
                                      [col], fk['referred_columns'], ondelete=want)
    # Hot-query indexes (both dialects).
    existing = set()
    for table in ('gtm_funnel_events', 'agent_alerts'):
        if inspector.has_table(table):
            existing |= {ix['name'] for ix in inspector.get_indexes(table)}
    if inspector.has_table('gtm_funnel_events') and 'ix_gtm_funnel_session_stage_created' not in existing:
        op.create_index('ix_gtm_funnel_session_stage_created', 'gtm_funnel_events',
                        ['session_id', 'stage', 'created_at'])
    if inspector.has_table('agent_alerts') and 'ix_agent_alerts_watch_type_created' not in existing:
        op.create_index('ix_agent_alerts_watch_type_created', 'agent_alerts',
                        ['watch_id', 'alert_type', 'created_at'])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table('gtm_funnel_events'):
        op.drop_index('ix_gtm_funnel_session_stage_created', table_name='gtm_funnel_events')
    if inspector.has_table('agent_alerts'):
        op.drop_index('ix_agent_alerts_watch_type_created', table_name='agent_alerts')
    # The ON DELETE rules are left in place; removing them re-creates the bug.
