"""Tests for the SQLite->PostgreSQL SQL translation layer (outreach.pg).

These run WITHOUT a live Postgres: they exercise pg.translate() directly, the
pure function every statement passes through on the PG backend. This is the
layer that let an `IFNULL(...)` (SQLite-only; Postgres uses COALESCE) reach
Supabase and 500 the "Add company" endpoint, because the whole test suite
otherwise runs on SQLite where IFNULL is native.
"""
import pathlib
import re
import unittest

from outreach import pg


class TranslateTest(unittest.TestCase):
    def test_ifnull_becomes_coalesce(self):
        self.assertEqual(
            pg.translate("SELECT IFNULL(domain, '') FROM companies"),
            "SELECT COALESCE(domain, '') FROM companies",
        )

    def test_ifnull_case_and_spacing_insensitive(self):
        for src in ("ifnull(x,'')", "IfNull (x,'')", "IFNULL  (x,'')"):
            self.assertNotIn("null(", pg.translate(src).lower()
                             .replace("coalesce", ""))
            self.assertIn("COALESCE(", pg.translate(src))

    def test_nested_and_repeated_ifnull(self):
        out = pg.translate(
            "WHERE name=? AND IFNULL(domain,'')=IFNULL(?, '') "
            "AND lower(IFNULL(ct.email,''))=?")
        self.assertNotIn("IFNULL", out.upper())
        self.assertEqual(out.count("COALESCE("), 3)
        self.assertEqual(out.count("%s"), 3)   # ? -> %s too

    def test_qmark_to_placeholder(self):
        self.assertEqual(pg.translate("SELECT * FROM t WHERE a=? AND b=?"),
                         "SELECT * FROM t WHERE a=%s AND b=%s")

    def test_insert_or_ignore(self):
        out = pg.translate("INSERT OR IGNORE INTO t (a) VALUES (?)")
        self.assertIn("INSERT INTO t", out)
        self.assertIn("ON CONFLICT DO NOTHING", out)

    def test_datetime_now_translated(self):
        out = pg.translate("datetime('now','-13 days')")
        self.assertNotIn("datetime(", out)      # became to_char(... )

    def test_idless_insert_carries_own_returning(self):
        """Inserts into tables with no `id` column (join tables, keyed tables)
        must carry an explicit RETURNING so the shim does not append its default
        `RETURNING id`, which would reference a column that doesn't exist and
        500 on Supabase. contact_list_members is such a table."""
        sql = ("INSERT INTO contact_list_members (list_id, contact_id) "
               "VALUES (?,?) ON CONFLICT (list_id, contact_id) DO NOTHING "
               "RETURNING list_id")
        out = pg.translate(sql)
        # The shim only appends RETURNING id when none is present already.
        would_append = bool(pg._INSERT_RE.match(out)) and \
            not pg._RETURNING_RE.search(out)
        self.assertFalse(would_append, "shim would append RETURNING id")
        # ON CONFLICT must still precede RETURNING (valid SQL on both backends).
        self.assertLess(out.upper().index("ON CONFLICT"),
                        out.upper().index("RETURNING"))


class NoSqliteOnlyFuncReachesPostgresTest(unittest.TestCase):
    """Guard: every SQL function literal in the data layer must survive
    translation into something Postgres understands. Specifically, no IFNULL
    may remain after translate(). Scans the real source so a newly-added query
    using IFNULL fails here instead of in production."""

    def test_no_ifnull_survives_translation_of_models(self):
        src = (pathlib.Path(__file__).resolve().parent.parent
               / "outreach" / "models.py").read_text(encoding="utf-8")
        # Pull out every single/double/triple quoted string literal, which is
        # where SQL lives, then translate each and assert no IFNULL( remains.
        literals = re.findall(r'"""(.*?)"""|"([^"]*)"|\'([^\']*)\'', src, re.S)
        flat = " ".join(part for tup in literals for part in tup)
        self.assertIn("IFNULL", flat.upper(),
                      "sanity: models.py should contain IFNULL in SQL")
        self.assertNotIn("IFNULL(", pg.translate(flat).upper(),
                         "an IFNULL( would reach Postgres untranslated")


class CursorSurfaceTest(unittest.TestCase):
    """The PG _Cursor must mimic the sqlite3 cursor attributes the app uses
    (lastrowid, rowcount). Missing rowcount 500'd message approve on Supabase
    while SQLite tests stayed green."""

    def test_cursor_exposes_rowcount_and_lastrowid(self):
        class FakeCur:
            rowcount = 3
            def fetchone(self): return None
            def fetchall(self): return []
        c = pg._Cursor(FakeCur(), 42)
        self.assertEqual(c.rowcount, 3)
        self.assertEqual(c.lastrowid, 42)

    def test_null_cursor_has_rowcount(self):
        self.assertEqual(pg._NullCur().rowcount, -1)


if __name__ == "__main__":
    unittest.main()
