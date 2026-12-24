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
# Several Overpass servers, tried in order. Every one must cover the WHOLE world:
# a regional server answers "no results" for everywhere else, which looks like
# success and stops the fallback (overpass.osm.ch, Switzerland only, did that).
# overpass-api.de picks one of two machines (z, lz4) at random, so when one is
# down half the searches fail. Naming both lets the other one take over.
OVERPASS_ENDPOINTS = (
    "https://z.overpass-api.de/api/interpreter",
    "https://lz4.overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
)
# These servers refuse connections for a few seconds at a time. When all of them
# fail, wait this long and try the two main ones again.
OVERPASS_PAUSES = (4.0, 8.0)
OVERPASS_URL = OVERPASS_ENDPOINTS[0]  # kept for reference/back-compat
# Generic UA (required by Nominatim/Overpass policy); no personal/account info.
USER_AGENT = "OutreachAI-Prospect/0.1 (OpenStreetMap company discovery)"
DEFAULT_TIMEOUT = 18.0
# Geocoding is quick; give it a short leash. Overpass can be slow, so its CLIENT
# read timeout must be LONGER than the server-side [timeout:N] in the query
# below — otherwise the socket aborts ("read operation timed out") before
# Overpass can return, and the next mirror is tried for nothing.
GEOCODE_TIMEOUT = 12.0
OVERPASS_SERVER_TIMEOUT = 10   # seconds Overpass itself will spend, server-side
OVERPASS_TIMEOUT = OVERPASS_SERVER_TIMEOUT + 3.0    # answers take 1-6 s; a longer wait is a hang
OVERPASS_BUDGET = 40.0         # start no new server after this many seconds
MAX_BYTES = 4_000_000
# Business POI categories we treat as "companies" (OSM tag keys).
_CATEGORY_KEYS = ("office", "shop", "craft", "company")
# With a keyword, also look where dentists, restaurants, gyms and hotels are
# filed. Not without one: these also hold benches, parking and toilets.
_KEYWORD_KEYS = _CATEGORY_KEYS + ("amenity", "healthcare", "leisure", "tourism")
# Everyday words whose map category is spelled differently.
_SYNONYMS = {
    "law firm": "lawyer|notary", "attorney": "lawyer", "real estate": "estate_agent",
    "realtor": "estate_agent", "marketing": "marketing|advertising_agency",
    "marketing agency": "marketing|advertising_agency",
    "real estate agency": "estate_agent", "advertising": "advertising_agency",
    "software": "it|software", "it company": "it", "accounting": "accountant|tax_advisor",
    "gym": "fitness_centre", "fitness": "fitness_centre", "salon": "hairdresser|beauty",
    "barber": "hairdresser", "dental": "dentist", "dental clinic": "dentist",
    "coffee shop": "cafe|coffee", "clinic": "clinic|doctors", "doctor": "doctors",
    "construction": "construction_company|builder",
}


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


PLACES_TIMEOUT = 6.0


def _photon_places(data, *, names: bool = True) -> list[dict]:
    """`names=False` leaves out what stands there (a shop) when a street is known."""
    out, seen = [], set()
    for f in (data.get("features") if isinstance(data, dict) else None) or []:
        p = f.get("properties") or {}
        street = " ".join(str(x) for x in (p.get("housenumber"), p.get("street")) if x)
        parts = [p.get("name") if names or not street else "", street, p.get("district") if not p.get("city") else "",
                 p.get("city"), p.get("state"), p.get("country")]
        label = ", ".join(dict.fromkeys(str(x) for x in parts if x))
        try:
            lon, lat = (round(float(x), 6) for x in f["geometry"]["coordinates"][:2])
        except (KeyError, TypeError, ValueError):
            continue
        if label and label not in seen:
            seen.add(label)
            out.append({"label": label[:200], "lat": lat, "lon": lon})
    return out


def find_places(text: str, *, full: bool = False, fetch=None) -> dict:
    """Places matching what someone typed: {places, approximate}.

    Suggestions while typing use Photon only; Nominatim's rules forbid
    autocomplete. A whole address (`full`) tries Nominatim first, which is better
    at street numbers. When neither knows it, the leading parts (unit, building)
    are dropped and the result is marked approximate."""
    fetch = fetch or (lambda u: _http_get_json(u, timeout=PLACES_TIMEOUT, retries=0))
    photon = lambda t, n: _photon_places(fetch(
        f"{PHOTON_URL}?{urllib.parse.urlencode({'q': t, 'limit': n})}"))
    if not full:
        return {"places": photon(text, 5), "approximate": False}
    failed = answered = None
    try:
        q = urllib.parse.urlencode({"q": text, "format": "jsonv2", "limit": "1"})
        data = fetch(f"{NOMINATIM_URL}?{q}")
        answered = True
        if isinstance(data, list) and data:
            return {"places": [{"label": str(data[0]["display_name"])[:200],
                                "lat": round(float(data[0]["lat"]), 6),
                                "lon": round(float(data[0]["lon"]), 6)}], "approximate": False}
    except (ProspectError, KeyError, TypeError, ValueError) as e:
        failed = e
    parts = [p.strip() for p in text.split(",") if p.strip()]
    for skip in range(min(3, len(parts))):
        try:
            # Photon returns its nearest guess, so its answer is never exact.
            hits = photon(", ".join(parts[skip:]), 1)
        except ProspectError as e:
            failed = e
            break
        answered = True
        if hits:
            return {"places": hits, "approximate": True}
    if not answered:
        raise ProspectError(str(failed))
    return {"places": [], "approximate": False}


