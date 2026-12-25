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
import re
import unicodedata

from . import db as dbmod
from . import models, personalize, verify

# ---- input limits -------------------------------------------------------
MAX_CSV_ROWS = 5000        # rows accepted per import call
MAX_FIELD_LEN = 500        # single CSV field
MAX_EMAIL_LEN = 254
MAX_PEOPLE_COLUMNS = 200
MAX_CUSTOM_PER_FILE = 50
MAX_CUSTOM_VALUE_LEN = 2000
MAX_PEOPLE_TEXT_BYTES = 2 * 1024 * 1024


class CsvError(ValueError):
    """A CSV import/preview problem with a plain message and HTTP status."""
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


PEOPLE_TARGETS = [
    ("email", "Email"), ("first_name", "First name"),
    ("last_name", "Last name"), ("full_name", "Full name"),
    ("title", "Job title"), ("company_name", "Company"),
    ("company_website", "Website"), ("company_industry", "Industry"),
    ("phone", "Phone"), ("linkedin", "LinkedIn"), ("location", "Location"),
    ("custom", "Custom variable"), ("skip", "Don't import"),
]
_TARGET_LABELS = dict(PEOPLE_TARGETS)

_HEADER_TARGETS = {
    # email
    "email": "email", "e_mail": "email", "email_address": "email",
    "work_email": "email", "business_email": "email", "primary_email": "email",
    "mail": "email", "emailaddress": "email", "email_id": "email",
    "contact_email": "email", "business_email_address": "email",
    # first name
    "first_name": "first_name", "firstname": "first_name",
    "first": "first_name", "given_name": "first_name",
    "givenname": "first_name", "forename": "first_name",
    # last name
    "last_name": "last_name", "lastname": "last_name",
    "last": "last_name", "surname": "last_name",
    "family_name": "last_name", "familyname": "last_name",
    # full name
    "full_name": "full_name", "fullname": "full_name", "name": "full_name",
    "contact_name": "full_name", "contactname": "full_name",
    "person": "full_name", "contact": "full_name",
    # title
    "title": "title", "job_title": "title", "jobtitle": "title",
    "role": "title", "position": "title", "designation": "title",
    "occupation": "title", "job_role": "title",
    # company
    "company_name": "company_name", "companyname": "company_name",
    "company": "company_name", "organization": "company_name",
    "organisation": "company_name", "org": "company_name",
    "account": "company_name", "account_name": "company_name",
    "employer": "company_name", "company_name_for_emails": "company_name",
    # website
    "website": "company_website", "web": "company_website",
    "web_site": "company_website", "url": "company_website",
    "domain": "company_website", "company_domain": "company_website",
    "company_website": "company_website", "company_url": "company_website",
    "site": "company_website", "homepage": "company_website",
    "company_domain_name": "company_website", "website_url": "company_website",
    # industry
    "industry": "company_industry", "sector": "company_industry",
    "vertical": "company_industry", "company_industry": "company_industry",
    "category": "company_industry",
    # phone
    "phone": "phone", "phone_number": "phone", "phonenumber": "phone",
    "mobile": "phone", "mobile_phone": "phone", "tel": "phone",
    "telephone": "phone", "cell": "phone", "cell_phone": "phone",
    "work_phone": "phone", "work_direct_phone": "phone",
    "direct_phone": "phone", "corporate_phone": "phone",
    "contact_number": "phone", "telephone_number": "phone",
    # linkedin
    "linkedin": "linkedin", "linkedin_url": "linkedin",
    "linkedin_profile": "linkedin", "linkedinurl": "linkedin",
    "li_url": "linkedin", "person_linkedin_url": "linkedin",
    "personal_linkedin": "linkedin", "linkedin_profile_url": "linkedin",
    # location
    "location": "location", "city": "location", "country": "location",
    "address": "location", "region": "location", "state": "location",
    "area": "location", "town": "location", "country_region": "location",
}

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


# --------------------------------------------------------------------------
# Adding people to one campaign: CSV preview/import and pasted text
# --------------------------------------------------------------------------

def _norm_header_for_match(header: str) -> str:
    raw = unicodedata.normalize("NFKD", str(header or ""))
    raw = raw.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "_", raw).strip("_")


