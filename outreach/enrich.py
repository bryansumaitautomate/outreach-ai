"""Website-based contact enrichment (no API key).

Reads a SMALL number of public pages on a company's OWN website (home, about,
team, contact, ...) and SUGGESTS up to a couple of people — name, job title,
published work email if present, and the source page URL. It NEVER saves on
its own (the caller shows suggestions for review first), never sends mail, and
never bypasses the approval flow. Published addresses are labeled "found", not
verified.

Safety (SSRF): fetches are restricted to public HTTP(S) hosts. Hosts that
resolve to private, loopback, link-local, multicast, reserved or unspecified
addresses are refused — before connecting and again on every redirect hop.
Scheme is http/https only, credentials-in-URL are refused, and each fetch is
bounded by time, size and redirect-count limits. The fetcher is injectable so
tests exercise the parsing/dedup logic with mock pages and no network.
"""
from __future__ import annotations

import ipaddress
import json
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from html import unescape

from . import models

# --- limits / policy --------------------------------------------------------
ALLOWED_SCHEMES = ("http", "https")
USER_AGENT = "OutreachAI-Enrichment/0.1 (public contact discovery)"
DEFAULT_TIMEOUT = 6.0
MAX_BYTES = 600_000          # per page
MAX_REDIRECTS = 3
MAX_PAGES = 7                # candidate pages read per company
MAX_SECONDS = 20             # start no new page after this; slow sites add up
MAX_PEOPLE = 2               # people suggested per company

# Local-parts that denote a shared/role inbox rather than a person.
GENERAL_LOCALS = {
    "info", "contact", "hello", "hi", "sales", "support", "team", "office",
    "admin", "enquiries", "inquiries", "press", "media", "careers", "jobs",
    "hr", "billing", "help", "no-reply", "noreply", "postmaster", "webmaster",
    "mail", "general",
}

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_NAME_RE = re.compile(r"^[A-Z][a-z'’\-]+(?:\s+[A-Z][a-z'’\-]+){1,2}$")
_TAG_RE = re.compile(r"<[^>]+>")
_LDJSON_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL)
_MAILTO_RE = re.compile(
    r'<a[^>]+href=["\']mailto:([^"\'?]+)[^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL)


class EnrichError(Exception):
    """Enrichment could not proceed (bad input, non-HTML, etc.)."""


class BlockedError(EnrichError):
    """A fetch was refused for safety or by the remote site."""


# --- SSRF-guarded fetch ------------------------------------------------------
def _check_host_public(host: str) -> None:
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise BlockedError(f"cannot resolve host: {host}")
    ips = {info[4][0] for info in infos}
    if not ips:
        raise BlockedError(f"no address for host: {host}")
    for ip in ips:
        addr = ipaddress.ip_address(ip)
        if (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_multicast or addr.is_reserved or addr.is_unspecified):
            raise BlockedError(f"host resolves to a non-public address ({ip})")


def _validate_url(url: str) -> urllib.parse.ParseResult:
    p = urllib.parse.urlparse(url)
    if p.scheme not in ALLOWED_SCHEMES:
        raise BlockedError(f"scheme not allowed: {p.scheme or '(none)'}")
    if "@" in (p.netloc or ""):
        raise BlockedError("credentials in URL are not allowed")
    if not p.hostname:
        raise BlockedError("missing host")
    _check_host_public(p.hostname)
    return p


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # Never auto-follow; the caller re-validates each hop against the SSRF rules.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def safe_fetch(url: str, *, timeout: float = DEFAULT_TIMEOUT,
               max_bytes: int = MAX_BYTES,
               max_redirects: int = MAX_REDIRECTS) -> tuple[str, str]:
    """Fetch one public HTML page. Returns (final_url, html). Raises
    BlockedError (refused/unsafe/blocked) or EnrichError (not HTML)."""
    current = url
    for _ in range(max_redirects + 1):
        _validate_url(current)
        req = urllib.request.Request(current, headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
        })
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            resp = opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                loc = e.headers.get("Location")
                if not loc:
                    raise BlockedError("redirect without a location")
                current = urllib.parse.urljoin(current, loc)
                continue
            raise BlockedError(f"site returned HTTP {e.code}")
        except (urllib.error.URLError, ssl.SSLError, OSError) as e:
            raise BlockedError(f"fetch failed: {getattr(e, 'reason', e)}")
        with resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if ctype and "html" not in ctype and "xml" not in ctype:
                raise EnrichError(f"not an HTML page ({ctype.split(';')[0]})")
            raw = resp.read(max_bytes + 1)[:max_bytes]
        charset = "utf-8"
        if "charset=" in ctype:
            charset = ctype.split("charset=", 1)[1].split(";")[0].strip() or "utf-8"
        try:
            return current, raw.decode(charset, "replace")
        except LookupError:
            return current, raw.decode("utf-8", "replace")
    raise BlockedError("too many redirects")


# --- URL construction --------------------------------------------------------
def _host_of(website_or_domain: str) -> str:
    s = (website_or_domain or "").strip()
    if "://" in s:
        return (urllib.parse.urlparse(s).hostname or "").lower()
    return s.split("/")[0].strip().rstrip(".").lower()


