"""Real DNS lookups for email verification and sending-domain health.

Uses dnspython when it is installed (an OPTIONAL dependency, like psycopg and
cryptography). When it is not available, ``available()`` is False and every
caller falls back to its existing no-network behavior — nothing in this module
is required for the app to run or for the test suite to pass.

Everything here is read-only network I/O (DNS queries). It performs NO SMTP
handshake and sends no mail. Results are advisory: a domain that resolves is
not proof an individual mailbox exists, only that mail for the domain has
somewhere to go.
"""
from __future__ import annotations

from dataclasses import dataclass

_DEFAULT_TIMEOUT = 5.0
# Public fallback resolvers, used only when the runtime has no resolver
# configured (some serverless sandboxes ship an empty resolv.conf).
_FALLBACK_NAMESERVERS = ["8.8.8.8", "1.1.1.1"]


class DnsError(Exception):
    """A DNS lookup failed for a reason other than 'no such record'."""


def available() -> bool:
    """True when dnspython can be imported, so real lookups are possible."""
    try:
        import dns.resolver  # noqa: F401
        return True
    except Exception:
        return False


def _resolver(timeout: float):
    import dns.resolver
    r = dns.resolver.Resolver()
    if not r.nameservers:
        r.nameservers = list(_FALLBACK_NAMESERVERS)
    r.timeout = timeout
    r.lifetime = timeout
    return r


def _domain_of(email_or_domain: str) -> str:
    s = (email_or_domain or "").strip().rstrip(".").lower()
    return s.partition("@")[2] if "@" in s else s


def resolve_mx(domain: str, timeout: float = _DEFAULT_TIMEOUT) -> list[tuple[int, str]]:
    """MX hosts sorted by preference as (pref, host). [] when the domain has no
    MX record. Raises DnsError for NXDOMAIN or a lookup failure."""
    import dns.resolver
    import dns.exception
    try:
        ans = _resolver(timeout).resolve(domain, "MX")
        return sorted(
            (int(r.preference), str(r.exchange).rstrip(".").lower()) for r in ans)
    except dns.resolver.NoAnswer:
        return []
    except dns.resolver.NXDOMAIN:
        raise DnsError("domain does not exist")
    except dns.resolver.NoNameservers:
        raise DnsError("no nameservers could be reached")
    except dns.exception.Timeout:
        raise DnsError("DNS lookup timed out")
    except dns.exception.DNSException as e:
        raise DnsError(str(e) or "DNS lookup failed")


def _has_address(domain: str, timeout: float) -> bool:
    """True if the domain has an A/AAAA record (an implicit MX per RFC 5321)."""
    import dns.resolver
    import dns.exception
    for rtype in ("A", "AAAA"):
        try:
            if _resolver(timeout).resolve(domain, rtype):
                return True
        except dns.exception.DNSException:
            continue
    return False


def resolve_txt(name: str, timeout: float = _DEFAULT_TIMEOUT) -> list[str]:
    """TXT strings for a name ([] when none). A missing name counts as no
    record, not an error. Raises DnsError only on a real lookup failure."""
    import dns.resolver
    import dns.exception
    try:
        ans = _resolver(timeout).resolve(name, "TXT")
    except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN):
        return []
    except dns.resolver.NoNameservers:
        raise DnsError("no nameservers could be reached")
    except dns.exception.Timeout:
        raise DnsError("DNS lookup timed out")
    except dns.exception.DNSException as e:
        raise DnsError(str(e) or "DNS lookup failed")
    out = []
    for r in ans:
        try:
            out.append(b"".join(r.strings).decode("utf-8", "replace"))
        except Exception:
            out.append(str(r))
    return out


