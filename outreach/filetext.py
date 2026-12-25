"""Read attached files for Nova, in memory only. Nothing here is stored or logged.

Text files, CSV, DOCX, XLSX and PDF are turned into plain text (bounded in size)
and real images are passed through to a vision-capable model. ZIP-based formats
are never trusted: bytes are counted as they are actually decompressed, and
markup carrying DOCTYPE/ENTITY declarations (or UTF-16 encoded XML) is refused.
"""
from __future__ import annotations

import base64
import binascii
import csv
import io
import re
import zipfile
import xml.etree.ElementTree as ET

MAX_FILES = 5
MAX_IMAGES = 3
MAX_TOTAL = 3_000_000
MAX_CHARS = 24_000
MAX_UNZIPPED = 20 * 1024 * 1024
MAX_PAGES = 30
MAX_ROWS = 150

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
_TEXT_EXTS = {".txt", ".md", ".csv"}
_ZIP_EXTS = {".docx", ".xlsx"}
_ALLOWED = _IMAGE_EXTS | _TEXT_EXTS | _ZIP_EXTS | {".pdf"}

_EMAIL_LOCAL = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._%+-")
_PHONE = re.compile(
    r"(?<![\w])\+?(?:\(\d+\)|\d+)(?:[ .\-](?:\(\d+\)|\d+))*(?![\w%])"
)


class FileTextError(ValueError):
    """A plain, member-facing explanation of why a file could not be used."""


def _damaged(ext: str) -> FileTextError:
    return FileTextError(f"This file looks damaged or isn't really a {ext} file.")


def image_type(data: bytes) -> str | None:
    """The real image type from the bytes alone (never from the file name)."""
    if not isinstance(data, (bytes, bytearray)):
        return None
    data = bytes(data)
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


# ---- text / csv -------------------------------------------------------------

def _decode_text(data: bytes, name: str) -> str:
    if b"\x00" in data:
        raise FileTextError(f"{name} looks like binary data, not a text file.")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _cell(value) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _table_text(rows: list[list]) -> str:
    """Header plus at most MAX_ROWS evenly spaced data rows."""
    if not rows:
        return ""
    header = rows[0]
    body = rows[1:]
    lines = [" | ".join(_cell(c) for c in header)]
    shown = body
    if len(body) > MAX_ROWS:
        if MAX_ROWS == 1:
            idx = [0]
        else:
            idx = [round(i * (len(body) - 1) / (MAX_ROWS - 1)) for i in range(MAX_ROWS)]
        shown = [body[i] for i in sorted(set(idx))]
    for row in shown:
        lines.append(" | ".join(_cell(c) for c in row))
    text = "\n".join(lines)
    if len(shown) < len(body):
        text += f"\n({len(shown)} of {len(body):,} rows shown)"
    return text


def _extract_csv(name: str, data: bytes) -> str:
    text = _decode_text(data, name)
    try:
        rows = [r for r in csv.reader(io.StringIO(text)) if any((c or "").strip() for c in r)]
    except csv.Error as e:
        raise _damaged(".csv") from e
    return _table_text(rows)


# ---- zip-based office documents --------------------------------------------

def _read_member(z: zipfile.ZipFile, part: str, used: list[int]) -> bytes:
    chunks = []
    with z.open(part) as f:
        while True:
            chunk = f.read(64 * 1024)
            if not chunk:
                break
            used[0] += len(chunk)
            if used[0] > MAX_UNZIPPED:
                raise FileTextError("This file is too large once opened, so it can't be read.")
            chunks.append(chunk)
    return b"".join(chunks)


def _check_xml(raw: bytes, ext: str) -> None:
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff") or b"\x00" in raw:
        raise FileTextError("This file contains XML markup that can't be read safely.")
    low = raw.lower()
    if b"<!doctype" in low or b"<!entity" in low:
        raise FileTextError("This file contains XML markup that can't be read safely.")


