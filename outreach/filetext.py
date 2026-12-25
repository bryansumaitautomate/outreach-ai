"""Read attached files for Nova, in memory only. Nothing here is stored or logged.

Documents, spreadsheets, slides, emails, web pages, JSON and any other real text
file become plain text (bounded in size), and real images are passed through to a
vision-capable model. Nothing is ever run, and ZIPs, media and programs are
refused with a reason. ZIP-based Office formats are never trusted: bytes are
counted as they are actually decompressed, and markup carrying DOCTYPE/ENTITY
declarations (or UTF-16 encoded XML) is refused.
"""
from __future__ import annotations

import base64
import binascii
import csv
import io
import json
import re
import zipfile
import xml.etree.ElementTree as ET
from html.parser import HTMLParser

MAX_FILES = 5
MAX_IMAGES = 3
MAX_TOTAL = 3_000_000
MAX_CHARS = 24_000
MAX_UNZIPPED = 20 * 1024 * 1024
MAX_PAGES = 30
MAX_ROWS = 150
MAX_COLS = 60
MAX_SLIDES = 60
MAX_MARKUP = 400_000        # characters of HTML or RTF read before stripping markup

# The browser turns every picture into a JPG, so the others only arrive here if it couldn't.
_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif",
               ".heic", ".heif", ".tif", ".tiff"}


def _refusals() -> dict:
    out = {}
    for exts, why in (
        ("zip rar 7z gz tgz tar bz2 xz", "Nova can't open ZIP files. Take the files out "
                                         "and attach them directly."),
        ("mp4 mov avi mkv webm wmv m4v mp3 wav m4a aac ogg flac",
         "Nova can't watch or listen to files. Attach a transcript or a screenshot instead."),
        ("exe msi apk app dmg iso dll bin jar deb rpm",
         "Program files have nothing Nova can read."),
        ("doc dot", "This is an older Word file. Save it as .docx or PDF and attach that."),
        ("ppt pps", "This is an older PowerPoint file. Save it as .pptx or PDF and attach that."),
        ("pages numbers odt ods odp epub",
         "Nova can't read this format. Export it as a PDF and attach that."),
        ("psd ai sketch fig indd", "Nova can't read design files. Export it as a PNG or PDF "
                                   "and attach that."),
        ("key", "This could be a private key, so it wasn't sent to your AI provider. "
                "If it's a Keynote file, export it as a PDF."),
        ("env pem p12 pfx ppk keystore jks kdbx",
         "This file may hold passwords or keys, so it wasn't sent to your AI provider."),
    ):
        out.update({"." + e: why for e in exts.split()})
    return out


_REFUSED = _refusals()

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
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):      # Windows "Unicode" text
        return data.decode("utf-16", errors="replace")
    if b"\x00" in data:
        raise FileTextError(f"{name} looks like binary data, not a text file.")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _extract_any(name: str, data: bytes) -> str:
    """Any other type: used only when the bytes really are readable text."""
    unreadable = FileTextError("Nova can't read this type of file. Export it as a PDF, "
                               "Word or text file and attach that.")
    try:
        text = _decode_text(data, name)
    except FileTextError:
        raise unreadable from None
    odd = len(re.findall("[\x00-\x08\x0e-\x1a\x1c-\x1f\x7f\ufffd]", text))
    if odd * 100 > len(text):
        raise unreadable
    return text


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


def _extract_csv(name: str, data: bytes, delimiter: str = ",") -> str:
    text = _decode_text(data, name)
    try:
        rows = [r for r in csv.reader(io.StringIO(text), delimiter=delimiter, strict=True)
                if any((c or "").strip() for c in r)]
    except csv.Error:
        # One stray quote only spoils its own line; later lines stay separate rows.
        rows = []
        limit = csv.field_size_limit()
        for line in text.splitlines():
            if not line.strip():
                continue
            if '"' not in line and len(line) <= limit:
                row = line.split(delimiter)
            else:
                try:
                    row = next(csv.reader([line], delimiter=delimiter), [])
                except csv.Error:
                    row = [line]
            if any((c or "").strip() for c in row):
                rows.append(row)
    return _table_text(rows)


# ---- json, web pages, rtf and saved emails -----------------------------------

def _json_cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _extract_json(name: str, data: bytes, lines: bool = False) -> str:
    """A list of records reads as a table; anything else stays JSON."""
    text = _decode_text(data, name)
    try:
        value = ([json.loads(ln) for ln in text.splitlines() if ln.strip()]
                 if lines else json.loads(text))
        if isinstance(value, dict) and len(value) == 1:       # {"customers": [...]}
            inner = next(iter(value.values()))
            if isinstance(inner, list) and inner and all(isinstance(v, dict) for v in inner):
                value = inner
        if isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
            keys = list(dict.fromkeys(k for row in value for k in row))[:MAX_COLS]
            return _table_text([keys] + [[_json_cell(row.get(k)) for k in keys]
                                         for row in value])
        return json.dumps(value, ensure_ascii=False, indent=1)
    except (ValueError, RecursionError):
        return text             # broken or unusual JSON is still readable


