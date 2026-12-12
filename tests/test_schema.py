import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, inspect, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from pipeline.db import Base, ReviewEvent, ReviewQueue, SchemaMismatchError, init_db


class SchemaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        path = Path(self.temp.name) / "schema.db"
        self.engine = create_engine(f"sqlite:///{path.as_posix()}")
        self.addCleanup(self.engine.dispose)

    def test_existing_incompatible_database_is_not_modified(self):
        with self.engine.begin() as connection:
            connection.execute(text("CREATE TABLE invoices (id INTEGER PRIMARY KEY, total NUMERIC)"))
            connection.execute(text("INSERT INTO invoices (id, total) VALUES (42, 118)"))
        with patch("pipeline.db.engine", self.engine):
            with self.assertRaisesRegex(SchemaMismatchError, "Configure a fresh database"):
                init_db()
            app_path = Path(__file__).resolve().parent.parent / "app" / "review.py"
            app = AppTest.from_file(str(app_path)).run(timeout=20)
            self.assertFalse(app.exception)
            self.assertTrue(any("Configure a fresh database" in error.value for error in app.error))
        self.assertEqual(inspect(self.engine).get_table_names(), ["invoices"])
        with self.engine.connect() as connection:
            self.assertEqual(connection.execute(text("SELECT id, total FROM invoices")).one(), (42, 118))

    def test_review_events_cannot_be_changed_or_deleted(self):
        with patch("pipeline.db.engine", self.engine):
            init_db()
            init_db()
        with Session(self.engine) as session, session.begin():
            item = ReviewQueue(source_file="a.pdf", extracted_json="{}", issues="[]", status="pending")
            session.add(item)
            session.flush()
            session.add(ReviewEvent(
                review_id=item.id, action="rejected", reviewer="Reviewer",
                before_json="{}", after_json="{}", issues="[]",
            ))
        with self.assertRaises(IntegrityError):
            with Session(self.engine) as session, session.begin():
                session.execute(update(ReviewEvent).values(reviewer="Someone else"))
        with self.assertRaises(IntegrityError):
            with Session(self.engine) as session, session.begin():
                session.delete(session.scalar(select(ReviewEvent)))
        with Session(self.engine) as session:
            self.assertEqual(session.scalar(select(ReviewEvent)).reviewer, "Reviewer")

    def test_refuses_missing_review_history_protection(self):
        Base.metadata.create_all(self.engine)
        with self.engine.begin() as connection:
            connection.execute(text("DROP TRIGGER review_events_no_delete"))
        with patch("pipeline.db.engine", self.engine):
            with self.assertRaisesRegex(SchemaMismatchError, "protections are missing"):
                init_db()


if __name__ == "__main__":
    unittest.main()
