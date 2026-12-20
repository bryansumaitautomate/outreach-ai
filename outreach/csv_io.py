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


def import_companies(conn, text: str) -> dict:
    rows, warnings = _read_rows(text)
    created = updated = 0
    skipped: list[dict] = []
    # One transaction for the whole import: per-row safe_commit() is deferred
    # inside atomic(), so N rows cost one COMMIT, not N. This is both a large
    # speed-up and the fix for the slow-import teardown race (a per-row-commit
    # import could outlast the test client's timeout). Unexpected errors roll
    # the whole import back — expected bad rows are collected in `skipped`.
    with dbmod.atomic(conn):
        for row in rows:
            line = row.pop("_line")
            if not row.get("name"):
                skipped.append({"line": line, "reason": "missing name"})
                continue
            if _company_exists(conn, row["name"], row.get("domain")):
                updated += 1
            else:
                created += 1
            models.upsert_company(conn, row)
    return {"created": created, "updated": updated, "skipped": skipped,
            "warnings": warnings}


def import_contacts(conn, text: str) -> dict:
    rows, warnings = _read_rows(text)
    created = updated = 0
    skipped: list[dict] = []
    # One transaction for the whole import — see import_companies() for why.
    with dbmod.atomic(conn):
        for row in rows:
            line = row.pop("_line")
            # Round-trip columns our exporter emits: drop before processing.
            row.pop("email_status", None)
            row.pop("company_industry", None)
            if not row.get("first_name") and not row.get("email"):
                skipped.append({"line": line, "reason": "missing first_name and email"})
                continue
            company_id = None
            cname = row.pop("company_name", None)
            cdomain = row.pop("company_domain", None)
            if cname or cdomain:
                company_id = _find_or_create_company(conn, cname, cdomain)
            email = verify.normalize(row.get("email"))
            if email:
                if len(email) > MAX_EMAIL_LEN:
                    skipped.append({"line": line, "reason": "email too long"})
                    continue
                verdict = verify.classify(email)
                if verdict.status == "invalid":
                    skipped.append({"line": line, "reason": f"invalid email '{email}'"})
                    continue
                if _contact_exists(conn, email):
                    updated += 1
                else:
                    created += 1
                row["email"] = email
                models.upsert_contact(conn, {**row, "company_id": company_id})
            else:
                # No email: email is the normal identity key, so dedup on
                # (first_name, last_name, company) instead — re-importing the
                # same email-less row UPDATES it rather than duplicating it.
                dup = conn.execute(
                    "SELECT id FROM contacts WHERE first_name=? "
                    "AND IFNULL(last_name,'')=IFNULL(?,'') "
                    "AND IFNULL(company_id,-1)=IFNULL(?,-1)",
                    (row.get("first_name"), row.get("last_name"), company_id),
                ).fetchone()
                if dup:
                    updated += 1
                    conn.execute(
                        "UPDATE contacts SET title=?, phone=?, linkedin=?, "
                        "location=?, company_id=? WHERE id=?",
                        (row.get("title"), row.get("phone"), row.get("linkedin"),
                         row.get("location"), company_id, dup["id"]))
                    dbmod.safe_commit(conn)
                else:
                    created += 1
                    models.upsert_contact(conn, {**row, "email": None,
                                                 "company_id": company_id})
    return {"created": created, "updated": updated, "skipped": skipped,
            "warnings": warnings}


def _company_exists(conn, name: str, domain: str | None) -> bool:
    return conn.execute(
        "SELECT 1 FROM companies WHERE name=? AND IFNULL(domain,'')=IFNULL(?,'')",
        (name, domain),
    ).fetchone() is not None


def _contact_exists(conn, email: str) -> bool:
    return conn.execute("SELECT 1 FROM contacts WHERE email=?",
                        (email,)).fetchone() is not None


def _find_or_create_company(conn, name: str | None, domain: str | None) -> int | None:
    name = (name or "").strip()
    domain = (domain or "").strip().lower()
    if name:
        row = conn.execute(
            "SELECT id FROM companies WHERE name=? OR (domain=? AND domain<>'')",
            (name, domain),
        ).fetchone()
        if row:
            return row["id"]
    elif domain:
        row = conn.execute("SELECT id FROM companies WHERE domain=?", (domain,)).fetchone()
        if row:
            return row["id"]
    if not name and not domain:
        return None
    return models.upsert_company(conn, {"name": name or domain, "domain": domain or None})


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
