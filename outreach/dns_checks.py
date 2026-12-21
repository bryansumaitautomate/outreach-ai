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
