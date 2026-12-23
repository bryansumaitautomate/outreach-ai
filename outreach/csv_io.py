"""CSV import/export for companies and contacts.

Security notes
--------------
* Export cells are sanitized against spreadsheet formula injection
  (OWASP "CSV Injection"): any cell whose first character is ``=``, ``+``,
  ``-``, ``@``, tab or CR is prefixed with a single quote so Excel/Sheets
  do not evaluate it. Applied to every exported data cell.
* Import enforces row-count and field-length limits and rejects (not
  truncates) offending rows, reporting them in the result.
* Duplicate handling is explicit: importers report created vs updated
  counts (a row matching an existing company name+domain or contact email
  updates that record and is counted as "updated").

All work happens locally; no network access.
"""
from __future__ import annotations

import csv
import io

from . import db as dbmod
from . import models, verify

# ---- input limits -------------------------------------------------------
MAX_CSV_ROWS = 5000        # rows accepted per import call
MAX_FIELD_LEN = 500        # single CSV field
MAX_EMAIL_LEN = 254

# Characters that trigger formula interpretation in spreadsheet apps.
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def sanitize_csv_cell(value) -> str:
    """Neutralize spreadsheet formula injection for one exported cell.

    Prefixes dangerous leading characters with a single quote. Numbers that
    merely look negative ("-" followed by digits) are left untouched to keep
    numeric exports usable; every other dangerous prefix is escaped.
    """
    s = str(value) if value is not None else ""
    if not s:
        return s
    first = s[0]
    if first in _FORMULA_PREFIXES:
        # Allow plain negative numbers like "-42" or "-42.5".
        if first == "-" and s[1:2].isdigit():
            return s
        return "'" + s
    return s


# Accepted header names -> canonical field (matched case/spacing-insensitively).
COMPANY_HEADER_MAP = {
    "name": "name", "company": "name", "company_name": "name",
    "domain": "domain", "website_domain": "domain",
    "industry": "industry", "sector": "industry",
    "size": "size", "employees": "size", "company_size": "size",
    "location": "location", "city": "location",
    "website": "website", "url": "website",
    "signals": "signals", "signal": "signals",
    "notes": "notes",
}

CONTACT_HEADER_MAP = {
    "first_name": "first_name", "firstname": "first_name", "given_name": "first_name",
    "last_name": "last_name", "lastname": "last_name", "surname": "last_name",
    "title": "title", "job_title": "title", "role": "title",
    "email": "email", "email_address": "email", "work_email": "email",
    "phone": "phone", "linkedin": "linkedin",
    "location": "location",
    "company": "company_name", "company_name": "company_name",
    "company_domain": "company_domain", "domain": "company_domain",
    # Round-trip columns from our own export: mapped so re-importing an
    # export is warning-free. Values are IGNORED — email_status is always
    # recomputed from the address; company_industry is not contact data.
    "email_status": "email_status", "company_industry": "company_industry",
}


def _canon_header(header: str, mapping: dict[str, str]) -> str | None:
    key = (header or "").strip().lower().replace(" ", "_").replace("-", "_")
    return mapping.get(key)


def _read_rows(text: str) -> tuple[list[dict], list[str]]:
    """Parse CSV text into (rows of canonical keys, warnings)."""
    reader = csv.reader(io.StringIO(text))
    warnings: list[str] = []
    try:
        header_row = next(reader)
    except StopIteration:
        return [], ["empty file"]
    mapping = {i: _canon_header(h, CONTACT_HEADER_MAP) or
                  _canon_header(h, COMPANY_HEADER_MAP)
               for i, h in enumerate(header_row)}
    unknown = [h for i, h in enumerate(header_row) if mapping.get(i) is None]
    if unknown:
        warnings.append(f"unrecognized columns ignored: {', '.join(unknown)}")
    rows: list[dict] = []
    oversized = 0
    for line_no, raw in enumerate(reader, start=2):
        if len(rows) >= MAX_CSV_ROWS:
            warnings.append(f"row limit {MAX_CSV_ROWS} reached; remaining rows ignored")
            break
        if not any((cell or "").strip() for cell in raw):
            continue
        if any(len(cell) > MAX_FIELD_LEN for cell in raw):
            oversized += 1
            continue
        row: dict[str, str] = {}
        for i, cell in enumerate(raw):
            canon = mapping.get(i)
            if canon and not row.get(canon):
                row[canon] = (cell or "").strip()
        row["_line"] = line_no
        rows.append(row)
    if oversized:
        warnings.append(f"{oversized} row(s) skipped: a field exceeded {MAX_FIELD_LEN} chars")
    return rows, warnings