def check_email(email_or_domain: str, timeout: float = _DEFAULT_TIMEOUT) -> dict:
    """Deliverability of a domain by DNS.

    status: deliverable | undeliverable | unknown
      deliverable   — the domain has MX (or an A/AAAA implicit MX)
      undeliverable — the domain does not exist, or has no MX and no address
      unknown       — dnspython unavailable or the lookup failed/timed out
    """
    domain = _domain_of(email_or_domain)
    if not domain:
        return {"checked": False, "status": "unknown", "reason": "no_domain", "mx": []}
    if not available():
        return {"checked": False, "status": "unknown",
                "reason": "dns_unavailable", "mx": []}
    try:
        mx = resolve_mx(domain, timeout)
    except DnsError as e:
        if "does not exist" in str(e):
            return {"checked": True, "status": "undeliverable",
                    "reason": "nxdomain", "mx": []}
        return {"checked": False, "status": "unknown", "reason": str(e), "mx": []}
    if mx:
        return {"checked": True, "status": "deliverable", "reason": "mx",
                "mx": [h for _, h in mx]}
    try:
        if _has_address(domain, timeout):
            return {"checked": True, "status": "deliverable",
                    "reason": "implicit_mx_a_record", "mx": []}
    except Exception:
        pass
    return {"checked": True, "status": "undeliverable", "reason": "no_mx", "mx": []}


def domain_health(domain: str, timeout: float = _DEFAULT_TIMEOUT) -> dict:
    """Live SPF / DMARC / MX status for a sending domain. Reports what is
    actually published so the guidance templates can be checked against
    reality. DKIM is selector-specific and cannot be enumerated blind."""
    d = _domain_of(domain)
    if not available():
        return {"checked": False, "reason": "dns_unavailable"}
    out: dict = {"checked": True, "domain": d}
    # MX
    try:
        mx = resolve_mx(d, timeout)
        out["mx"] = {"found": bool(mx), "hosts": [h for _, h in mx]}
    except DnsError as e:
        out["mx"] = {"found": False, "error": str(e)}

    # SPF (a TXT at the apex starting v=spf1)
    try:
        txts = resolve_txt(d, timeout)
        spf = next((t for t in txts if t.lower().startswith("v=spf1")), None)
        out["spf"] = {
            "found": spf is not None,
            "value": spf,
            "ok": bool(spf) and ("all" in spf.lower()),
            "note": None if spf else "No SPF record (v=spf1) found at the apex.",
        }
    except DnsError as e:
        out["spf"] = {"found": False, "error": str(e)}

    # DMARC (TXT at _dmarc.<domain> starting v=DMARC1)
    try:
        dtxts = resolve_txt(f"_dmarc.{d}", timeout)
        dmarc = next((t for t in dtxts if t.lower().startswith("v=dmarc1")), None)
        policy = None
        if dmarc:
            for part in dmarc.split(";"):
                part = part.strip()
                if part.lower().startswith("p="):
                    policy = part[2:].strip().lower()
                    break
        out["dmarc"] = {
            "found": dmarc is not None,
            "value": dmarc,
            "policy": policy,
            "note": None if dmarc else "No DMARC record found at _dmarc.",
        }
    except DnsError as e:
        out["dmarc"] = {"found": False, "error": str(e)}

    return out


# --------------------------------------------------------------------------
# DNS-over-HTTPS fallback (stdlib only). dnspython is optional and absent on
# many serverless hosts (e.g. Vercel), so domain VERIFICATION uses DoH when
# dnspython is not importable. Fixed, trusted resolver host (no SSRF surface);
# read-only TXT/MX queries; sends no mail.
# --------------------------------------------------------------------------
_DOH_URL = "https://dns.google/resolve"
_DOH_RTYPE = {"A": 1, "MX": 15, "TXT": 16, "AAAA": 28}


