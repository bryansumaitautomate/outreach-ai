"""Prospecting via OpenStreetMap — find companies by what + where (no API key).

Free, read-only services:
  * Geocoding turns a place name into a bounding box — Nominatim first, then
    Photon (Komoot) as a fallback on independent infrastructure, since public
    Nominatim often blocks cloud / datacenter IPs.
  * Overpass API returns named businesses (office / shop / craft / company)
    inside that box, optionally narrowed by a keyword on the name — tried
    across several mirrors.

It returns CANDIDATES for review (name, website domain, city, category,
address, source) — it never saves on its own; the caller imports the selected
rows via models.upsert_company (owner-scoped, deduped). No AI, no email, no
approval bypass. The HTTP fetcher is injectable so tests run on canned JSON
with no network.

Clean-room implementation; no third-party code was copied.
"""
from __future__ import annotations

import json
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


def _log(msg: str) -> None:
    """Diagnostic line to stderr (shows in Vercel runtime logs). No secrets."""
    try:
        print(f"[prospect] {msg}", file=sys.stderr, flush=True)
    except Exception:
        pass


def _host(url: str) -> str:
    try:
        return urllib.parse.urlparse(url).hostname or url
    except ValueError:
        return url

# Fixed, public service endpoints (never user-controlled → no SSRF surface).
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
# Photon (Komoot) is a second, independent geocoder on different infrastructure.
# Nominatim frequently blocks datacenter / cloud IPs (so geocoding fails from a
# serverless host even though Overpass works); Photon usually still answers, so
# we fall back to it. Open, no API key.
PHOTON_URL = "https://photon.komoot.io/api/"
# Several Overpass mirrors: the main instance is often at capacity (502/429) or
# blocks cloud IPs, so we try them in order and fall back to the next. Order is
# by observed reliability from the hosted (Vercel) region — kumi.systems and
# private.coffee return non-JSON error pages to datacenter IPs, so they go last.
OVERPASS_ENDPOINTS = (
    "https://overpass.osm.ch/api/interpreter",
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
)
OVERPASS_URL = OVERPASS_ENDPOINTS[0]  # kept for reference/back-compat
# Generic UA (required by Nominatim/Overpass policy); no personal/account info.
USER_AGENT = "OutreachAI-Prospect/0.1 (OpenStreetMap company discovery)"
DEFAULT_TIMEOUT = 18.0
# Geocoding is quick; give it a short leash. Overpass can be slow, so its CLIENT
# read timeout must be LONGER than the server-side [timeout:N] in the query
# below — otherwise the socket aborts ("read operation timed out") before
# Overpass can return, and the next mirror is tried for nothing.
GEOCODE_TIMEOUT = 12.0
OVERPASS_SERVER_TIMEOUT = 15   # seconds Overpass itself will spend, server-side
OVERPASS_TIMEOUT = OVERPASS_SERVER_TIMEOUT + 10.0   # client waits a bit longer
MAX_BYTES = 4_000_000
# Business POI categories we treat as "companies" (OSM tag keys).
_CATEGORY_KEYS = ("office", "shop", "craft", "company")


class ProspectError(Exception):
    """Discovery could not proceed. Message is safe to show the user."""


# Transient upstream statuses worth a quick retry — the public OSM instances
# (Overpass especially) routinely return these under load or for cloud IPs.
_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
_TIMEOUT_MSG = ("the map service timed out — try a narrower location "
                "(a city rather than a whole country or region)")


