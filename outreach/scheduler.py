"""Sending safeguards — the safety core of the app.

IMPORTANT: this module does NOT send email. It *simulates* dispatch so the
workflow (approve -> schedule -> "send") can be exercised end-to-end with
synthetic data. Every function here is pure and unit-tested.

Safeguards implemented:
  * Approval-by-default: only messages in status 'approved' are eligible.
  * Suppression: a match on the contact's email OR its domain blocks the send.
  * Quiet hours: no sends inside the campaign's quiet window (wall clock
    in the campaign's stored zone; see timezones.py).
  * Daily limit: at most `daily_limit` sends per campaign per calendar day.
  * Bounce safeguard: a bounced address is added to suppression and its
    pending messages are stopped (handled in models.record_bounce).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta


def _parse_hhmm(value: str) -> time:
    hh, _, mm = value.partition(":")
    return time(int(hh), int(mm or 0))


def clock12(value: str) -> str:
    """"20:30" -> "8:30 PM", for text people read. Anything else is unchanged."""
    try:
        t = _parse_hhmm(value)
    except (ValueError, AttributeError):
        return str(value or "")
    return f"{t.hour % 12 or 12}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


def is_within_quiet_hours(dt: datetime, quiet_start: str, quiet_end: str,
                          tz: str | None = None) -> bool:
    """Return True if `dt`'s wall-clock time is inside the quiet window.

    The window wraps midnight when start > end (e.g. 20:00..08:00 means
    "quiet all evening and overnight until 8am").

    Quiet hours are wall-clock in the campaign's zone. When `tz` is given
    and `dt` is aware, `dt` is first converted to that zone so the window
    is judged in local terms (DST-correct, because the conversion handles
    the offset in force at that instant). With `tz` omitted the check uses
    `dt` as-is — the original, zone-free behavior.
    """
    if tz and dt.tzinfo is not None:
        from . import timezones
        dt = timezones.to_zone(dt, tz)
    start = _parse_hhmm(quiet_start)
    end = _parse_hhmm(quiet_end)
    now = dt.time()
    if start == end:
        return False  # zero-length window => never quiet
    if start < end:
        # Same-day window, e.g. 01:00..06:00
        return start <= now < end
    # Wrapping window, e.g. 20:00..08:00
    return now >= start or now < end


def next_send_time(dt: datetime, quiet_start: str, quiet_end: str) -> datetime:
    """Earliest time at/after `dt` that is outside quiet hours."""
    if not is_within_quiet_hours(dt, quiet_start, quiet_end):
        return dt
    end = _parse_hhmm(quiet_end)
    candidate = dt.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)
    if candidate <= dt:
        candidate += timedelta(days=1)
    return candidate


def domain_of(email: str | None) -> str:
    return (email or "").strip().lower().partition("@")[2]


def is_suppressed(email: str | None, suppressed_emails: set[str],
                  suppressed_domains: set[str]) -> bool:
    e = (email or "").strip().lower()
    if not e:
        return True  # no address => cannot send
    if e in suppressed_emails:
        return True
    return domain_of(e) in suppressed_domains


@dataclass
class SendDecision:
    message_id: int
    sendable: bool
    reason: str  # "ok" or why it was held


def _due(sched_value, now: datetime):
    """Evaluate a scheduled_at value against `now`.

    Convention: scheduled_at values are NAIVE LOCAL wall-clock times — the
    same convention the UI labels "(local)" and schedule_message writes
    (datetime.now().isoformat()). This is a SIMULATION-ONLY convention: it
    does not resolve DST gaps/folds or timezone changes. Returns:

      True   due
      False  in the future
      None   missing, non-string, malformed, or naive/aware MISMATCH —
             held (fail-closed). The application never guesses a timezone:
             attaching one to a naive value could mark a draft due early
             across zone/DST changes. Two aware values compare absolutely
             (DST-safe by construction); two naive values compare as
             written under the local convention.
    """
    if not sched_value or not isinstance(sched_value, str):
        return None
    try:
        when = datetime.fromisoformat(sched_value.strip())
    except ValueError:
        return None
    if (when.tzinfo is None) != (now.tzinfo is None):
        return None   # mixed naive/aware: refuse to guess
    try:
        return when <= now
    except (TypeError, ValueError, OverflowError):
        return None


def _has_evidence(value) -> bool:
    """Approval evidence counts only if present and non-blank. Empty or
    whitespace-only strings (bad legacy writes) count as MISSING."""
    return bool(value) and isinstance(value, str) and bool(value.strip())


def evaluate(messages, *, now, quiet_start, quiet_end, daily_limit,
             already_sent_today, suppressed_emails, suppressed_domains,
             tz=None, max_send=None):
    """Decide which approved messages may be 'sent' right now.

    `messages` is an iterable of dicts with keys: id, status, email,
    scheduled_at (ISO str or None), and approved_at (approval evidence).

    Dispatch eligibility REQUIRES non-blank approval evidence, and
    scheduled_at is consulted ONLY for status 'scheduled':

    * status 'approved'  -> eligible iff approved_at is set. scheduled_at is
      IGNORED for approved rows: scheduling is its own status, so an
      approved draft is always due for the next (simulated) dispatch pass.
    * status 'scheduled' -> eligible iff approved_at is set AND scheduled_at
      is present, parseable, comparable, and due. Missing, malformed, or
      naive/aware-mismatched times are HELD ('schedule_invalid') — never
      treated as immediate.
    * anything else, or any evidence-less row (legacy, null, blank or
      whitespace evidence included) -> held ('not_approved').

    `tz` (an IANA zone name) is the campaign's scheduling zone. It is used
    only to judge quiet hours in local terms when `now` is aware; dispatch
    eligibility by schedule time compares absolute instants. Schedules are
    resolved to aware UTC at write time (models.schedule_message via
    timezones.py), so two aware instants are compared here — DST-safe.
    Legacy naive `scheduled_at` values predate the stored zone; they are
    held fail-closed (schedule_invalid), never guessed a zone.

    NOTE: this module simulates dispatch locally. It is NOT a real send
    scheduler. See docs/ROADMAP.md for the remaining work before real
    dispatch.

    Returns a list of SendDecision in input order. Honors remaining daily
    capacity (daily_limit - already_sent_today).

    `max_send` (optional) is an extra ceiling on how many messages this ONE
    pass may send, applied on top of the daily limit. It is how bulk sending is
    paced: the worker passes a per-pass batch size and the sender account's
    remaining daily budget, so a large campaign drips across passes and never
    pushes a mailbox past its provider limit. Overflow is held
    ('rate_capped') — recoverable: the next pass continues from where this
    one stopped. None means no extra ceiling (daily limit only).
    """
    decisions: list[SendDecision] = []
    remaining = max(0, daily_limit - already_sent_today)
    # Separate budget for this pass's pacing cap, so overflow reads as
    # 'rate_capped' (paced, resumes next pass) rather than 'daily_limit_reached'.
    batch_remaining = max(0, int(max_send)) if max_send is not None else None
    quiet = is_within_quiet_hours(now, quiet_start, quiet_end, tz)

    for m in messages:
        mid = m["id"]
        status = m.get("status")
        evidence = _has_evidence(m.get("approved_at"))
        if status not in ("approved", "scheduled") or not evidence:
            decisions.append(SendDecision(mid, False, "not_approved"))
            continue
        if status == "scheduled":
            due = _due(m.get("scheduled_at"), now)
            if due is None:
                decisions.append(SendDecision(mid, False, "schedule_invalid"))
                continue
            if not due:
                decisions.append(SendDecision(mid, False, "scheduled_future"))
                continue
        if is_suppressed(m.get("email"), suppressed_emails, suppressed_domains):
            decisions.append(SendDecision(mid, False, "suppressed"))
            continue
        if quiet:
            decisions.append(SendDecision(mid, False, "quiet_hours"))
            continue
        if remaining <= 0:
            decisions.append(SendDecision(mid, False, "daily_limit_reached"))
            continue
        if batch_remaining is not None and batch_remaining <= 0:
            decisions.append(SendDecision(mid, False, "rate_capped"))
            continue
        remaining -= 1
        if batch_remaining is not None:
            batch_remaining -= 1
        decisions.append(SendDecision(mid, True, "ok"))

    return decisions