def _doh_answers(name: str, rtype: str, timeout: float) -> list[str]:
    import json
    import urllib.parse
    import urllib.request
    url = _DOH_URL + "?" + urllib.parse.urlencode({"name": name, "type": rtype})
    req = urllib.request.Request(url, headers={
        "accept": "application/dns-json", "user-agent": "outreach-dns/1"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec - fixed host
        data = json.loads(resp.read(1_000_000).decode("utf-8", "replace"))
    want = _DOH_RTYPE.get(rtype)
    return [a.get("data", "") for a in (data.get("Answer") or [])
            if a.get("type") == want]


def _txt_doh(name: str, timeout: float) -> list[str]:
    import re
    out = []
    for a in _doh_answers(name, "TXT", timeout):
        parts = re.findall(r'"([^"]*)"', a)   # DoH returns quoted, possibly split
        out.append("".join(parts) if parts else a.strip().strip('"'))
    return out


def _mx_doh(name: str, timeout: float) -> list[tuple[int, str]]:
    res = []
    for a in _doh_answers(name, "MX", timeout):   # e.g. "10 mail.example.com."
        bits = a.split()
        if len(bits) == 2:
            try:
                res.append((int(bits[0]), bits[1].rstrip(".").lower()))
            except ValueError:
                pass
    return sorted(res)


def verify_domain(domain: str, dkim_selector: str | None = None,
                  timeout: float = _DEFAULT_TIMEOUT) -> dict:
    """Check what is actually published in DNS for a sending domain and judge
    whether it is 'connected'. Uses dnspython if present, else DNS-over-HTTPS
    (stdlib) so it works on hosts without dnspython. Read-only.

    connected = SPF present AND DMARC present (and, when a DKIM selector is
    known, its record present too). DKIM without a selector can't be probed.
    """
    d = _domain_of(domain)
    if not d:
        return {"checked": False, "reason": "no_domain", "connected": False}
    use_dp = available()
    via = "dnspython" if use_dp else "doh"

    def _txt(n):
        return resolve_txt(n, timeout) if use_dp else _txt_doh(n, timeout)

    def _mx(n):
        return resolve_mx(n, timeout) if use_dp else _mx_doh(n, timeout)

    out: dict = {"checked": True, "domain": d, "via": via}
    try:
        mx = _mx(d)
        out["mx"] = {"found": bool(mx), "hosts": [h for _, h in mx]}
    except Exception as e:  # noqa: BLE001 - any lookup failure is advisory
        out["mx"] = {"found": False, "error": str(e)}
    try:
        txts = _txt(d)
        spf = next((t for t in txts if t.lower().startswith("v=spf1")), None)
        out["spf"] = {"found": spf is not None, "value": spf,
                      "note": None if spf else "No SPF (v=spf1) record at the domain root."}
    except Exception as e:  # noqa: BLE001
        out["spf"] = {"found": False, "error": str(e)}
    try:
        dtxts = _txt(f"_dmarc.{d}")
        dmarc = next((t for t in dtxts if t.lower().startswith("v=dmarc1")), None)
        policy = None
        if dmarc:
            for part in dmarc.split(";"):
                part = part.strip()
                if part.lower().startswith("p="):
                    policy = part[2:].strip().lower()
                    break
        out["dmarc"] = {"found": dmarc is not None, "value": dmarc, "policy": policy,
                        "note": None if dmarc else "No DMARC record at _dmarc."}
    except Exception as e:  # noqa: BLE001
        out["dmarc"] = {"found": False, "error": str(e)}

    dkim_sel = (dkim_selector or "").strip().strip(".")
    if dkim_sel:
        try:
            ktxts = _txt(f"{dkim_sel}._domainkey.{d}")
            dkim = next((t for t in ktxts
                         if "v=dkim1" in t.lower() or "p=" in t.lower()), None)
            out["dkim"] = {"found": dkim is not None, "selector": dkim_sel,
                           "value": dkim,
                           "note": None if dkim else "No DKIM TXT at that selector."}
        except Exception as e:  # noqa: BLE001
            out["dkim"] = {"found": False, "selector": dkim_sel, "error": str(e)}

    spf_ok = bool(out.get("spf", {}).get("found"))
    dmarc_ok = bool(out.get("dmarc", {}).get("found"))
    dkim_ok = (not dkim_sel) or bool(out.get("dkim", {}).get("found"))
    out["connected"] = spf_ok and dmarc_ok and dkim_ok
    return out