def _parse_xml(raw: bytes, ext: str):
    _check_xml(raw, ext)
    try:
        return ET.fromstring(raw)
    except ET.ParseError as e:
        raise _damaged(ext) from e


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _extract_docx(name: str, data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            used = [0]
            try:
                raw = _read_member(z, "word/document.xml", used)
            except KeyError as e:
                raise _damaged(".docx") from e
            root = _parse_xml(raw, ".docx")
    except FileTextError:
        raise
    except Exception as e:
        raise _damaged(".docx") from e
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    paras = []
    for p in root.iter(ns + "p"):
        parts = []
        for el in p.iter():
            if el.tag == ns + "t":
                parts.append(el.text or "")
            elif el.tag == ns + "tab":
                parts.append("\t")
            elif el.tag == ns + "br":
                parts.append("\n")
        paras.append("".join(parts))
    text = "\n".join(paras).strip()
    if not text:
        raise FileTextError(f"{name} is empty.")
    return text


def _xlsx_shared(z: zipfile.ZipFile, used: list[int]) -> list[str]:
    names = z.namelist()
    if "xl/sharedStrings.xml" not in names:
        return []
    root = _parse_xml(_read_member(z, "xl/sharedStrings.xml", used), ".xlsx")
    shared = []
    for si in root:
        if _local(si.tag) != "si":
            continue
        shared.append("".join((t.text or "") for t in si.iter() if _local(t.tag) == "t"))
    return shared


_XLSX_MAX_COL = 200


def _xlsx_col(ref):
    """0-based column for a cell ref, -1 to ignore it, None for "next column"."""
    if not isinstance(ref, str):
        return None
    m = re.fullmatch(r"([A-Za-z]{1,3})([1-9][0-9]*)", ref.strip())
    if not m:
        return None
    n = 0
    for ch in m.group(1).upper():
        n = n * 26 + (ord(ch) - 64)
    return -1 if n > _XLSX_MAX_COL else n - 1


def _xlsx_cell(c, shared: list[str]) -> str:
    typ = c.get("t") or ""
    if typ == "inlineStr":
        texts = [t.text or "" for t in c.iter() if _local(t.tag) == "t"]
        return "".join(texts)
    value = ""
    for el in c.iter():
        if _local(el.tag) == "v":
            value = el.text or ""
            break
    if typ == "s":
        try:
            idx = int(value)
        except (TypeError, ValueError):
            return ""
        if 0 <= idx < len(shared):
            return shared[idx]
        return ""
    return value


def _extract_xlsx(name: str, data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            used = [0]
            shared = _xlsx_shared(z, used)
            names = z.namelist()
            sheets = []
            for nm in names:
                m = re.fullmatch(r"xl/worksheets/sheet(\d+)\.xml", nm)
                if m:
                    sheets.append((int(m.group(1)), nm))
            if not sheets:
                sheets = [(0, nm) for nm in names
                          if nm.startswith("xl/worksheets/") and nm.endswith(".xml")]
            sheets.sort(key=lambda it: (it[0], it[1]))
            if not sheets:
                raise _damaged(".xlsx")
            tables = []
            for _, part in sheets[:3]:
                raw = _read_member(z, part, used)
                root = _parse_xml(raw, ".xlsx")
                rows = []
                for row in root.iter():
                    if _local(row.tag) != "row":
                        continue
                    cells, next_col = [], 0
                    for c in row:
                        if _local(c.tag) != "c":
                            continue
                        col = _xlsx_col(c.get("r"))
                        if col == -1:
                            continue
                        if col is None:
                            col = next_col
                        if col >= _XLSX_MAX_COL:
                            continue
                        value = _xlsx_cell(c, shared)
                        if col >= len(cells):
                            cells.extend([""] * (col + 1 - len(cells)))
                        cells[col] = value
                        if col >= next_col:
                            next_col = col + 1
                    if any(c.strip() for c in cells):
                        rows.append(cells)
                if rows:
                    tables.append(_table_text(rows))
    except FileTextError:
        raise
    except Exception as e:
        raise _damaged(".xlsx") from e
    text = "\n\n".join(t for t in tables if t).strip()
    if not text:
        raise FileTextError(f"{name} is empty.")
    return text


# ---- pdf --------------------------------------------------------------------

def _extract_pdf(name: str, data: bytes) -> str:
    try:
        import pypdf
    except ImportError as e:
        raise FileTextError("PDF files can't be read on this server. "
                            "Try a Word, text or image file.") from e
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        if getattr(reader, "is_encrypted", False):
            try:
                ok = reader.decrypt("")
            except Exception:
                ok = 0
            if not ok:
                raise FileTextError("This PDF is password protected, so it can't be read.")
        pages = list(reader.pages)[:MAX_PAGES]
        parts = []
        for page in pages:
            text = page.extract_text() or ""
            if text.strip():
                parts.append(text.strip())
    except FileTextError:
        raise
    except Exception as e:
        raise FileTextError("This PDF looks damaged, so it can't be read.") from e
    text = "\n".join(parts).strip()
    if not text:
        raise FileTextError("This PDF looks like a scan with no readable text. "
                            "Upload a screenshot of the page instead.")
    return text


def extract(name: str, data: bytes) -> str:
    """Plain text of one file, or FileTextError with a member-facing reason."""
    ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext in (".txt", ".md"):
        text = _decode_text(data, name).strip()
        if not text:
            raise FileTextError(f"{name} is empty.")
        return text
    if ext == ".csv":
        text = _extract_csv(name, data).strip()
        if not text:
            raise FileTextError(f"{name} is empty.")
        return text
    if ext == ".docx":
        return _extract_docx(name, data)
    if ext == ".xlsx":
        return _extract_xlsx(name, data)
    if ext == ".pdf":
        return _extract_pdf(name, data)
    raise FileTextError(
        "That file type isn't supported. Attach one of these: .pdf, .docx, "
        ".xlsx, .csv, .txt, .md, .jpg, .jpeg, .png, .webp.")


# ---- personal data ----------------------------------------------------------

def _valid_domain(dom: str) -> bool:
    if not dom or len(dom) > 253 or ".." in dom:
        return False
    labels = dom.split(".")
    if len(labels) < 2:
        return False
    for label in labels:
        if not label or len(label) > 63 or label[0] == "-" or label[-1] == "-":
            return False
        if any(not (c.isalnum() or c == "-") for c in label):
            return False
    last = labels[-1]
    return len(last) >= 2 and all(c.isalpha() for c in last)


def _hide_emails(text: str) -> str:
    if "@" not in text:
        return text
    # Linear range scan: remove only local parts of plausible email addresses.
    ranges = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "@":
            j = i
            while j > 0 and text[j - 1] in _EMAIL_LOCAL:
                j -= 1
            k = i + 1
            while k < n and (text[k].isalnum() or text[k] in "-._"):
                k += 1
            end = k
            while end > i + 1 and text[end - 1] in ".-_":
                end -= 1
            if j < i and _valid_domain(text[i + 1:end]):
                ranges.append((j, i))
                i = end
                continue
        i += 1
    if not ranges:
        return text
    pieces = []
    pos = 0
    for a, b in ranges:
        pieces.append(text[pos:a])
        pos = b
    pieces.append(text[pos:])
    return "".join(pieces)


def _hide_phones(text: str) -> str:
    def repl(m):
        s = m.group(0)
        digits = sum(1 for c in s if c.isdigit())
        plus = s.startswith("+")
        if plus:
            if not 7 <= digits <= 15:
                return s
        elif not 9 <= digits <= 15:
            return s
        if not plus:
            groups = re.findall(r"\d+", s)
            if groups and all(len(g) == 4 and 1900 <= int(g) <= 2099 for g in groups):
                return s      # a run of years, e.g. "2021 2022 2023"
            if s.isdigit() and s.endswith("000"):
                return s      # a round business figure, e.g. "1200000000"
        if m.start() > 0 and text[m.start() - 1] == "$":
            return s
        return "[phone]"
    return _PHONE.sub(repl, text)


def hide_personal(text: str) -> str:
    """Remove email local parts and phone numbers from text meant for a model."""
    if not text:
        return text
    return _hide_phones(_hide_emails(text))


# ---- validation and preparation --------------------------------------------

def _clean_name(name) -> str:
    if not isinstance(name, str) or not name.strip():
        raise FileTextError("Every attachment needs a file name.")
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    base = re.sub(r"[\x00-\x1f\x7f]", "", base).strip()
    base = base[:120].strip()
    if not base:
        raise FileTextError("Every attachment needs a file name.")
    return base


def _share_text(docs: list[tuple[str, str]]) -> str:
    """Join documents under MAX_CHARS, sharing the budget fairly."""
    if not docs:
        return ""
    prefixes = [f"--- File: {name} ---\n" for name, _ in docs]
    budget = max(0, MAX_CHARS - sum(len(p) for p in prefixes))
    bodies = [text for _, text in docs]
    alloc = [0] * len(bodies)
    remaining = budget
    active = list(range(len(bodies)))
    while active:
        share = remaining // len(active)
        small = [i for i in active if len(bodies[i]) <= share]
        if not small:
            q, r = divmod(remaining, len(active))
            for k, i in enumerate(active):
                alloc[i] = q + (1 if k < r else 0)
            break
        for i in small:
            alloc[i] = len(bodies[i])
            remaining -= alloc[i]
            active.remove(i)
    cut_mark = "(shortened)"
    parts = []
    for i, (name, body) in enumerate(docs):
        allowed = alloc[i]
        if allowed < len(body):
            keep = max(0, allowed - len(cut_mark))
            body = body[:keep] + cut_mark
        parts.append(prefixes[i] + body)
    return "".join(parts)


def prepare(files) -> dict:
    """Validate and read uploaded files into model-ready pieces.

    Returns {"text", "images", "names", "skipped"}. Raises FileTextError when
    the request itself is invalid (too many/large files or bad shapes). One
    unreadable document is skipped and reported instead.
    """
    if not isinstance(files, list):
        raise FileTextError("Attachments must be a list of files.")
    if not files:
        raise FileTextError("No files were attached.")
    if len(files) > MAX_FILES:
        raise FileTextError(f"You can attach at most {MAX_FILES} files.")

    max_encoded = 4 * ((MAX_TOTAL + 2) // 3)
    encoded_total = 0
    decoded_total = 0
    items = []
    for raw in files:
        if not isinstance(raw, dict):
            raise FileTextError("Each attachment must include a name and data.")
        name = _clean_name(raw.get("name"))
        data = raw.get("data")
        if not isinstance(data, str):
            raise FileTextError(f"{name} has no file data.")
        encoded_total += len(data)
        if len(data) > max_encoded or encoded_total > max_encoded:
            raise FileTextError("The attachments are too big. You can attach up to 3 MB in total.")
        try:
            blob = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError, TypeError):
            raise FileTextError(f"{name} isn't valid base64 data.") from None
        decoded_total += len(blob)
        if decoded_total > MAX_TOTAL:
            raise FileTextError("The attachments are too big. You can attach up to 3 MB in total.")
        items.append((name, blob))

    names = [name for name, _ in items]
    images, docs, skipped = [], [], []
    for name, blob in items:
        ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
        detected = image_type(blob)
        if ext in _IMAGE_EXTS:
            if detected is None:
                skipped.append({"name": name, "reason": "it isn't a valid JPG, PNG or WebP image."})
                continue
            mime = detected
        elif detected is not None:
            mime = detected
        else:
            mime = None
        if mime:
            if len(images) >= MAX_IMAGES:
                raise FileTextError(f"You can attach at most {MAX_IMAGES} images.")
            images.append({
                "type": mime,
                "data": base64.b64encode(blob).decode("ascii"),
                "name": name,
            })
            continue
        try:
            text = extract(name, blob)
        except FileTextError as e:
            skipped.append({"name": name, "reason": str(e)})
            continue
        except Exception:
            skipped.append({"name": name, "reason": "it couldn't be read."})
            continue
        docs.append((name, hide_personal(text)))

    if not images and not docs:
        reasons = "; ".join(f"{s['name']}: {s['reason']}" for s in skipped)
        raise FileTextError(reasons or "None of the attached files could be read.")

    return {
        "text": _share_text(docs),
        "images": images,
        "names": names,
        "skipped": skipped,
    }
