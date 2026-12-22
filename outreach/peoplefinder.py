"""People enrichment via a third-party data provider — bring-your-own-key.

Separate from enrich.py (which only reads a company's OWN public website). This
module calls an external data provider the MEMBER pays for with their own API
key (the same BYOK model as AI drafting): plaintext lives only in the encrypted
`secrets` store, and the `enrich_keys` table keeps a reference + provider + a
last-4 hint. No member identity is ever sent to the provider — only the company
domain and the key.

First provider: Hunter.io (free tier available; clean domain->people API).
Others can be added to _PROVIDERS. Results are SUGGESTIONS only — they flow into
the same review-before-save path as website enrichment; nothing is saved or
emailed here.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

from . import config, models, secrets
from . import db as dbmod

_REF_PREFIX = "enrich"
_TIMEOUT = 20

# provider: (label, api_host, key_url)
_PROVIDERS = {
    "hunter": ("Hunter.io", "api.hunter.io",
               "https://hunter.io/api-keys"),
    "apollo": ("Apollo.io", "api.apollo.io",
               "https://developer.apollo.io/keys/"),
}
DEFAULT_PROVIDER = "hunter"


class ProviderError(RuntimeError):
    """A lookup could not be completed. Shown to the user; nothing is saved."""


def _norm_provider(provider: str | None) -> str:
    p = (provider or DEFAULT_PROVIDER).strip().lower()
    return p if p in _PROVIDERS else DEFAULT_PROVIDER


# -- Per-member key storage (mirrors drafter.set_key / clear_key / status) ---

def set_key(conn, owner: str, plaintext: str, provider: str | None = None) -> None:
    if not owner:
        raise ProviderError("sign in to save an API key")
    if not secrets.available():
        raise ProviderError("credential encryption is not configured on the "
                            "server (OUTREACH_CRED_KEY) — keys can't be stored")
    provider = _norm_provider(provider)
    plaintext = (plaintext or "").strip()
    row = conn.execute("SELECT secret_ref,hint FROM enrich_keys WHERE owner_email=?",
                       (owner,)).fetchone()
    if plaintext:
        if len(plaintext) < 12:
            raise ProviderError("that does not look like an API key")
        ref = (row["secret_ref"] if row else None) or secrets.new_ref(_REF_PREFIX)
        secrets.put(conn, ref, plaintext)
        hint = plaintext[-4:]
    else:
        # Blank key: allowed only to change provider on an existing key.
        if not row:
            raise ProviderError("enter your API key")
        ref, hint = row["secret_ref"], row["hint"]
    now = models._now_iso()
    conn.execute(
        "INSERT INTO enrich_keys (owner_email,secret_ref,provider,hint,"
        "created_at,updated_at) VALUES (?,?,?,?,?,?) "
        "ON CONFLICT(owner_email) DO UPDATE SET secret_ref=excluded.secret_ref,"
        " provider=excluded.provider, hint=excluded.hint, "
        "updated_at=excluded.updated_at "
        "RETURNING owner_email",
        (owner, ref, provider, hint, now, now))
    dbmod.safe_commit(conn)


def clear_key(conn, owner: str) -> None:
    if not owner:
        return
    row = conn.execute("SELECT secret_ref FROM enrich_keys WHERE owner_email=?",
                       (owner,)).fetchone()
    if row:
        secrets.delete(conn, row["secret_ref"])
    conn.execute("DELETE FROM enrich_keys WHERE owner_email=?", (owner,))
    dbmod.safe_commit(conn)


def _provider_meta():
    return {p: {"label": spec[0], "key_url": spec[2]}
            for p, spec in _PROVIDERS.items()}


def key_status(conn, owner: str | None) -> dict:
    """Display-safe status — never the plaintext."""
    row = (conn.execute("SELECT provider,hint,updated_at FROM enrich_keys "
                        "WHERE owner_email=?", (owner,)).fetchone()
           if owner else None)
    base = {"available": secrets.available(),
            "providers": list(_PROVIDERS), "provider_meta": _provider_meta(),
            "default_provider": DEFAULT_PROVIDER}
    if not row:
        return {"configured": False, "provider": DEFAULT_PROVIDER, **base}
    return {"configured": True, "provider": _norm_provider(row["provider"]),
            "hint": row["hint"], "updated_at": row["updated_at"], **base}


def _key_and_provider(conn, owner: str | None):
    row = (conn.execute("SELECT secret_ref,provider FROM enrich_keys "
                        "WHERE owner_email=?", (owner,)).fetchone()
           if owner else None)
    if not row:
        return None, DEFAULT_PROVIDER
    return secrets.get(conn, row["secret_ref"]), _norm_provider(row["provider"])


def is_enabled(conn, owner: str | None) -> bool:
    if not owner or not secrets.available():
        return False
    return conn.execute("SELECT 1 FROM enrich_keys WHERE owner_email=?",
                        (owner,)).fetchone() is not None


# -- Provider lookups --------------------------------------------------------

def _http_get_json(url: str) -> tuple[int, dict]:
    req = urllib.request.Request(url, headers={"User-Agent": "outreach-ai",
                                               "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:  # 4xx/5xx carry a JSON error body
        try:
            return e.code, json.loads(e.read().decode("utf-8", "replace"))
        except Exception:
            return e.code, {}
    except Exception as e:  # network / timeout / malformed
        raise ProviderError(f"could not reach the enrichment provider: {e}")


def _http_post_json(url: str, payload: dict, headers: dict) -> tuple[int, dict]:
    body = json.dumps(payload).encode("utf-8")
    h = {"User-Agent": "outreach-ai", "Accept": "application/json",
         "Content-Type": "application/json"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=body, headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8", "replace"))
        except Exception:
            return e.code, {}
    except Exception as e:
        raise ProviderError(f"could not reach the enrichment provider: {e}")


def _hunter_domain_search(domain: str, api_key: str, limit: int) -> list[dict]:
    """Hunter.io domain-search -> normalized people suggestions.
    Only the domain + key leave this app; never a member's identity."""
    q = urllib.parse.urlencode({"domain": domain, "limit": max(1, min(limit, 20)),
                                "api_key": api_key})
    status, data = _http_get_json(f"https://api.hunter.io/v2/domain-search?{q}")
    if status == 401:
        raise ProviderError("the enrichment provider rejected the API key")
    if status == 429:
        raise ProviderError("enrichment rate limit or quota reached on your key")
    if status >= 400:
        errs = data.get("errors") or []
        msg = (errs[0].get("details") if errs and isinstance(errs[0], dict)
               else None) or f"provider error (HTTP {status})"
        raise ProviderError(str(msg)[:200])
    people = []
    for e in ((data.get("data") or {}).get("emails") or []):
        if not isinstance(e, dict):
            continue
        people.append({
            "first_name": (e.get("first_name") or "").strip(),
            "last_name": (e.get("last_name") or "").strip(),
            "title": (e.get("position") or "").strip(),
            "email": (e.get("value") or "").strip(),
            "confidence": e.get("confidence"),
            "source": "Hunter.io",
        })
    return people


