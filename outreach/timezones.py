"""Timezone + DST policy for scheduling.

Scheduling used to be naive local wall-clock time with no zone and no
gap/fold rule (simulation-only, labeled "(local)"). This module gives
scheduling an EXPLICIT stored zone (an IANA name such as
``America/New_York``, stored per campaign) and a DEFINED policy for the
two moments a wall clock is not a function of real time:

* **Gap (spring-forward).** A local wall-clock time that never happens —
  e.g. 02:30 on a day the clocks jump 02:00 -> 03:00. Policy: SHIFT
  FORWARD by the length of the gap, landing on the first real instant
  after the transition (02:30 -> 03:30 local).
* **Fold (fall-back).** A local wall-clock time that happens twice —
  e.g. 01:30 on a day the clocks go 02:00 -> 01:00. Policy: choose the
  LATER of the two instants (the second occurrence). For a send that is
  being held until a wall-clock moment, resolving to the later instant is
  the conservative choice.

Everything here is pure and uses only the standard library (``zoneinfo``,
shipped since Python 3.9 with the system tz database). No network, no
third-party packages.

Resolution produces an AWARE UTC datetime. Dispatch then compares two
aware instants, which is DST-safe by construction — unlike the old naive
comparison. Legacy naive ``scheduled_at`` values are NOT rewritten by any
migration (that would be guessing a zone); the scheduler holds them
fail-closed until a human re-schedules, consistent with the rest of the
app's "never guess" stance.
"""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_ZONE = "UTC"


def is_valid_zone(name: str | None) -> bool:
    """True if `name` is a resolvable IANA zone (or 'UTC')."""
    if not name or not isinstance(name, str):
        return False
    try:
        ZoneInfo(name)
        return True
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return False


def get_zone(name: str | None) -> ZoneInfo:
    """Resolve a zone name to a ZoneInfo, falling back to UTC.

    The fallback never silently hides a bad campaign zone: callers that
    accept zones from users validate with is_valid_zone first and reject
    unknown names (HTTP 400). This fallback only protects the dispatch
    path from a row that somehow holds an unresolvable zone.
    """
    try:
        return ZoneInfo(name) if name else ZoneInfo(DEFAULT_ZONE)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return ZoneInfo(DEFAULT_ZONE)


def resolve_local_to_utc(local_naive: datetime, zone: str) -> datetime:
    """Map a NAIVE local wall-clock datetime in `zone` to an aware UTC instant.

    Applies the gap/fold policy documented in this module's docstring.
    `local_naive` must be naive (tzinfo is None); an aware value is a
    programming error and raises ValueError — use normalize_to_utc for
    values that may already carry a zone.
    """
    if local_naive.tzinfo is not None:
        raise ValueError("resolve_local_to_utc expects a naive datetime")
    z = get_zone(zone)
    t0 = local_naive.replace(tzinfo=z, fold=0)
    t1 = local_naive.replace(tzinfo=z, fold=1)
    off0 = t0.utcoffset()
    off1 = t1.utcoffset()
    if off0 == off1:
        # Unambiguous, ordinary local time.
        return t0.astimezone(timezone.utc)
    if off0 > off1:
        # Fold (ambiguous): fold=1 is the second/later occurrence.
        return t1.astimezone(timezone.utc)
    # off0 < off1 -> gap (nonexistent): shift forward past the gap.
    gap = off1 - off0
    shifted = (local_naive + gap).replace(tzinfo=z)
    return shifted.astimezone(timezone.utc)


def normalize_to_utc(value: str, zone: str) -> str:
    """Return an aware UTC ISO-8601 string for a scheduling input.

    `value` is an ISO-8601 datetime. If it is naive, it is read as local
    wall-clock time in `zone` and resolved with the gap/fold policy. If it
    already carries an offset, it is respected and converted to UTC (the
    zone is not second-guessed). Raises ValueError on an unparseable value.
    """
    dt = datetime.fromisoformat(value.strip())
    if dt.tzinfo is None:
        dt = resolve_local_to_utc(dt, zone)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.replace(microsecond=0).isoformat()


def to_zone(aware: datetime, zone: str) -> datetime:
    """Convert an aware datetime to `zone` for wall-clock inspection."""
    return aware.astimezone(get_zone(zone))