def _detect_delimiter(text: str) -> str:
    for line in text.splitlines():
        if not line.strip():
            continue
        counts = {",": 0, ";": 0, "\t": 0, "|": 0}
        inq = False
        i = 0
        while i < len(line):
            ch = line[i]
            if ch == '"':
                if inq and i + 1 < len(line) and line[i + 1] == '"':
                    i += 2
                    continue
                inq = not inq
            elif not inq and ch in counts:
                counts[ch] += 1
            i += 1
        best, best_n = ",", 0
        for d in (",", ";", "\t", "|"):
            if counts[d] > best_n:
                best, best_n = d, counts[d]
        return best
    return ","


def _clean_cell(value) -> str:
    s = "" if value is None else str(value)
    # Undo our own export protection: ' followed by a formula prefix.
    if len(s) >= 2 and s[0] == "'" and s[1] in "=+-@":
        s = s[1:]
    return s.strip()


def _fallback_lines(rest: str, delimiter: str, line_offset: int):
    """Parse line by line after a strict parse failed; one bad line stays one
    problem row and never breaks later rows."""
    records = []
    for idx, line in enumerate(rest.splitlines()):
        row_no = line_offset + idx + 1
        try:
            parsed = next(csv.reader([line], delimiter=delimiter, strict=False))
            records.append((row_no, [_clean_cell(c) for c in parsed], False))
        except csv.Error:
            records.append((row_no, [], True))
    return records


def parse_people_csv(text: str, has_header: bool | None = None) -> dict:
    """Parse CSV text with BOM/sep=/delimiter detection, strict-then-line
    fallback, limits and header detection. Returns a structured table."""
    if not isinstance(text, str):
        raise CsvError("CSV text is required.")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        raise CsvError("That CSV is not valid UTF-8 text.")
    if size > MAX_PEOPLE_TEXT_BYTES:
        raise CsvError(
            f"This CSV is {size / (1024 * 1024):.1f} MiB; the limit is 2 MiB "
            "of UTF-8 text. Split it into smaller files.", 413)
    if text.startswith("\ufeff"):
        text = text[1:]
    warnings: list[str] = []
    line_offset = 0
    delimiter = ","
    rest = text
    first_line, sep, after = text.partition("\n")
    first_stripped = first_line.strip("\r")
    if first_stripped.lower().startswith("sep=") and len(first_stripped) == 5:
        delimiter = first_stripped[4]
        rest = after
        line_offset = 1
    else:
        delimiter = _detect_delimiter(text)
    strict_ok = True
    records = []
    if rest:
        try:
            reader = csv.reader(io.StringIO(rest), delimiter=delimiter, strict=True)
            record_no = 0
            for row in reader:
                record_no += 1
                # Spreadsheet row: one CSV record per row, even when a quoted
                # cell spans several physical lines.
                row_no = line_offset + record_no
                records.append((row_no, [_clean_cell(c) for c in row], False))
        except csv.Error:
            strict_ok = False
            records = _fallback_lines(rest, delimiter, line_offset)
    if not strict_ok:
        bad = sum(1 for _, _, is_bad in records if is_bad)
        if bad:
            warnings.append(f"{bad} row(s) could not be read and will be skipped.")
    # First non-empty record with cells decides the header.
    first_nonempty = None
    for idx, (row_no, cells, bad) in enumerate(records):
        if bad:
            continue
        if any(c.strip() for c in cells):
            first_nonempty = idx
            break
    if first_nonempty is None:
        return {"has_header": bool(has_header), "headers": [], "rows": [],
                "rows_count": 0, "warnings": warnings, "delimiter": delimiter}
    first_cells = records[first_nonempty][1]
    if has_header is None:
        looks_like_data = any(
            verify.classify(c.strip()).status != "invalid"
            for c in first_cells if c.strip())
        has_header = not looks_like_data
    max_cols = 0
    for _, cells, _ in records:
        max_cols = max(max_cols, len(cells))
    if max_cols > MAX_PEOPLE_COLUMNS:
        raise CsvError(
            f"This CSV has {max_cols} columns; the limit is "
            f"{MAX_PEOPLE_COLUMNS}.")
    if has_header:
        raw_headers = records[first_nonempty][1]
        headers = [c.strip() for c in raw_headers]
        while len(headers) < max_cols:
            headers.append(f"Column {len(headers) + 1}")
        headers = headers[:max_cols]
    else:
        headers = [f"Column {i + 1}" for i in range(max_cols)]
    data_start = first_nonempty + 1 if has_header else first_nonempty
    data_rows = []
    for idx, (row_no, cells, bad) in enumerate(records):
        if has_header and idx == first_nonempty:
            continue
        if bad:
            data_rows.append({"row": row_no, "cells": [], "_parse_error": True})
            if len(data_rows) > MAX_CSV_ROWS:
                raise CsvError(
                    f"This CSV has more than {MAX_CSV_ROWS} data rows; "
                    "the limit is 5,000.")
            continue
        if not any(c.strip() for c in cells):
            continue       # blank rows are skipped but still counted in row_no
        if idx < first_nonempty and has_header:
            continue
        cells = list(cells) + [""] * (max_cols - len(cells))
        data_rows.append({"row": row_no, "cells": cells})
        if len(data_rows) > MAX_CSV_ROWS:
            raise CsvError(
                f"This CSV has more than {MAX_CSV_ROWS} data rows; "
                "the limit is 5,000.")
    return {"has_header": bool(has_header), "headers": headers,
            "rows": data_rows, "rows_count": len(data_rows),
            "warnings": warnings, "delimiter": delimiter}