# Imports read the member's existing rows once, decide everything in memory and
# write in chunks. A few queries per row meant a few hundred rows outlasted the
# request on the hosted database. Lookups are scoped to the acting member: an
# import must never match, link to or overwrite another member's records.

_COMPANY_COLS = ("name", "domain", "industry", "size", "location", "website",
                 "signals", "notes")
_CONTACT_COLS = ("company_id", "first_name", "last_name", "title", "email",
                 "email_status", "phone", "linkedin", "location")


def _existing(conn, table: str, columns: str) -> list:
    s, a = models._scope()
    return conn.execute(f"SELECT {columns} FROM {table} WHERE 1=1{s} ORDER BY id",
                        a).fetchall()


def _write(conn, table: str, columns: tuple, new: list[dict],
           changed: dict[int, dict], only: tuple | None = None) -> None:
    """Insert ``new`` rows, and update ``changed`` rows (keyed by id)."""
    owner = models.current_actor()
    dbmod.insert_many(conn, table, ",".join(columns) + ",owner_email",
                      [tuple(r.get(c) for c in columns) + (owner,) for r in new])
    cols = only or columns
    sets = ", ".join(
        f"{c}=" + (f"CAST(v.column{n} AS BIGINT)" if c == "company_id" else f"v.column{n}")
        for n, c in enumerate(cols, 2))
    dbmod.update_many(
        conn, f"UPDATE {table} SET {sets} FROM {{rows}} AS v "
              f"WHERE {table}.id=CAST(v.column1 AS BIGINT)",
        [(i, *(r.get(c) for c in cols)) for i, r in changed.items()])


def import_companies(conn, text: str) -> dict:
    rows, warnings = _read_rows(text)
    created = updated = 0
    skipped: list[dict] = []
    # One transaction: an unexpected error rolls the whole import back, while
    # expected bad rows are collected in `skipped`.
    with dbmod.atomic(conn):
        known = {(r["name"], r["domain"] or ""): r["id"]
                 for r in _existing(conn, "companies", "id, name, domain")}
        new: dict[tuple, dict] = {}
        changed: dict[int, dict] = {}
        for row in rows:
            line = row.pop("_line")
            if not row.get("name"):
                skipped.append({"line": line, "reason": "missing name"})
                continue
            signals = [x.strip() for x in (row.get("signals") or "").split(",") if x.strip()]
            row = {**row, "signals": dbmod.dump_json(signals)}
            key = (row["name"], row.get("domain") or "")
            if key in known:
                changed[known[key]] = row
                updated += 1
            else:                       # a repeat within the file: last one wins
                updated += key in new
                created += key not in new
                new[key] = row
        _write(conn, "companies", _COMPANY_COLS, list(new.values()), changed)
    return {"created": created, "updated": updated, "skipped": skipped,
            "warnings": warnings}


def import_contacts(conn, text: str) -> dict:
    rows, warnings = _read_rows(text)
    created = updated = 0
    skipped: list[dict] = []
    ready: list[dict] = []
    for row in rows:
        line = row.pop("_line")
        # Round-trip columns our exporter emits: drop before processing.
        row.pop("email_status", None)
        row.pop("company_industry", None)
        if not row.get("first_name") and not row.get("email"):
            skipped.append({"line": line, "reason": "missing first_name and email"})
            continue
        email = verify.normalize(row.get("email"))
        status = "unverified"
        if email:
            if len(email) > MAX_EMAIL_LEN:
                skipped.append({"line": line, "reason": "email too long"})
                continue
            status = verify.classify(email).status
            if status == "invalid":
                skipped.append({"line": line, "reason": f"invalid email '{email}'"})
                continue
        ready.append({**row, "email": email or None, "email_status": status})
    with dbmod.atomic(conn):            # see import_companies
        _attach_companies(conn, ready)
        by_email: dict[str, int] = {}
        by_name: dict[tuple, int] = {}
        for r in _existing(conn, "contacts", "id, email, first_name, last_name, company_id"):
            if r["email"]:
                by_email.setdefault(r["email"], r["id"])
            by_name.setdefault((r["first_name"], r["last_name"] or "", r["company_id"]), r["id"])
        new: dict[tuple, dict] = {}
        changed: dict[int, dict] = {}
        changed_no_email: dict[int, dict] = {}
        for row in ready:
            # Email identifies a person; without one, name plus company does, so
            # re-importing the same row updates it rather than duplicating it.
            name = (row.get("first_name"), row.get("last_name") or "", row["company_id"])
            key = (row["email"],) if row["email"] else name
            match = by_email.get(row["email"]) if row["email"] else by_name.get(name)
            if match is not None:
                (changed if row["email"] else changed_no_email)[match] = row
                updated += 1
            else:
                updated += key in new
                created += key not in new
                new[key] = row
        _write(conn, "contacts", _CONTACT_COLS, list(new.values()), changed)
        # No email in the file: leave the stored email and its status alone.
        _write(conn, "contacts", _CONTACT_COLS, [], changed_no_email,
               only=("title", "phone", "linkedin", "location", "company_id"))
    return {"created": created, "updated": updated, "skipped": skipped,
            "warnings": warnings}