def _apollo_domain_search(domain: str, api_key: str, limit: int) -> list[dict]:
    """Apollo.io People Search -> normalized suggestions. Header-auth POST.

    Only the company domain + key leave this app. Apollo may return masked
    emails (e.g. 'email_not_unlocked@domain.com') on plans without unlock
    credits; those still provide names/titles for the review-before-save flow,
    and we drop the placeholder email so nothing bogus is saved."""
    payload = {"q_organization_domains_list": [domain],
               "page": 1, "per_page": max(1, min(limit, 25))}
    status, data = _http_post_json("https://api.apollo.io/api/v1/mixed_people/search",
                                   payload, {"X-Api-Key": api_key})
    if status in (401, 403):
        raise ProviderError("the enrichment provider rejected the API key")
    if status == 429:
        raise ProviderError("enrichment rate limit or quota reached on your key")
    if status >= 400:
        msg = (data.get("error") or data.get("message")
               or f"provider error (HTTP {status})")
        raise ProviderError(str(msg)[:200])
    people = []
    for e in (data.get("people") or []):
        if not isinstance(e, dict):
            continue
        email = (e.get("email") or "").strip()
        if "email_not_unlocked" in email.lower() or email.lower() == "null":
            email = ""
        people.append({
            "first_name": (e.get("first_name") or "").strip(),
            "last_name": (e.get("last_name") or "").strip(),
            "title": (e.get("title") or "").strip(),
            "email": email,
            "source": "Apollo.io",
        })
    return people


def _search(provider: str, domain: str, api_key: str, limit: int) -> list[dict]:
    if provider == "hunter":
        return _hunter_domain_search(domain, api_key, limit)
    if provider == "apollo":
        return _apollo_domain_search(domain, api_key, limit)
    raise ProviderError(f"unknown enrichment provider: {provider}")


def find_for_company(conn, company_id: int, *, limit: int = 10,
                     search_fn=None) -> dict:
    """Return provider SUGGESTIONS for a company's domain (nothing saved).

    No-op (configured False, empty suggestions) when the acting member has no
    key. `search_fn(provider, domain, api_key, limit)` is injectable for tests.
    """
    from . import enrich
    owner = models.current_actor()
    api_key, provider = _key_and_provider(conn, owner)
    if not api_key:
        return {"configured": False, "provider": provider, "suggestions": []}
    company = models.get_company(conn, company_id)
    if not company:
        raise KeyError(company_id)
    site = company.get("website") or company.get("domain") or ""
    domain = enrich._host_of(site).lstrip("www.") if site else ""
    if not domain:
        raise ProviderError("this company has no domain to look up")
    people = (search_fn or _search)(provider, domain, api_key, limit)
    out = []
    seen = set()
    for p in people:
        email = (p.get("email") or "").strip().lower()
        if email and email in seen:
            continue
        if email:
            seen.add(email)
        if not (p.get("first_name") or email):
            continue
        p["existing"] = enrich._contact_exists(conn, company_id, p)
        out.append(p)
    return {"configured": True, "provider": provider,
            "provider_label": _PROVIDERS[provider][0], "suggestions": out}