_CELL = "\x00"


class _PageText(HTMLParser):
    _HIDDEN = {"script", "style", "template", "noscript", "svg"}
    _BREAKS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
               "section", "article", "table", "ul", "ol", "title", "header", "footer"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.hidden, self.tables = [], 0, []

    def _cell(self):
        if self.tables:
            row = self.tables[-1]
            if row[0]:
                self.parts.append(_CELL)
            row[0] += 1

    def handle_starttag(self, tag, attrs):
        if tag in self._HIDDEN:
            self.hidden += 1
        elif tag == "table":
            self.tables.append([0])
        elif tag == "tr":
            if self.tables:
                self.tables[-1][0] = 0
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self._cell()
        elif tag in self._BREAKS:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag in self._HIDDEN:
            return
        if tag in ("td", "th"):
            self._cell()
        elif tag in self._BREAKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._HIDDEN:
            self.hidden = max(0, self.hidden - 1)
        elif tag == "table":
            if self.tables:
                self.tables.pop()
            self.parts.append("\n")
        elif tag == "tr":
            if self.tables:
                self.tables[-1][0] = 0
            self.parts.append("\n")
        elif tag in self._BREAKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(re.sub(r"\s+", " ", data.replace(_CELL, "")))


def _html_text(markup: str) -> str:
    page = _PageText()
    page.feed(markup[:MAX_MARKUP])
    page.close()
    lines = []
    for raw in "".join(page.parts).splitlines():
        line = " | ".join(" ".join(cell.split()) for cell in raw.split(_CELL)).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


_RTF = re.compile(r"\\([a-z]{1,32})(-?\d{1,10})? ?|\\'([0-9a-f]{2})|\\([^a-z])|([{}])|[\r\n]+|([^\\{}\r\n]+)",
                  re.IGNORECASE)
_RTF_SKIP = {"fonttbl", "colortbl", "stylesheet", "info", "pict", "object", "themedata",
             "datastore", "listtable", "listoverridetable", "rsidtbl", "generator",
             "xmlnstbl", "latentstyles", "fldinst"}


def _rtf_text(raw: str) -> str:
    out, stack, skip, uc, drop = [], [], False, 1, 0
    for m in _RTF.finditer(raw[:MAX_MARKUP]):
        word, arg, hexed, sign, brace, plain = m.groups()
        if brace == "{":
            stack.append((skip, uc))
            drop = 0
        elif brace:
            skip, uc = stack.pop() if stack else (False, 1)
            drop = 0
        elif word:
            word = word.lower()
            if word in _RTF_SKIP:
                skip = True
            elif skip:
                continue
            elif word in ("par", "line", "row", "sect", "page"):
                out.append("\n")
            elif word in ("tab", "cell"):
                out.append("\t")
            elif word == "uc":
                uc = max(0, min(int(arg or 1), 8))
            elif word == "u" and arg:
                code = int(arg) % 65536
                out.append("" if 0xD800 <= code <= 0xDFFF else chr(code))
                drop = uc           # the stand-in characters that follow
        elif sign == "*":
            skip = True
        elif not skip:
            if hexed:
                if drop:
                    drop -= 1
                else:
                    out.append(bytes([int(hexed, 16)]).decode("cp1252", errors="replace"))
            elif sign:
                out.append({"~": " ", "_": "-"}.get(sign, sign if sign in "\\{}" else ""))
            elif plain:
                out.append(plain[drop:])
                drop = max(0, drop - len(plain))
    return "".join(out)


def _eml_header(msg, name: str) -> str:
    value = msg.get(name)
    if value is None:
        return ""
    try:
        from email.header import decode_header, make_header
        value = str(make_header(decode_header(str(value))))
    except Exception:
        value = str(value)
    return " ".join(value.split())


def _extract_eml(name: str, data: bytes) -> str:
    from email import policy
    from email.parser import BytesParser
    try:
        msg = BytesParser(policy=policy.compat32).parsebytes(data)
        head = [f"{h}: {v}" for h in ("From", "To", "Date", "Subject")
                if (v := _eml_header(msg, h))]
        plain = html_part = None
        extra = []
        stack = [msg]
        while stack:
            part = stack.pop()
            ctype = part.get_content_type()
            if part.is_multipart():
                if ctype == "message/rfc822":
                    if len(extra) < 20:
                        extra.append(str(part.get_filename() or "file")[:120])
                    continue
                payload = part.get_payload()
                if isinstance(payload, list):
                    stack.extend(reversed(payload))
                continue
            disp = part.get_content_disposition()
            filename = part.get_filename()
            if disp == "attachment" or filename:
                if len(extra) < 20:
                    extra.append(str(filename or "file")[:120])
                continue
            if ctype == "text/plain" and plain is None:
                plain = part
            elif ctype == "text/html" and html_part is None:
                html_part = part
        body = plain if plain is not None else html_part
        text = ""
        if body is not None:
            raw = body.get_payload(decode=True)
            if raw is None:
                raw = body.get_payload()
            if isinstance(raw, str):
                text = raw
            elif raw:
                charset = body.get_content_charset() or "utf-8"
                try:
                    text = raw.decode(charset)
                except (LookupError, UnicodeDecodeError):
                    try:
                        text = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        text = raw.decode("cp1252", errors="replace")
            if body.get_content_type() == "text/html":
                text = _html_text(text)
    except Exception as e:
        raise _damaged(".eml") from e
    if extra:
        text += "\n(Its attachments weren't read: " + ", ".join(extra) + ")"
    return "\n".join(head) + "\n\n" + text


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