def _attach_companies(conn, rows: list[dict]) -> None:
    """Give each contact row a company_id, creating companies as needed."""
    def lookup() -> tuple[dict, dict]:
        names: dict[str, int] = {}
        domains: dict[str, int] = {}
        for r in _existing(conn, "companies", "id, name, domain"):
            names.setdefault(r["name"], r["id"])
            if r["domain"]:
                domains.setdefault(r["domain"], r["id"])
        return names, domains

    names, domains = lookup()
    missing: dict[str, dict] = {}
    seen_domains: set[str] = set()
    for row in rows:
        name = row["_co"] = (row.pop("company_name", None) or "").strip()
        domain = row["_dom"] = (row.pop("company_domain", None) or "").strip().lower()
        if not (name or domain) or name in names or domain in domains \
                or name in missing or domain in seen_domains:
            continue
        missing[name or domain] = {"name": name or domain, "domain": domain or None,
                                   "signals": dbmod.dump_json([])}
        if domain:
            seen_domains.add(domain)
    if missing:
        _write(conn, "companies", _COMPANY_COLS, list(missing.values()), {})
        names, domains = lookup()
    for row in rows:
        name, domain = row.pop("_co"), row.pop("_dom")
        row["company_id"] = (names.get(name) if name else None) or \
            (domains.get(domain) if domain else None)


def export_contacts(conn) -> str:
    contacts = models.list_contacts(conn, limit=100000)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["first_name", "last_name", "title", "email", "email_status",
                     "phone", "linkedin", "location", "company_name",
                     "company_domain", "company_industry"])
    for c in contacts:
        writer.writerow([
            sanitize_csv_cell(c.get("first_name", "")),
            sanitize_csv_cell(c.get("last_name", "")),
            sanitize_csv_cell(c.get("title", "")),
            sanitize_csv_cell(c.get("email", "")),
            sanitize_csv_cell(c.get("email_status", "")),
            sanitize_csv_cell(c.get("phone", "")),
            sanitize_csv_cell(c.get("linkedin", "")),
            sanitize_csv_cell(c.get("location", "")),
            sanitize_csv_cell(c.get("company_name", "")),
            sanitize_csv_cell(c.get("company_domain", "")),
            sanitize_csv_cell(c.get("company_industry", "")),
        ])
    return buf.getvalue()


def export_companies(conn) -> str:
    companies = models.list_companies(conn, limit=100000)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["name", "domain", "industry", "size", "location",
                     "website", "signals", "contact_count"])
    for c in companies:
        writer.writerow([
            sanitize_csv_cell(c.get("name", "")),
            sanitize_csv_cell(c.get("domain", "")),
            sanitize_csv_cell(c.get("industry", "")),
            sanitize_csv_cell(c.get("size", "")),
            sanitize_csv_cell(c.get("location", "")),
            sanitize_csv_cell(c.get("website", "")),
            sanitize_csv_cell("; ".join(c.get("signals", []))),
            sanitize_csv_cell(c.get("contact_count", 0)),
        ])
    return buf.getvalue()


def sample_contacts_csv() -> str:
    """A small template users can copy for their first import."""
    return (
        "first_name,last_name,title,email,company_name,company_domain\n"
        "Example,Person,Head of Ops,example.person@example.com,Example Co,example.com\n"
    )