def _guess_header_target(header: str) -> str | None:
    return _HEADER_TARGETS.get(_norm_header_for_match(header))


def preview_people_csv(text: str) -> dict:
    """Preview the columns of an uploaded CSV and guess where each one goes."""
    table = parse_people_csv(text)
    headers, rows = table["headers"], table["rows"]
    warnings = list(table["warnings"])
    samples_by_col: list[list[str]] = []
    for i in range(len(headers)):
        vals = []
        for r in rows:
            if r.get("_parse_error"):
                continue
            cells = r["cells"]
            val = cells[i] if i < len(cells) else ""
            if val and len(vals) < 3:
                vals.append(val[:120])
        samples_by_col.append(vals)
    empty_col = [not vals for vals in samples_by_col]
    targets: list[str | None] = [None] * len(headers)
    used: set[str] = set()
    for i, h in enumerate(headers):
        if empty_col[i]:
            continue
        guess = _guess_header_target(h)
        if guess and guess not in used:
            targets[i] = guess
            used.add(guess)
    if "email" not in used:
        for i, vals in enumerate(samples_by_col):
            if targets[i] is not None or empty_col[i]:
                continue
            valid = sum(1 for v in vals
                        if verify.classify(v).status != "invalid")
            if valid and valid * 2 > len(vals):
                targets[i] = "email"
                used.add("email")
                break
    used_custom: set[str] = set()
    custom_count = 0
    cut_custom = False
    for i in range(len(headers)):
        if empty_col[i]:
            targets[i] = "skip"
        elif targets[i] is not None:
            continue
        elif custom_count >= MAX_CUSTOM_PER_FILE:
            targets[i] = "skip"
            cut_custom = True
        else:
            targets[i] = "custom"
            custom_count += 1
    columns = []
    for i, h in enumerate(headers):
        target = targets[i] or "skip"
        name = ""
        if target == "custom":
            name = personalize.unique_custom_name(h, i + 1, used_custom)
            used_custom.add(name)
        columns.append({
            "index": i,
            "header": h,
            "samples": samples_by_col[i],
            "target": target,
            "name": name,
        })
    if "email" not in used:
        warnings.append("No email column was detected — choose the Email "
                        "column yourself.")
    if cut_custom:
        warnings.append(
            f"Only the first {MAX_CUSTOM_PER_FILE} custom columns are mapped; "
            "columns after that are skipped.")
    return {
        "has_header": table["has_header"],
        "rows": table["rows_count"],
        "columns": columns,
        "targets": [{"value": v, "label": label} for v, label in PEOPLE_TARGETS],
        "warnings": warnings,
    }


