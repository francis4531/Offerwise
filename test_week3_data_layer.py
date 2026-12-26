"""test_week3_data_layer.py — v5.89.356

Deleting a property or an account must actually delete, on a database that
enforces foreign keys. SQLite now runs with PRAGMA foreign_keys=ON (models.py),
so this test exercises the same ON DELETE rules PostgreSQL gets from alembic
b8d2f4a6c9e1. Before this, roughly thirty child tables had no rule and the
DELETE failed with a 500 in production while passing in tests.
"""
import os
import unittest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('DATABASE_URL', 'sqlite:////tmp/offerwise_week3_cascade.db')


class TestDeleteCascades(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from app import app, db
        from sqlalchemy import text
        cls.app, cls.db = app, db
        with app.app_context():
            db.create_all()
            # conftest points every module at one shared SQLite file. If that
            # file predates the ON DELETE rules, create_all will not alter the
            # existing tables; rebuild the schema so the rules are present.
            if db.engine.url.drivername.startswith('sqlite'):
                with db.engine.connect() as c:
                    rules = [r[6] for r in c.execute(text('PRAGMA foreign_key_list("share_links")'))]
                if rules and all(r == 'NO ACTION' for r in rules):
                    db.session.remove()
                    db.drop_all()
                    db.create_all()

    def _seed(self):
        import models as m
        db = self.db
        import uuid
        u = m.User(email='cascade_%s@test.offerwise.ai' % uuid.uuid4().hex[:8], name='Cascade')
        db.session.add(u); db.session.flush()
        p = m.Property(user_id=u.id, address='1 Cascade Ln')
        db.session.add(p); db.session.flush()
        a = m.Analysis(property_id=p.id)
        db.session.add(a); db.session.flush()
        rows = [
            m.Document(property_id=p.id, document_type='inspection', filename='x.pdf', file_path='/tmp/x.pdf'),
            m.ConsentRecord(user_id=u.id, consent_type='tos', consent_version='1', analysis_id=a.id),
            m.Comparison(user_id=u.id, property1_analysis_id=a.id),
            m.CreditTransaction(user_id=u.id),
            m.PropertyWatch(user_id=u.id, address='1 Cascade Ln', analysis_id=a.id),
            m.IssueConfirmation(user_id=u.id, analysis_id=a.id, system='roof', verdict='confirmed'),
            m.ShareLink(token='tok%s' % uuid.uuid4().hex[:12], user_id=u.id, property_id=p.id, snapshot_json='{}'),
            m.Ticket(user_id=u.id, subject='s', source='web', property_id=p.id),
        ]
        for cls_name, kw in (('ReasoningFinding', dict(analysis_id=a.id, property_id=p.id)),):
            cls = getattr(m, cls_name, None)
            if cls is not None:
                try:
                    rows.append(cls(**kw))
                except TypeError:
                    pass
        for r in rows:
            db.session.add(r)
        db.session.commit()
        uid, pid, aid = u.id, p.id, a.id
        # a request handler deletes from a fresh session; mirror that
        db.session.remove()
        return uid, pid, aid

    def _count_refs(self, uid, pid, aid):
        from sqlalchemy import text
        n = 0
        insp = self.db.inspect(self.db.engine)
        with self.db.engine.connect() as c:
            for table in insp.get_table_names():
                for fk in insp.get_foreign_keys(table):
                    parent = fk.get('referred_table')
                    if parent not in ('users', 'properties', 'analyses'):
                        continue
                    col = fk['constrained_columns'][0]
                    val = {'users': uid, 'properties': pid, 'analyses': aid}[parent]
                    n += c.execute(text(f'SELECT COUNT(*) FROM "{table}" WHERE "{col}" = :v'), {'v': val}).scalar()
        return n

    def test_every_fk_into_parents_has_a_rule(self):
        import models as m
        missing = []
        for table in m.db.metadata.sorted_tables:
            for col in table.columns:
                for fk in col.foreign_keys:
                    if fk.column.table.name in ('users', 'properties', 'analyses') and not fk.ondelete:
                        missing.append(f'{table.name}.{col.name}')
        self.assertEqual(missing, [], missing)

    def test_delete_property_removes_children(self):
        import models as m
        with self.app.app_context():
            uid, pid, aid = self._seed()
            self.db.session.delete(m.Property.query.get(pid))
            self.db.session.commit()
            self.assertIsNone(m.Analysis.query.get(aid))
            self.assertEqual(m.ShareLink.query.filter_by(property_id=pid).count(), 0)
            # nullable links are nulled, not deleted
            self.assertEqual(m.ConsentRecord.query.filter_by(user_id=uid).count(), 1)
            self.assertIsNone(m.ConsentRecord.query.filter_by(user_id=uid).first().analysis_id)
            self.db.session.delete(m.User.query.get(uid)); self.db.session.commit()

    def test_delete_user_leaves_no_references(self):
        import models as m
        with self.app.app_context():
            uid, pid, aid = self._seed()
            self.assertGreater(self._count_refs(uid, pid, aid), 5)
            self.db.session.delete(m.User.query.get(uid))
            self.db.session.commit()
            self.assertEqual(self._count_refs(uid, pid, aid), 0)
            self.assertIsNone(m.Property.query.get(pid))

    def test_sqlite_enforces_foreign_keys(self):
        from sqlalchemy import text
        with self.app.app_context():
            with self.db.engine.connect() as c:
                self.assertEqual(c.execute(text('PRAGMA foreign_keys')).scalar(), 1)


if __name__ == '__main__':
    unittest.main()