def _http_get_json(url: str, *, timeout: float = DEFAULT_TIMEOUT,
                   retries: int = 1) -> object:
    """GET JSON, retrying transient upstream errors (502/503/429/…) a few
    times with a short backoff. Raises ProspectError with a safe message."""
    req = urllib.request.Request(url, method="GET",
                                 headers={"User-Agent": USER_AGENT,
                                          "Accept": "application/json"})
    raw = None
    for attempt in range(retries + 1):
        last = attempt == retries
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(MAX_BYTES + 1)
            break
        except urllib.error.HTTPError as e:
            _log(f"{_host(url)} HTTP {e.code} (attempt {attempt + 1}/{retries + 1})")
            if e.code in _RETRY_STATUS and not last:
                time.sleep(0.4 * (attempt + 1))
                continue
            raise ProspectError(
                f"the map service is busy (HTTP {e.code}) — please try again "
                "in a moment") from e
        except (TimeoutError, socket.timeout) as e:
            _log(f"{_host(url)} timeout (attempt {attempt + 1}/{retries + 1})")
            if not last:
                time.sleep(0.4 * (attempt + 1))
                continue
            raise ProspectError(_TIMEOUT_MSG) from e
        except (urllib.error.URLError, OSError) as e:
            reason = getattr(e, "reason", None)
            _log(f"{_host(url)} URLError: {reason!r} (attempt {attempt + 1}/{retries + 1})")
            if isinstance(reason, (TimeoutError, socket.timeout)):
                if not last:
                    time.sleep(0.4 * (attempt + 1))
                    continue
                raise ProspectError(_TIMEOUT_MSG) from e
            if not last:
                time.sleep(0.4 * (attempt + 1))
                continue
            raise ProspectError(f"could not reach the map service: {e}") from e
    if raw is None:
        raise ProspectError("could not reach the map service")
    if len(raw) > MAX_BYTES:
        raise ProspectError("map service response too large")
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except ValueError as e:
        raise ProspectError(f"map service returned invalid data: {e}") from e


def _geocode_nominatim(place: str, fetch) -> tuple | None:
    q = urllib.parse.urlencode({"q": place, "format": "jsonv2", "limit": "1"})
    data = fetch(f"{NOMINATIM_URL}?{q}")
    if not isinstance(data, list) or not data:
        return None
    bb = data[0].get("boundingbox")  # [south, north, west, east] as strings
    try:
        south, north, west, east = (float(x) for x in bb)
    except (TypeError, ValueError):
        return None
    return south, west, north, east


def _geocode_photon(place: str, fetch) -> tuple | None:
    q = urllib.parse.urlencode({"q": place, "limit": "1"})
    data = fetch(f"{PHOTON_URL}?{q}")
    feats = data.get("features") if isinstance(data, dict) else None
    if not feats:
        return None
    feat = feats[0] or {}
    ext = (feat.get("properties") or {}).get("extent")  # [west, north, east, south]
    try:
        if ext and len(ext) == 4:
            west, north, east, south = (float(x) for x in ext)
            return south, west, north, east
        coords = (feat.get("geometry") or {}).get("coordinates")  # [lon, lat]
        if coords and len(coords) == 2:
            lon, lat = float(coords[0]), float(coords[1])
            pad = 0.15  # ~15 km box around a point with no extent
            return lat - pad, lon - pad, lat + pad, lon + pad
    except (TypeError, ValueError):
        return None
    return None


def geocode(place: str, *, fetch=None) -> tuple[float, float, float, float]:
    """Resolve a place name to a (south, west, north, east) bounding box.

    Tries Nominatim first, then Photon (Komoot) on different infrastructure —
    so geocoding still works when one blocks the caller's IP. Raises
    ProspectError only if neither can resolve the place."""
    place = (place or "").strip()
    if not place:
        raise ProspectError("a location is required (city, region or country)")
    fetch = fetch or (lambda u: _http_get_json(u, timeout=GEOCODE_TIMEOUT, retries=2))
    last_err: Exception | None = None
    for resolver in (_geocode_nominatim, _geocode_photon):
        name = resolver.__name__.replace("_geocode_", "")
        try:
            box = resolver(place, fetch)
        except ProspectError as e:
            _log(f"geocode via {name} failed: {e}")
            last_err = e
            continue
        if box:
            _log(f"geocode via {name} OK")
            return box
        _log(f"geocode via {name}: no result")
    if last_err:
        # Both reachable attempts failed upstream — surface the reason.
        raise last_err
    raise ProspectError(f"couldn't find a place called '{place}'")


_KW_SANITIZE = re.compile(r"[^a-z0-9 ]+")