def candidate_urls(website_or_domain: str) -> list[str]:
    host = _host_of(website_or_domain)
    if not host:
        return []
    base = f"https://{host}"
    # Contact pages first: that is where addresses are, and only MAX_PAGES are read.
    paths = ["", "/contact", "/contact-us", "/about", "/team", "/our-team",
             "/about-us", "/people", "/company", "/leadership"]
    return [base + p for p in paths]


# --- parsing / extraction ----------------------------------------------------
def _strip_tags(s: str) -> str:
    return re.sub(r"\s+", " ", _TAG_RE.sub(" ", s)).strip()


_LD_RE = re.compile(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", re.I | re.S)
_ADDRESS_RE = re.compile(r"<address\b[^>]*>(.*?)</address>", re.I | re.S)


def postal_address(html: str) -> str:
    """The address a page states about its own business, or "". Reads the
    schema.org data first, then an <address> tag that looks like a street."""
    def walk(node, depth=0):
        if depth > 8:
            return ""
        if isinstance(node, list):
            return next((x for x in (walk(n, depth + 1) for n in node) if x), "")
        if not isinstance(node, dict):
            return ""
        if node.get("streetAddress"):
            country = node.get("addressCountry")
            if isinstance(country, dict):
                country = country.get("name")
            parts = [node["streetAddress"], node.get("addressLocality"),
                     node.get("addressRegion"), node.get("postalCode"), country]
            return ", ".join(_strip_tags(unescape(p)).strip(" ,") for p in parts
                             if isinstance(p, str) and p.strip())
        return next((x for x in (walk(v, depth + 1) for v in node.values()) if x), "")

    for block in _LD_RE.findall(html):
        try:
            found = walk(json.loads(block))
        except ValueError:
            continue
        if found:
            return found[:200]
    for block in _ADDRESS_RE.findall(html):
        text = _strip_tags(unescape(re.sub(r"<br\s*/?>|</(?:p|div|li)>", ", ", block, flags=re.I)))
        text = re.sub(r"(\s*,\s*)+", ", ", text).strip(" ,")
        if 10 <= len(text) <= 200 and "@" not in text and re.search(r"\d", text) and "," in text:
            return text
    return ""


def site_address(site: str, fetch=None) -> str:
    """The company's address from its home or contact page, or ""."""
    fetch = fetch or (lambda u: safe_fetch(u, timeout=5.0))
    for url in candidate_urls(site)[:2]:
        try:
            found = postal_address(fetch(url)[1])
        except EnrichError:
            continue
        if found:
            return found
    return ""


def _email_domain_matches(email: str, site_domain: str) -> bool:
    dom = email.rsplit("@", 1)[-1].lower()
    sd = site_domain.lower().removeprefix("www.")
    return dom == sd or dom.endswith("." + sd) or sd.endswith("." + dom)


def is_general_inbox(email: str) -> bool:
    return email.split("@", 1)[0].lower() in GENERAL_LOCALS


def _split_name(full: str) -> tuple[str, str]:
    parts = full.split()
    if not parts:
        return "", ""
    return parts[0], " ".join(parts[1:])


def _people_from_ldjson(html: str) -> list[dict]:
    out: list[dict] = []

    def walk(node):
        if isinstance(node, list):
            for n in node:
                walk(n)
            return
        if not isinstance(node, dict):
            return
        t = node.get("@type")
        types = t if isinstance(t, list) else [t]
        if any(str(x).lower() == "person" for x in types if x):
            name = node.get("name")
            if isinstance(name, str) and name.strip():
                fn, ln = _split_name(name.strip())
                email = node.get("email")
                if isinstance(email, str):
                    email = email.replace("mailto:", "").strip().lower() or None
                else:
                    email = None
                title = node.get("jobTitle")
                if isinstance(title, list):
                    title = ", ".join(str(x) for x in title)
                out.append({"first_name": fn, "last_name": ln,
                            "title": title if isinstance(title, str) else None,
                            "email": email})
        for v in node.values():
            if isinstance(v, (list, dict)):
                walk(v)

    for block in _LDJSON_RE.findall(html):
        try:
            walk(json.loads(block.strip()))
        except (ValueError, TypeError):
            continue
    return out


def _people_from_mailto(html: str) -> list[dict]:
    out = []
    for addr, inner in _MAILTO_RE.findall(html):
        email = addr.strip().lower()
        if not _EMAIL_RE.fullmatch(email):
            continue
        text = _strip_tags(inner)
        name = text if _NAME_RE.match(text) else ""
        fn, ln = _split_name(name)
        out.append({"first_name": fn, "last_name": ln, "title": None,
                    "email": email})
    return out


def extract(html: str, site_domain: str) -> dict:
    """Return {'people': [...], 'inbox': <email|None>} from one page's HTML.

    A "person" has a name and/or a non-role work email on the company domain.
    A role address on the company domain becomes the shared company inbox.
    """
    people: list[dict] = []
    seen_emails: set[str] = set()
    inbox = None

    def consider(cand: dict):
        nonlocal inbox
        email = (cand.get("email") or "").lower() or None
        if email:
            if email in seen_emails:
                return
            seen_emails.add(email)
            if is_general_inbox(email):
                if inbox is None and _email_domain_matches(email, site_domain):
                    inbox = email
                return  # role inbox is never a person
        # Keep as a person only if we have a name OR a work email on the domain.
        has_name = bool(cand.get("first_name"))
        work_email = bool(email and _email_domain_matches(email, site_domain))
        if has_name or work_email:
            people.append({
                "first_name": cand.get("first_name") or "",
                "last_name": cand.get("last_name") or "",
                "title": cand.get("title") or "",
                "email": email if work_email else None,
                "email_source": "published" if work_email else None,
            })

    for c in _people_from_ldjson(html):
        consider(c)
    for c in _people_from_mailto(html):
        consider(c)
    # Any remaining bare work emails in text (no name) — low priority.
    for email in {e.lower() for e in _EMAIL_RE.findall(_strip_tags(html))}:
        if email not in seen_emails:
            consider({"email": email})

    return {"people": people, "inbox": inbox}


def _rank(people: list[dict]) -> list[dict]:
    def score(p):
        return (bool(p.get("first_name")), bool(p.get("title")),
                bool(p.get("email")))
    # De-dup by (name, email); keep the richest.
    best: dict[tuple, dict] = {}
    for p in people:
        key = (p.get("first_name", "").lower(), p.get("last_name", "").lower(),
               p.get("email") or "")
        if key not in best or score(p) > score(best[key]):
            best[key] = p
    return sorted(best.values(), key=score, reverse=True)


def _contact_exists(conn, company_id: int, person: dict) -> bool:
    # Scope the existence check to the acting member (NULL = legacy/shared) so
    # it never reveals another member's contacts.
    actor = models.current_actor()
    scope = " AND (owner_email = ? OR owner_email IS NULL)" if actor else ""
    tail = [actor] if actor else []
    email = (person.get("email") or "").strip().lower()
    if email:
        row = conn.execute("SELECT 1 FROM contacts WHERE lower(email)=?" + scope,
                           [email, *tail]).fetchone()
        if row:
            return True
    fn = (person.get("first_name") or "").strip()
    ln = (person.get("last_name") or "").strip()
    if fn:
        row = conn.execute(
            "SELECT 1 FROM contacts WHERE company_id=? AND lower(first_name)=lower(?) "
            "AND lower(IFNULL(last_name,''))=lower(?)" + scope,
            [company_id, fn, ln, *tail]).fetchone()
        if row:
            return True
    return False


# --- orchestration -----------------------------------------------------------
def enrich_company(conn, company_id: int, fetch=None, *,
                   max_pages: int = MAX_PAGES,
                   max_people: int = MAX_PEOPLE) -> dict:
    """Read the company's own site and return people SUGGESTIONS (not saved).

    ``fetch(url) -> (final_url, html)`` is injectable (defaults to safe_fetch);
    it may raise BlockedError/EnrichError for a page, which is recorded and
    skipped. Suggestions are de-duplicated and flagged ``existing`` when a
    matching contact is already on file; nothing is written here.
    """
    fetch = fetch or safe_fetch
    company = models.get_company(conn, company_id)
    if not company:
        raise KeyError(company_id)
    site = company.get("website") or company.get("domain")
    if not site:
        raise EnrichError("this company has no website or domain to read")
    site_domain = _host_of(site).lower().removeprefix("www.")

    urls = candidate_urls(site)
    pages_read: list[str] = []
    notes: list[str] = []
    collected: list[dict] = []
    inbox = None
    blocked = 0
    deadline = time.monotonic() + MAX_SECONDS

    for url in urls[:max_pages]:
        if time.monotonic() > deadline:
            notes.append("the site is slow, so the remaining pages were skipped")
            break
        try:
            final_url, html = fetch(url)
        except BlockedError as e:
            notes.append(f"{url} — {e}")
            blocked += 1
            if blocked >= 3:
                notes.append("the site appears to block automated access; stopped")
                break
            continue
        except EnrichError as e:
            notes.append(f"{url} — {e}")
            continue
        pages_read.append(final_url)
        page = extract(html, site_domain)
        for p in page["people"]:
            p["source"] = final_url
            collected.append(p)
        if inbox is None and page["inbox"]:
            inbox = page["inbox"]
        named = [p for p in collected if p.get("first_name")]
        if len(_rank(named)) >= max_people and inbox:
            break

    suggestions = _rank(collected)[:max_people]
    for s in suggestions:
        s["existing"] = _contact_exists(conn, company_id, s)

    return {
        "company_id": company_id,
        "company": company.get("name"),
        "site": site,
        "suggestions": suggestions,
        "company_inbox": inbox,
        "pages_read": pages_read,
        "notes": notes,
        "disclaimer": ("Published addresses are shown as FOUND, not verified. "
                       "Review before saving; nothing is sent."),
    }
