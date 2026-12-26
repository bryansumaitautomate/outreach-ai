"""Run the test suite against a real PostgreSQL server, the production backend.

    OUTREACH_TEST_PG="host=127.0.0.1 port=5432 user=postgres" \\
        python3 tests/pg_suite.py

The default suite uses SQLite, which hides whole classes of production bugs
(different exceptions, transaction rules, SQL dialect). This points every
db.connect() at a throwaway Postgres database instead. The role must be allowed
to CREATE DATABASE; only databases named outreach_test_* are created or dropped.
Needs psycopg. Never point it at a server that holds real data.
"""
import collections
import os
import re
import sqlite3
import subprocess
import sys
import time
import unittest
import uuid
from pathlib import Path

SERVER = os.environ.get("OUTREACH_TEST_PG", "").strip()
PREFIX = "outreach_test_"
WORKERS = 3
KEEP = 10       # databases kept open per worker before the oldest is dropped

# Tests of the SQLite backend itself.
SQLITE_ONLY = {
    "test_fresh_db_gets_current_schema_and_version",
    "test_concurrent_writer_blocked_then_succeeds_after_seed",
    "test_failed_begin_leaves_gate_clean_and_retry_succeeds",
    "test_failed_commit_rolls_back_and_connection_recovers",
    "test_config_change_blocked_during_pass",
}


def dsn(name):
    return f"{SERVER} dbname={name}"


def redirect():
    import psycopg
    from outreach import config, db, pg
    db._DB_ERRORS += pg.error_types()
    admin = psycopg.connect(dsn("postgres"), autocommit=True)
    made, by_path = [], {}

    def connect(path=None):
        name = by_path.get(str(path))
        if name is None:
            name = PREFIX + uuid.uuid4().hex[:16]
            admin.execute(f"CREATE DATABASE {name} TEMPLATE {PREFIX}tpl STRATEGY FILE_COPY")
            made.append(name)
            if str(path) != ":memory:":
                by_path[str(path)] = name
            if len(made) > KEEP:
                admin.execute(f"DROP DATABASE IF EXISTS {made.pop(0)} WITH (FORCE)")
        config.PG_DSN = dsn(name)
        conn = pg.connect()
        opener = conn._connect

        def reopen(target=dsn(name)):       # later links go to the same database
            config.PG_DSN = target
            return opener()
        conn._connect = reopen
        return conn

    real = sqlite3.connect
    db.connect = connect
    # A few tests open the server's database file directly to set up odd rows.
    sqlite3.connect = lambda p, *a, **k: (connect(p) if str(p) in by_path
                                          else real(p, *a, **k))


