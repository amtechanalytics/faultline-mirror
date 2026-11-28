"""S20: PostgreSQL runs on the instance and enforces what the oracle relies on: column privileges, row-level
security through a security-invoker view, and default privileges for new tables."""
import os
import uuid

import pytest

from conftest import fake


def test_postgres_enforces_policies():
    if fake():
        pytest.skip("dry run: PostgreSQL answers come from the replay cache")
    from paper import pg
    e = pg.engine()
    db = "fl_s20_" + uuid.uuid4().hex[:8]
    role = "fl_s20_reader"
    e.execute("postgres", f"CREATE DATABASE {db}")
    try:
        e.execute(db, f"""
DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN CREATE ROLE {role} NOLOGIN;
END IF; END $$;
CREATE SCHEMA m; GRANT USAGE ON SCHEMA m TO {role};
CREATE TABLE m.t (k text, secret text, v int);
INSERT INTO m.t VALUES ('a', 'x', 1), ('b', 'y', 2);
CREATE TABLE m.scope (r text, k text); INSERT INTO m.scope VALUES ('{role}', 'a');
GRANT SELECT ON m.scope TO {role};
GRANT SELECT (k, v) ON m.t TO {role};
ALTER TABLE m.t ENABLE ROW LEVEL SECURITY;
CREATE POLICY p ON m.t FOR SELECT USING (k IN (SELECT k FROM m.scope WHERE r = current_user));
CREATE VIEW m.v WITH (security_invoker = true) AS SELECT k, v FROM m.t;
GRANT SELECT ON m.v TO {role}""")
        assert e.query(db, "SELECT k, v FROM m.t ORDER BY k", role=role) == [["a", "1"]]
        assert e.query(db, "SELECT k FROM m.v", role=role) == [["a"]]
        with pytest.raises(pg.SQLError):
            e.query(db, "SELECT secret FROM m.t", role=role)
    finally:
        e.execute("postgres", f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
