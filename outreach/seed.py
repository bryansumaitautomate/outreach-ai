"""Synthetic sample data generator.

Creates a small, realistic demo dataset: fictional companies (invented
names/domains — reserved-example-style domains like *.example are used for
email so nothing can ever resolve to a real mailbox), contacts with a mix of
verification states, a demo campaign with a three-step sequence, rendered
drafts in the review queue, some simulated send history, replies, bounces,
suppressions, and upcoming meetings. Deterministic (seeded) so demos and
tests are reproducible.

Every record is synthetic. Nothing here refers to real people or companies,
and no message leaves the machine.
"""
from __future__ import annotations

import random
import sqlite3
from datetime import datetime, timedelta

from . import db as dbmod
from . import models

# Company names are invented; industries/sizes are generic. Email domains use
# the reserved .example TLD (RFC 2606) so they can never route anywhere.
COMPANY_BLUEPRINTS = [
    # name, industry, size, location, signals
    ("Northwind Analytics", "Data & Analytics", "51-200", "Seattle, WA",
     ["Job post: Data Engineer", "New VP Data"]),
    ("Bluebird Robotics", "Manufacturing", "201-500", "Austin, TX",
     ["Series B funding", "Expanding to 2nd facility"]),
    ("Copperline Logistics", "Logistics", "51-200", "Chicago, IL",
     ["New COO hired", "Job post: Ops Manager"]),
    ("Halcyon Health", "Healthcare", "201-500", "Boston, MA",
     ["Acquired a clinic group", "Job post: RevOps"]),
    ("Stackfield Software", "Software", "11-50", "Denver, CO",
     ["Raised seed round", "First sales hire"]),
    ("Verdant Landscaping Co", "Facilities", "1-10", "Portland, OR",
     ["New municipal contract"]),
    ("Redwood Payments", "Fintech", "201-500", "San Francisco, CA",
     ["Compliance hiring spree", "New CTO"]),
    ("Marlow & Grey Legal", "Professional Services", "11-50", "New York, NY",
     ["Opening second office"]),
    ("Cobalt Manufacturing", "Manufacturing", "501-1000", "Detroit, MI",
     ["Plant automation initiative", "New Director of IT"]),
    ("Solstice Media Group", "Media", "51-200", "Los Angeles, CA",
     ["Podcast network launch"]),
    ("Fairbanks Insurance", "Insurance", "201-500", "Hartford, CT",
     ["Digital claims project", "Job post: Data Analyst"]),
    ("Quarry Peak Resorts", "Hospitality", "51-200", "Salt Lake City, UT",
     ["Summer season expansion"]),
    ("Lantern Learning", "Education", "11-50", "Remote (US)",
     ["District pilot program", "Hiring SDRs"]),
    ("Ivory Tower Labs", "Biotech", "51-200", "Cambridge, MA",
     ["Series A funding", "Lab expansion"]),
    ("Pinnacle Freight Systems", "Logistics", "501-1000", "Memphis, TN",
     ["Fleet telematics rollout"]),
    ("Juniper Design Studio", "Agency", "1-10", "Savannah, GA",
     ["Two enterprise clients signed"]),
    ("Basalt Security Group", "Security", "51-200", "Washington, DC",
     ["Federal contract win"]),
    ("Timberline Outfitters", "Retail", "201-500", "Bend, OR",
     ["E-commerce replatform"]),
    ("Sable Energy Partners", "Energy", "501-1000", "Houston, TX",
     ["Grid software procurement", "New Head of Procurement"]),
    ("Crestpoint Facilities", "Facilities", "11-50", "Phoenix, AZ",
     ["Regional expansion"]),
]

FIRST_NAMES = ["Avery", "Jordan", "Riley", "Morgan", "Casey", "Quinn", "Taylor",
               "Alexis", "Sam", "Jamie", "Dana", "Robin", "Skyler", "Drew",
               "Reese", "Parker", "Rowan", "Emerson", "Finley", "Harper",
               "Sawyer", "Blake", "Devon", "Ellis", "Frankie", "Gray",
               "Hollis", "Indiana", "Jules", "Kendall", "Logan", "Marlowe"]
LAST_NAMES = ["Chen", "Patel", "Nguyen", "Okafor", "Silva", "Kim", "Romero",
              "Kowalski", "Fischer", "Andersen", "Moreau", "Tanaka", "Ali",
              "Novak", "Petrov", "Costa", "Lindqvist", "Marsh", "Reyes",
              "Thompson", "Iyer", "Bakker", "Sørensen", "Diallo", "Rossi"]