def _same_name(a: str, b: str) -> bool:
    words = lambda s: [w for w in re.split(r"[^\w]+", (s or "").casefold())
                       if w and w not in ("inc", "llc", "ltd", "corp", "co", "the")]
    return bool(words(a)) and words(a) == words(b)


def find_company(name: str, *, fetch=None) -> list[dict]:
    """Map listings with this company's name. Never a merely similar one: a
    wrong address is worse than none."""
    fetch = fetch or (lambda u: _http_get_json(u, timeout=PLACES_TIMEOUT, retries=0))
    data = fetch(f"{PHOTON_URL}?{urllib.parse.urlencode({'q': name, 'limit': 10})}")
    feats = [f for f in (data.get("features") if isinstance(data, dict) else None) or []
             if _same_name((f.get("properties") or {}).get("name", ""), name)
             # a business, not a town, street or river that shares the name
             and (f.get("properties") or {}).get("osm_key") in
             (*_KEYWORD_KEYS, "building", "industrial")]
    return _photon_places({"features": feats}, names=False)[:3]


def place_at(lat: float, lon: float, *, fetch=None) -> dict | None:
    fetch = fetch or (lambda u: _http_get_json(u, timeout=PLACES_TIMEOUT, retries=0))
    hits = _photon_places(fetch("https://photon.komoot.io/reverse?"
                                + urllib.parse.urlencode({"lat": lat, "lon": lon})), names=False)
    return hits[0] if hits else None


_KW_SANITIZE = re.compile(r"[^a-z0-9 ]+")


def _keyword(keyword: str) -> tuple[str, str]:
    """(name to look for, category pattern). Both are limited to safe
    characters before they go into the query."""
    kw = " ".join(_KW_SANITIZE.sub(" ", (keyword or "").lower()).split())
    if not kw:
        return "", ""
    typed = kw                              # some categories are plural: "clothes"
    if len(kw) > 4 and kw.endswith("ies"):
        kw = kw[:-3] + "y"                  # "agencies" -> "agency"
    elif re.search(r"(ch|sh|ss|x)es$", kw):
        kw = kw[:-2]                        # "churches" -> "church"
    elif len(kw) > 3 and kw.endswith("s") and not kw.endswith("ss"):
        kw = kw[:-1]                        # "dentists" -> "dentist"
    values = _SYNONYMS.get(kw) or "|".join(
        dict.fromkeys(w.replace(" ", "_") for w in (kw, typed)))
    return kw, f"^({values})$"


def _overpass_query(bbox: tuple[float, float, float, float], keyword: str,
                    cap: int) -> str:
    south, west, north, east = bbox
    b = f"{south:.6f},{west:.6f},{north:.6f},{east:.6f}"  # floats only: safe
    kw, values = _keyword(keyword)
    if kw:
        parts = [f'nwr["{k}"~"{values}"]["name"]({b});' for k in _KEYWORD_KEYS]
        parts += [f'nwr["name"~"{kw}",i]["{k}"]({b});' for k in _KEYWORD_KEYS]
    else:
        parts = [f'nwr["name"]["{k}"]({b});' for k in _CATEGORY_KEYS]
    return (f"[out:json][timeout:{OVERPASS_SERVER_TIMEOUT}];\n(\n  "
            + "\n  ".join(parts) + f"\n);\nout center {int(cap)};")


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
    category = next((tags[k] for k in _KEYWORD_KEYS if tags.get(k)
                     and tags[k] not in ("yes", "no")), "")
    city = (tags.get("addr:city") or tags.get("addr:town")
            or tags.get("addr:village") or "").strip()
    street = " ".join(x for x in (tags.get("addr:housenumber"),
                                  tags.get("addr:street")) if x).strip()
    address = ", ".join(x for x in (street, city,
                                    tags.get("addr:postcode")) if x)
    at = el if "lat" in el else el.get("center") or {}
    return {
        "name": name,
        "lat": at.get("lat"),
        "lon": at.get("lon"),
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
    deadline = time.monotonic() + OVERPASS_BUDGET
    attempts = [(0.0, e) for e in OVERPASS_ENDPOINTS]
    for pause in OVERPASS_PAUSES:
        attempts += [(pause, OVERPASS_ENDPOINTS[0]), (0.0, OVERPASS_ENDPOINTS[1])]
    for pause, endpoint in attempts:
        if time.monotonic() + pause > deadline:
            break
        if pause:
            time.sleep(pause)
        try:
            data = fetch(f"{endpoint}?{params}")
            # A server that ran out of time or memory still answers 200, with
            # nothing in it and the reason in "remark".
            if (isinstance(data, dict) and not data.get("elements")
                    and "error" in str(data.get("remark", ""))):
                raise ProspectError(_TIMEOUT_MSG)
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
    # _overpass_fetch moves between mirrors itself; retrying a stuck one here
    # would only use up the time.
    over_fetch = fetch or (lambda u: _http_get_json(u, timeout=OVERPASS_TIMEOUT, retries=0))
    bbox = (geocoder or geocode)(place, fetch=geo_fetch)
    cap = max(50, min(limit * 5, 200))
    query = _overpass_query(bbox, keyword, cap)
    data = _overpass_fetch(query, over_fetch)
    elements = data.get("elements", []) if isinstance(data, dict) else []
    kw, values = _keyword(keyword)
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for el in elements:
        cand = _element_to_candidate(el)
        if cand is None:
            continue
        # Extra client-side keyword match (name OR category), defensive.
        if kw and kw not in cand["name"].lower() and not any(
                re.search(values, str((el.get("tags") or {}).get(k, "")))
                for k in _KEYWORD_KEYS):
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