class PostgresTest(unittest.TestCase):
    """Behaviour only the Postgres adapter has."""

    def setUp(self):
        from outreach import db
        self.conn = db.connect(":memory:")

    def _kill(self):
        import psycopg
        from outreach import config
        name = config.PG_DSN.split("dbname=")[1]
        with psycopg.connect(dsn("postgres"), autocommit=True) as admin:
            admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                          "WHERE datname=%s", (name,))
        time.sleep(0.1)

    def test_survives_a_dropped_connection(self):
        from outreach import db, models
        self._kill()
        self.assertEqual(self.conn.execute("SELECT 1").fetchone()[0], 1)
        self._kill()
        self.conn._link().used = 0          # idle long enough to be checked
        models.create_contact_list(self.conn, "after a drop")
        with self.assertRaises(Exception):
            with db.atomic(self.conn):
                self.conn.execute("INSERT INTO contact_lists (name) VALUES ('lost')")
                self._kill()
                self.conn.execute("INSERT INTO contact_lists (name) VALUES ('lost')")
        with db.atomic(self.conn):
            self.conn.execute("INSERT INTO contact_lists (name) VALUES ('kept')")
        names = [r[0] for r in self.conn.execute(
            "SELECT name FROM contact_lists ORDER BY id").fetchall()]
        self.assertEqual(names, ["after a drop", "kept"])

    def test_threads_do_not_share_a_transaction(self):
        import threading
        from outreach import db, models
        def other():
            with db.atomic(self.conn):
                self.conn.execute("INSERT INTO contact_lists (name) VALUES ('theirs')")
            self.conn.release()
        with self.assertRaises(KeyError):
            with db.atomic(self.conn):
                self.conn.execute("INSERT INTO contact_lists (name) VALUES ('mine')")
                t = threading.Thread(target=other)
                t.start()
                t.join(20)
                raise KeyError
        self.assertEqual([x["name"] for x in models.list_contact_lists(self.conn)], ["theirs"])

    def test_simultaneous_passes_email_each_person_once(self):
        import threading
        from datetime import datetime, timezone
        from outreach import models
        camp = models.create_campaign(self.conn, {"name": "C", "quiet_start": "00:00",
                                                  "quiet_end": "00:00"})
        models.set_steps(self.conn, camp, [{"subject": "s", "body": "b"}])
        for i in range(4):
            models.upsert_contact(self.conn, {"first_name": "P", "email": f"p{i}@x.example"})
        models.generate_messages(self.conn, camp)
        for m in models.list_messages(self.conn):
            models.approve_message(self.conn, m["id"], m["revision"], m["email"])
        sent, gate = [], threading.Barrier(2)
        def send(to, *a, **k):
            sent.append(to)
            time.sleep(0.05)
        def go():
            gate.wait()
            models.run_send_simulation(self.conn, camp, now=datetime.now(timezone.utc),
                                       send_fn=send)
        threads = [threading.Thread(target=go) for _ in range(2)]
        [t.start() for t in threads]
        [t.join(30) for t in threads]
        self.assertEqual(sorted(sent), [f"p{i}@x.example" for i in range(4)])

    def test_concurrent_add_of_same_person_is_handled_once(self):
        import threading
        from unittest import mock
        from outreach import api, db as dbmod, models
        models.set_actor("owner@example.com")
        self.addCleanup(models.set_actor, None)
        camp = models.create_campaign(self.conn, {"name": "Race"})
        original = dbmod.insert_many
        gate = threading.Barrier(2, timeout=10)

        def insert_many(conn, table, columns, rows, suffix=""):
            if table == "contacts":
                gate.wait()
            return original(conn, table, columns, rows, suffix)

        results = []

        def go():
            models.set_actor("owner@example.com")
            try:
                status, body = api.campaign_people_add(
                    self.conn, {}, {"text": "same@x.example"}, camp)
                results.append((status, body))
            except api.ApiError as e:
                results.append((e.status, {"error": e.message}))
            except Exception as e:      # would be a 500 through the server
                results.append((500, {"error": repr(e)}))
            finally:
                models.set_actor(None)

        with mock.patch.object(dbmod, "insert_many", side_effect=insert_many):
            threads = [threading.Thread(target=go) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
        self.assertEqual(sorted(s for s, _ in results), [200, 409], results)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM contacts WHERE email='same@x.example'"
        ).fetchone()[0], 1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM campaign_people WHERE campaign_id=?", (camp,)
        ).fetchone()[0], 1)
        self.assertEqual(self.conn.execute(
            "SELECT own_people FROM campaigns WHERE id=?", (camp,)
        ).fetchone()[0], 1)
        overview = models.campaign_people_overview(
            self.conn, models.get_campaign(self.conn, camp))
        self.assertEqual((overview["own_people"], overview["total"]), (True, 1))
        conflict = next(b for s, b in results if s == 409)
        self.assertIn("just added", conflict["error"])

    def test_schema_runs_once_and_upgrades_the_old_layout(self):
        from outreach import models, pg
        c = self.conn
        c.executescript(
            "DELETE FROM app_schema; DROP INDEX suppressions_owner_email; "
            "DROP INDEX suppressions_owner_domain; "
            "ALTER TABLE suppressions DROP COLUMN owner_email; "
            "ALTER TABLE suppressions ADD CONSTRAINT suppressions_email_key UNIQUE (email); "
            "ALTER TABLE suppressions ADD CONSTRAINT suppressions_domain_key UNIQUE (domain); "
            "ALTER TABLE meetings DROP COLUMN owner_email; "
            "INSERT INTO suppressions (email) VALUES ('kept@x.example'); "
            "INSERT INTO contacts (first_name, owner_email) VALUES ('A', 'a@a.example'); "
            "INSERT INTO meetings (contact_id, scheduled_at) SELECT id, '2030-01-01' FROM contacts")
        pg._ensure_schema(c)
        self.assertEqual(models.list_meetings(c)[0]["owner_email"], "a@a.example")
        self.assertIn("kept@x.example", models.suppression_sets(c, "b@b.example")[0])
        for owner in ("a@a.example", "b@b.example"):
            models.set_actor(owner)
            self.assertTrue(models.add_suppression(c, email="same@x.example"))
        models.set_actor(None)
        # Chats from before turns were claimed keep working after the upgrade.
        c.execute("DELETE FROM app_schema")
        c.executescript(
            "DROP TABLE nova_proposals; DROP TABLE nova_turns; "
            "ALTER TABLE nova_threads DROP COLUMN revision; "
            "ALTER TABLE nova_threads DROP COLUMN turn_id; "
            "INSERT INTO users (email, password_hash) VALUES ('u@u.example', 'x'); "
            "INSERT INTO nova_threads (user_id, workspace, title, messages, updated) "
            "SELECT id, email, 't', '[]', '' FROM users")
        pg._ensure_schema(c)
        row = c.execute("SELECT revision, turn_id FROM nova_threads").fetchone()
        self.assertEqual((row[0], row[1]), (0, None))
        self.assertEqual(c.execute("SELECT COUNT(*) FROM nova_turns").fetchone()[0], 0)
        ran = []
        c.executescript = ran.append
        pg._ensure_schema(c)
        self.assertEqual(ran, [])