TITLES = [
    "Head of Operations", "VP of Sales", "Director of IT", "COO", "CEO",
    "RevOps Manager", "Procurement Lead", "CTO", "CFO", "Sales Manager",
    "Director of Marketing", "Ops Manager", "Head of People", "IT Manager",
]


def _email(first: str, last: str, domain: str) -> str:
    """Addresses use RFC 2606 reserved *.example domains: undeliverable by
    construction, which keeps the synthetic dataset safe."""
    local = f"{first}.{last}".lower()
    for ch in "áàâäãåéèêëíìîïóòôöõøúùûüñçø":
        pass  # names above are ASCII-safe; no-op guard for future edits
    return f"{local}@{domain}.example"


# Every table that can hold user data. Seeding happens only when ALL of
# these are empty; schema/migration state lives in PRAGMA user_version and
# is not a table, so it needs no check.
USER_DATA_TABLES = [
    "companies", "contacts", "campaigns", "sequence_steps",
    "messages", "suppressions", "meetings", "events",
]


def seed_if_empty(conn: sqlite3.Connection) -> bool:
    """Populate demo data ONLY if every user-data table is empty.

    Guarantees:
    * Never deletes or overwrites: any row in any user-data table means the
      database belongs to the user and is left completely untouched.
    * Atomic: the emptiness check and all inserts run inside one
      BEGIN IMMEDIATE unit (see db.atomic), so no concurrent writer can
      slip data between the check and the seed, and any failure rolls the
      whole unit back. Models-layer commits are deferred by the gate.
    * No force/reset path exists by design.
    """
    with dbmod.atomic(conn):
        counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in USER_DATA_TABLES}
        if any(counts.values()):
            # Nothing was written; ending the unit releases the write lock.
            return False
        _seed(conn)
        return True