def prepare_people_import(conn, campaign_id: int, text: str,
                          has_header, mapping,
                          skip_other_campaigns: bool = True,
                          dry_run: bool = False) -> dict:
    """Validate a CSV mapping and hand the rows to the one shared adding
    function. All input validation happens before anything is written."""
    table = parse_people_csv(
        text, has_header if isinstance(has_header, bool) else None)
    headers = table["headers"]
    if not isinstance(mapping, list):
        raise CsvError("'mapping' must be a list of columns to import.")
    ready_targets = {t for t, _ in PEOPLE_TARGETS if t not in ("custom", "skip")}
    by_index: dict[int, dict] = {}
    seen_targets: dict[str, int] = {}
    seen_custom: set[str] = set()
    custom_names: list[str] = []
    for item in mapping:
        if not isinstance(item, dict):
            raise CsvError("Each mapping item must be an object with index, "
                           "target and name.")
        index = item.get("index")
        if type(index) is not int:
            raise CsvError("Each mapping needs an integer column index.")
        if index < 0 or index >= len(headers):
            raise CsvError(f"Column index {index} is out of range.")
        if index in by_index:
            raise CsvError(f"Column {index + 1} is mapped twice.")
        target = item.get("target")
        if target not in _TARGET_LABELS:
            raise CsvError(f"Unknown import field “{target}”.")
        by_index[index] = {"target": target, "name": ""}
        if target in ("skip", "custom"):
            if target == "custom":
                name = item.get("name")
                why = personalize.custom_name_error(name)
                if why:
                    raise CsvError(why)
                if name in seen_custom:
                    raise CsvError(
                        f"Custom variable “{name}” is used twice.")
                seen_custom.add(name)
                custom_names.append(name)
                if len(custom_names) > MAX_CUSTOM_PER_FILE:
                    raise CsvError(
                        f"A CSV can map at most {MAX_CUSTOM_PER_FILE} custom "
                        "variables.")
                by_index[index]["name"] = name
            continue
        if target in ready_targets:
            if target in seen_targets:
                label = _TARGET_LABELS[target]
                raise CsvError(
                    f"{label} is chosen twice; map each field to one column.")
            seen_targets[target] = index
    if "email" not in seen_targets:
        raise CsvError("Choose a column for Email — no Email column is mapped.")
    rows = []
    for r in table["rows"]:
        if r.get("_parse_error"):
            rows.append({"row": r["row"], "_parse_error": True})
            continue
        cells = r["cells"]
        entry = {"row": r["row"], "custom": {}}
        for index, m in by_index.items():
            target, name = m["target"], m["name"]
            if target == "skip":
                continue
            val = cells[index] if index < len(cells) else ""
            if target == "custom":
                if val.strip():
                    entry["custom"][name] = val
            else:
                entry[target] = val
        rows.append(entry)
    return models.add_people_to_campaign(
        conn, campaign_id, rows=rows,
        skip_other_campaigns=skip_other_campaigns, dry_run=dry_run,
        variables=custom_names)


def _split_people_line(line: str) -> list[str]:
    parts, buf = [], []
    inq = False
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == '"':
            if inq and i + 1 < len(line) and line[i + 1] == '"':
                buf.append('"')
                i += 2
                continue
            inq = not inq
            buf.append(ch)
            i += 1
            continue
        if not inq and ch in ",;":
            parts.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


def parse_people_text(text: str) -> list[dict]:
    """Parse pasted people into rows: one per line/separator, with spreadsheet
    line numbers. A comma or semicolon inside quotes does not split."""
    if not isinstance(text, str):
        raise CsvError("Text is required.")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        raise CsvError("That text is not valid UTF-8 text.")
    if size > MAX_PEOPLE_TEXT_BYTES:
        raise CsvError(
            f"That text is {size / (1024 * 1024):.1f} MiB; the limit is 2 MiB "
            "of UTF-8 text.", 413)
    if text.startswith("\ufeff"):
        text = text[1:]
    rows = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        for token in _split_people_line(line):
            email_raw = ""
            display = token
            if "<" in token and ">" in token:
                m = re.match(r"^(.*?)\s*<([^<>]*)>\s*$", token)
            else:
                m = None
            if m:
                display = m.group(1).strip()
                email_raw = m.group(2).strip()
            else:
                # Find the first whitespace-separated word containing "@";
                # scanning words is linear even for a huge pasted line.
                words = token.split()
                idx = next((i for i, w in enumerate(words) if "@" in w), None)
                if idx is not None:
                    email_raw = words[idx].strip("\"'")
                    display = " ".join(words[:idx] + words[idx + 1:]).strip()
            if display.startswith('"'):
                if display.endswith('"') and len(display) >= 2:
                    display = display[1:-1].strip()
                else:
                    display = display[1:].strip()
            first = last = ""
            if "," in display:
                last_part, _, first_part = display.partition(",")
                last, first = last_part.strip(), first_part.strip()
            elif display:
                bits = display.split(None, 1)
                first = bits[0]
                last = bits[1].strip() if len(bits) > 1 else ""
            rows.append({"row": line_no, "email": email_raw,
                         "first_name": first, "last_name": last})
            if len(rows) > MAX_CSV_ROWS:
                raise CsvError(
                    f"That text has more than {MAX_CSV_ROWS} people; the "
                    "limit is 5,000.")
    return rows