def _tests(suite):
    for t in suite:
        if isinstance(t, unittest.TestSuite):
            yield from _tests(t)
        else:
            yield t


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    load = unittest.defaultTestLoader.loadTestsFromNames
    if sys.argv[1:2] == ["--worker"]:
        redirect()
        chosen = unittest.TestSuite(t for t in _tests(load(sys.argv[2:]))
                                    if t._testMethodName not in SQLITE_ONLY)
        return not unittest.TextTestRunner(verbosity=0).run(chosen).wasSuccessful()
    if not SERVER:
        raise SystemExit("set OUTREACH_TEST_PG to a scratch Postgres server")
    import psycopg
    from outreach import config, pg
    admin = psycopg.connect(dsn("postgres"), autocommit=True)

    def drop_all():
        for (name,) in admin.execute("SELECT datname FROM pg_database").fetchall():
            if name.startswith(PREFIX):
                admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
    drop_all()
    admin.execute(f"CREATE DATABASE {PREFIX}tpl")
    config.PG_DSN = dsn(PREFIX + "tpl")
    pg.connect().close()
    names = sys.argv[1:] or [
        "tests.test_core", "tests.test_server", "tests.test_nova",
        "tests.test_replies", "tests.pg_suite",
    ]
    count = collections.Counter(t.id().rsplit(".", 1)[0] for t in _tests(load(names))
                                if t._testMethodName not in SQLITE_ONLY)
    groups = [[0, []] for _ in range(WORKERS)]
    weight = lambda k: count[k] * (4 if "test_server" in k or "test_nova" in k else 1)
    for k in sorted(count, key=weight, reverse=True):
        g = min(groups, key=lambda g: g[0])
        g[0] += weight(k)
        g[1].append(k)
    procs = [subprocess.Popen([sys.executable, "-W", "ignore", __file__, "--worker", *g[1]],
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
             for g in groups]
    outs = [p.communicate()[1] for p in procs]
    ran = sum(int(n) for o in outs for n in re.findall(r"^Ran (\d+) test", o, re.M))
    for p, o in zip(procs, outs):
        if p.returncode:
            print(o)
    drop_all()
    ok = ran == sum(count.values()) and not any(p.returncode for p in procs)
    print(f"Postgres: ran {ran} of {sum(count.values())} tests:", "OK" if ok else "FAILED")
    return not ok


if __name__ == "__main__":
    raise SystemExit(main())