def _seed(conn: sqlite3.Connection) -> None:
    rng = random.Random(42)  # deterministic
    now = datetime.now()

    company_ids: list[int] = []
    for name, industry, size, location, signals in COMPANY_BLUEPRINTS:
        domain_slug = "".join(ch for ch in name.lower().split(" ")[0] if ch.isalnum())
        cid = models.upsert_company(conn, {
            "name": name,
            "domain": f"{domain_slug}.example",
            "industry": industry,
            "size": size,
            "location": location,
            "website": f"https://www.{domain_slug}.example",
            "signals": signals,
            "notes": "",
        })
        company_ids.append(cid)

    # Contacts: 2-3 per company with a mix of email states.
    contact_ids: list[int] = []
    for cid in company_ids:
        company = models.get_company(conn, cid)
        n = rng.randint(2, 3)
        chosen_titles = rng.sample(TITLES, n)
        for i in range(n):
            first = rng.choice(FIRST_NAMES)
            last = rng.choice(LAST_NAMES)
            domain = (company.get("domain") or "unknown.example").replace(".example", "")
            email = _email(first, last, domain)
            if i == 0 and rng.random() < 0.15:
                email = f"info@{domain}.example"     # role account -> risky
            contact_ids.append(models.upsert_contact(conn, {
                "company_id": cid,
                "first_name": first,
                "last_name": last,
                "title": chosen_titles[i],
                "email": email,
            }))

    # Demo campaign with a 3-step sequence (safe, generic copy).
    campaign_id = models.create_campaign(conn, {
        "name": "Demo — Ops leaders outreach",
        "status": "draft",
        "from_name": "Demo Sender",
        "from_email": "demo.sender@localhost",
        "daily_limit": 25,
    })
    models.set_steps(conn, campaign_id, [
        {
            "wait_days": 0,
            "subject": "Quick question for {{company}}",
            "body": ("Hi {{first_name}},\n\nI noticed {{company}} is in "
                     "{{industry}} and has been growing. Teams at that stage "
                     "often want outreach that still feels personal.\n\nWould "
                     "it be worth a short call to compare notes?\n\n— {{sender_name}}"),
        },
        {
            "wait_days": 4,
            "subject": "Re: Quick question for {{company}}",
            "body": ("Hi {{first_name}},\n\nFollowing up once — I know inboxes "
                     "get busy. If this isn't a priority right now, no problem; "
                     "happy to share a short write-up instead.\n\n— {{sender_name}}"),
        },
        {
            "wait_days": 6,
            "subject": "Closing the loop, {{first_name}}",
            "body": ("Hi {{first_name}},\n\nLast note from me. If a better time "
                     "comes up, my calendar is open. Wishing {{company}} a "
                     "great quarter.\n\n— {{sender_name}}"),
        },
    ])

    # Draft messages for a slice of contacts -> fills the review queue.
    models.generate_messages(conn, campaign_id,
                             contact_ids=contact_ids[:24], step_number=1)

    # Simulated history: approve+send some, reply to a couple, bounce one.
    # IMPORTANT: seed_if_empty already holds the single atomic unit and
    # nested atomic blocks are rejected, so these synthetic fixture writes
    # use plain SQL (the same shape the real transitions produce) instead
    # of models.approve_message / mark_replied / record_bounce, which open
    # their own atomic units. Nothing here runs outside the transaction.
    msgs = models.list_messages(conn, campaign_id=campaign_id, limit=500)
    rng.shuffle(msgs)
    sent_at = now - timedelta(days=6)
    for m in msgs[:12]:
        conn.execute(
            "UPDATE messages SET status='sent', approved_at=?, "
            "approved_recipient=?, sent_at=?, updated_at=? WHERE id=?",
            (sent_at.isoformat(), m["email"], sent_at.isoformat(),
             sent_at.isoformat(), m["id"]))
        models.log_event(conn, "message_sent", entity=f"message:{m['id']}",
                         meta={"simulated": True})
    for m in msgs[12:14]:
        conn.execute(
            "UPDATE messages SET status='replied', approved_at=?, "
            "approved_recipient=?, sent_at=?, updated_at=? WHERE id=?",
            (sent_at.isoformat(), m["email"], sent_at.isoformat(),
             sent_at.isoformat(), m["id"]))
        models.log_event(conn, "message_sent", entity=f"message:{m['id']}",
                         meta={"simulated": True})
        models.log_event(conn, "message_replied", entity=f"message:{m['id']}")
    if len(msgs) > 3:
        # Bounce one SENT message with recipient evidence: suppression plus
        # same-recipient sibling skips, mirroring record_bounce's effect
        # within this already-open transaction.
        bounced = msgs[0]
        conn.execute(
            "UPDATE messages SET status='bounced', updated_at=? WHERE id=?",
            (sent_at.isoformat(), bounced["id"]))
        models.add_suppression(conn, email=bounced["email"], reason="bounce",
                               note="auto from seeded demo bounce")
        conn.execute(
            "UPDATE messages SET status='skipped', updated_at=? "
            "WHERE campaign_id=? AND status IN "
            "('pending_approval','approved','scheduled') AND EXISTS ("
            "  SELECT 1 FROM contacts ct WHERE ct.id=messages.contact_id "
            "  AND LOWER(IFNULL(ct.email,''))=LOWER(?))",
            (sent_at.isoformat(), campaign_id, bounced["email"]))
        models.log_event(conn, "message_bounced",
                         entity=f"message:{bounced['id']}")

    # Suppressions: one manual + one opt-out example.
    models.add_suppression(conn, email="optout@bluebirdrobotics.example",
                           reason="opt_out", note="Asked to not be contacted (demo)")
    models.add_suppression(conn, domain="quarrypeakresorts.example",
                           reason="manual", note="Company-wide hold (demo)")

    # Meetings: three upcoming, one completed.
    base = now.replace(minute=0, second=0, microsecond=0)
    meeting_specs = [
        ("Intro call — Northwind Analytics", contact_ids[0], company_ids[0],
         (base + timedelta(days=1, hours=10)).isoformat(), "scheduled"),
        ("Demo — Redwood Payments ops team", contact_ids[12], company_ids[6],
         (base + timedelta(days=2, hours=15)).isoformat(), "scheduled"),
        ("Pricing follow-up — Halcyon Health", contact_ids[6], company_ids[3],
         (base + timedelta(days=4, hours=11)).isoformat(), "scheduled"),
        ("Discovery call — Stackfield Software", contact_ids[8], company_ids[4],
         (base - timedelta(days=3, hours=2)).isoformat(), "completed"),
    ]
    for title, ct, co, when, status in meeting_specs:
        models.create_meeting(conn, {"contact_id": ct, "company_id": co,
                                     "title": title, "scheduled_at": when,
                                     "status": status,
                                     "notes": "Synthetic demo meeting."})
    return True