def _overpass_query(bbox: tuple[float, float, float, float], keyword: str,
                    cap: int) -> str:
    south, west, north, east = bbox
    b = f"{south:.6f},{west:.6f},{north:.6f},{east:.6f}"  # floats only: safe
    # Sanitize the keyword to [a-z0-9 ] before embedding — no QL injection.
    kw = _KW_SANITIZE.sub(" ", (keyword or "").lower()).strip()
    name_filter = f'["name"~"{kw}",i]' if kw else '["name"]'
    parts = "\n  ".join(f'nwr{name_filter}["{k}"]({b});' for k in _CATEGORY_KEYS)
    return (f"[out:json][timeout:{OVERPASS_SERVER_TIMEOUT}];\n(\n  {parts}\n);"
            f"\nout center {int(cap)};")


def _domain_from_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    if "://" not in url:
        url = "http://" + url
    try:
        host = urllib.parse.urlparse(url).hostname or ""
    except ValueError:
        return ""
    return host[4:] if host.lower().startswith("www.") else host


def _element_to_candidate(el: dict) -> dict | None:
    tags = el.get("tags") or {}
    name = (tags.get("name") or "").strip()
    if not name:
        return None
    website = (tags.get("website") or tags.get("contact:website")
               or tags.get("url") or "").strip()
    category = next((tags[k] for k in _CATEGORY_KEYS if tags.get(k)
                     and tags[k] not in ("yes", "no")), "")
    city = (tags.get("addr:city") or tags.get("addr:town")
            or tags.get("addr:village") or "").strip()
    street = " ".join(x for x in (tags.get("addr:housenumber"),
                                  tags.get("addr:street")) if x).strip()
    address = ", ".join(x for x in (street, city,
                                    tags.get("addr:postcode")) if x)
    return {
        "name": name,
        "domain": _domain_from_url(website),
        "website": website,
        "industry": category.replace("_", " ") if category else "",
        "location": city,
        "address": address,
        "source": "openstreetmap",
        "osm": f"{el.get('type', '')}/{el.get('id', '')}",
    }


def _overpass_fetch(query: str, fetch) -> object:
    """Fetch an Overpass query, trying each mirror until one answers."""
    params = urllib.parse.urlencode({"data": query})
    last: Exception | None = None
    for endpoint in OVERPASS_ENDPOINTS:
        try:
            data = fetch(f"{endpoint}?{params}")
            _log(f"overpass via {_host(endpoint)} OK")
            return data
        except ProspectError as e:
            _log(f"overpass via {_host(endpoint)} failed: {e}")
            last = e
    raise last or ProspectError("could not reach the map service")


def discover(keyword: str, place: str, limit: int = 25, *,
             geocoder=None, fetch=None) -> dict:
    """Find company candidates by keyword + place. Returns
    {"candidates": [...], "place_box": [...], "scanned": n}. Does not save."""
    limit = max(1, min(int(limit or 25), 100))
    # Distinct client timeouts per service when none is injected (tests inject a
    # single fetch and it is used for both, unchanged).
    geo_fetch = fetch or (lambda u: _http_get_json(u, timeout=GEOCODE_TIMEOUT, retries=2))
    # Overpass already alternates across mirrors below, so keep per-mirror
    # retries low to bound total latency on a serverless timeout.
    over_fetch = fetch or (lambda u: _http_get_json(u, timeout=OVERPASS_TIMEOUT, retries=1))
    bbox = (geocoder or geocode)(place, fetch=geo_fetch)
    cap = max(50, min(limit * 5, 200))
    query = _overpass_query(bbox, keyword, cap)
    data = _overpass_fetch(query, over_fetch)
    elements = data.get("elements", []) if isinstance(data, dict) else []
    kw = _KW_SANITIZE.sub(" ", (keyword or "").lower()).strip()
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for el in elements:
        cand = _element_to_candidate(el)
        if cand is None:
            continue
        # Extra client-side keyword match (name OR category), defensive.
        if kw and kw not in cand["name"].lower() and kw not in cand["industry"].lower():
            continue
        key = (cand["name"].lower(), cand["domain"].lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(cand)
        if len(out) >= limit:
            break
    return {"candidates": out, "scanned": len(elements),
            "place_box": list(bbox)}