def _extract_pptx(name: str, data: bytes) -> str:
    slides = []
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            used = [0]
            parts = sorted((int(m.group(1)), n) for n in z.namelist()
                           if (m := re.fullmatch(r"ppt/slides/slide(\d{1,6})\.xml", n)))
            if not parts:
                raise _damaged(".pptx")
            for num, part in parts[:MAX_SLIDES]:
                root = _parse_xml(_read_member(z, part, used), ".pptx")
                lines = ["".join(t.text or "" for t in p.iter() if _local(t.tag) == "t").strip()
                         for p in root.iter() if _local(p.tag) == "p"]
                lines = [ln for ln in lines if ln]
                if lines:
                    slides.append(f"Slide {num}\n" + "\n".join(lines))
    except FileTextError:
        raise
    except Exception as e:
        raise _damaged(".pptx") from e
    if not slides:
        raise FileTextError("These slides have no readable text. Attach a screenshot of them instead.")
    return "\n\n".join(slides)


def _extract_xls(name: str, data: bytes) -> str:
    """Excel 97-2003. Many apps export a web page or CSV under this name."""
    if data[:2] == b"PK":
        return _extract_xlsx(name, data)
    if data[:4] != b"\xd0\xcf\x11\xe0" and data[:1] != b"\x09":
        text = _extract_any(name, data)
        if text.lstrip()[:1] == "<":
            return _html_text(text)
        return _extract_csv(name, data, "\t" if "\t" in text[:2000] else ",")
    try:
        import xlrd
    except ImportError as e:
        raise FileTextError("This is an older Excel file. Save it as .xlsx and attach that.") from e
    try:
        book = xlrd.open_workbook(file_contents=data, logfile=io.StringIO(), on_demand=True)
        tables = []
        for i in range(min(book.nsheets, 3)):
            sheet, rows = book.sheet_by_index(i), []
            for n in range(sheet.nrows):
                row = []
                for c in sheet.row(n)[:_XLSX_MAX_COL]:
                    v = c.value
                    if c.ctype == xlrd.XL_CELL_DATE:
                        try:
                            v = xlrd.xldate_as_datetime(v, book.datemode).date().isoformat()
                        except Exception:
                            pass
                    elif isinstance(v, float) and v.is_integer():
                        v = int(v)
                    row.append("" if c.ctype == xlrd.XL_CELL_ERROR else str(v))
                if any(v.strip() for v in row):
                    rows.append(row)
            if rows:
                tables.append(_table_text(rows))
    except Exception as e:
        raise FileTextError("This Excel file is damaged or password protected, "
                            "so it can't be read.") from e
    return "\n\n".join(tables)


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


def _markup(strip):
    return lambda name, data: strip(_decode_text(data, name))


_READERS = {
    ".txt": lambda n, d: _decode_text(d, n),
    ".csv": _extract_csv,
    ".tsv": lambda n, d: _extract_csv(n, d, "\t"),
    ".json": _extract_json,
    ".jsonl": lambda n, d: _extract_json(n, d, lines=True),
    ".html": _markup(_html_text),
    ".rtf": _markup(_rtf_text),
    ".eml": _extract_eml,
    ".docx": _extract_docx,
    ".pptx": _extract_pptx,
    ".xlsx": _extract_xlsx,
    ".xls": _extract_xls,
    ".pdf": _extract_pdf,
}
_SAME_AS = {".md": ".txt", ".htm": ".html", ".ndjson": ".jsonl", ".geojson": ".json",
            ".docm": ".docx", ".pptm": ".pptx", ".ppsx": ".pptx", ".xlsm": ".xlsx"}
_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----")


def _ext(name: str) -> str:
    return "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""


def extract(name: str, data: bytes) -> str:
    """Plain text of one file, or FileTextError with a member-facing reason."""
    ext = _ext(name)
    if name.lower().startswith(".env"):
        ext = ".env"
    if ext in _REFUSED:
        raise FileTextError(_REFUSED[ext])
    if data[:5] == b"%PDF-":
        ext = ".pdf"
    text = _READERS.get(_SAME_AS.get(ext, ext), _extract_any)(name, data).strip()
    if not text:
        raise FileTextError(f"{name} is empty.")
    if _PRIVATE_KEY.search(text):
        raise FileTextError(_REFUSED[".pem"])
    return text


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
        ext = _ext(name)
        detected = image_type(blob)
        if ext in _IMAGE_EXTS:
            if detected is None:
                skipped.append({"name": name, "reason": "it can't be opened as a picture. Send it as a JPG or PNG."})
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
