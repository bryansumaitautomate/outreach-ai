# Backlog — pending and nice-to-have

Pending items are committed direction (order matters); nice-to-haves are
quality-of-life and polish, safe to take in any order. Nothing here is
stubbed in the product — everything unbuilt is labeled as unbuilt.

## Immediate

- [x] **Finish the GitHub push** — done; commit `b61af6b` and the backlog
      are pushed to `main` on the GitHub remote.
- [ ] **Choose a license** — no LICENSE file yet; all rights reserved by
      default (see PROVENANCE.md). Decide before any distribution.
      (Owner decision — not something the build can pick on its own.)

## Hosting / deployment (client ask — new)

- [x] **Vercel-ready scaffold** — `vercel.json` + `api/index.py` (serverless
      entry wrapping the existing request handler), `requirements.txt`
      (zero deps), and a hosted mode (`OUTREACH_PUBLIC=1`) that relaxes the
      loopback-only Host check to a strict same-origin CSRF guard and marks
      the session cookie `Secure`. Local default behavior is unchanged. See
      `docs/DEPLOY.md`. Covered by `PublicModeTest`.
- [ ] **Durable storage for hosted deploys (blocker for real hosting)** —
      Vercel's filesystem is ephemeral (`/tmp` only, per-instance), so the
      SQLite store resets on cold starts: fine for a single-reviewer demo,
      NOT durable. Port the data layer (SQLite → hosted Postgres, e.g.
      Supabase) so accounts/data/sessions persist. Big: touches `db.py`,
      `models.py`, `auth.py`, `migrations.py`. Needs the hosted DB
      credentials to build + verify. (A persistent-process host —
      Render/Railway/Fly — avoids this entirely; see DEPLOY.md.)

## Pending (roadmap order)

1. [x] **Timezone + DST policy for scheduling** — DONE. Campaigns now
       carry an explicit IANA `timezone` (default `UTC`). A schedule time
       is resolved against that zone to an absolute UTC instant with a
       defined DST policy (gaps shift forward past the transition;
       ambiguous fall-back times take the later instant — `timezones.py`),
       and quiet hours are judged in the campaign zone. Dispatch compares
       absolute instants (DST-safe); legacy naive `scheduled_at` values
       are held fail-closed (never guessed a zone). Migration `m5` adds
       the column (additive, default `UTC`, no data rewrite).
       Still a labeled simulation — this unblocks real dispatch (#3) but
       does not itself send mail. Verified by `TimezonePolicyTest` +
       `TimezoneSchedulingTest` and the m5 migration test.
2. [ ] **Deliverability checks (opt-in, networked)** — DNS/MX lookups
       behind an explicit consent gate, cached locally. Includes
       verifying the SPF/DKIM/DMARC records the sending-domain page
       currently only templates. First feature that needs network;
       must stay off by default.
3. [ ] **Real dispatch (opt-in, approval-gated, dry-run default)** — SMTP
       provider integration behind the existing evidence-bound approval
       gate and safeguards. Approval-before-dispatch stays invariant.
4. [x] **Member-management UI** — DONE. A Members page lists accounts with
       status, adds members (via `POST /api/members`, which does NOT switch
       the caller's session, unlike `/api/auth/register`), removes members
       (guards: no self-delete, no deleting the last member; sessions
       cascade), and unlocks login-throttled accounts. The login screen is
       now a standalone view (app chrome hidden when signed out). Covered by
       `AuthTest` (list/delete/unlock guards) and `MembersApiTest`.
5. [ ] **Reply detection** — local IMAP polling to flip sent → replied;
       auto-suppression on unsubscribe headers.
6. [ ] **Signal ingestion** — scheduled local fetch from user-configured
       sources, scored into existing signal tags.
7. [ ] **Offer previews** — per-campaign preview of the rendered offer a
       contact would receive (original brief item; not started).
8. [ ] **Integrations** — calendar sync for meetings; CRM export.

## Gaps found during testing (small, real)

- [ ] **Audit attribution** — events don't record WHICH member
      approved/edited/skipped; with membership login in place, actions
      should be attributed to the acting member.
- [ ] **Campaign sender sanity check** — warn when a campaign's
      `from_email` uses a domain not saved (or role-mismatched) on the
      sending-domain page.
- [ ] **Multi-step generation from the UI** — the generate dialog only
      builds step-1 drafts; the API supports any step number.
- [ ] **Meeting creation UI** — meetings can be seeded and created via
      API, but there's no form in the interface.
- [ ] **List pagination** — companies/contacts/messages cap at 500/1000
      rows with no pager; fine for now, not for real prospect volumes.
- [ ] **Harden the test harness against a slow-import teardown race**
      (found 2026-12-20 on Python 3.14). `test_import_limits_enforced`
      posts a 6,000-row CSV; on a slow-fsync host the per-row-commit
      import (~17s here) exceeds the test HTTP client's 10s timeout, the
      request errors, and `tearDown` then closes the sqlite connection
      the still-running handler thread shares (a class attribute) —
      crashing the process in the sqlite C extension and taking the rest
      of the suite with it. The import logic itself is correct (verified
      in isolation: 5,000 created + row-limit warning). Fix options:
      batch the import in one transaction (also a real perf win), raise
      the client timeout, or give each handler its own connection so
      teardown can't free one mid-use. Not required for the timezone
      work above and left for a dedicated pass.

## Nice to have

- [ ] Bulk actions in the review queue (approve/skip selected, all
      revision-bound as today)
- [ ] Review-queue search/filter (by company, campaign, token warnings)
- [ ] CSV import via file picker (today: paste into a textarea) and
      one-click "download template"
- [ ] Password reset / account unlock helper for local use (e.g. a
      `run.py --reset-lock email` flag) — no email flow needed
- [ ] Data backup: one-button DB copy (and restore) under `data/`
- [ ] Light theme toggle (dark-only today)
- [ ] Accessibility pass: focus order, aria labels on charts/tables,
      reduced-motion
- [ ] GitHub Actions CI running the test suite on push (repo is pushed)
- [ ] Trends on the dashboard (reply rate over time, not just totals)
- [ ] Duplicate-company merge helper (same domain, variant names)
- [ ] Keyboard shortcuts for the review queue (a=approve, s=skip, e=edit)
- [ ] Export the whole workspace (DB + settings) as a single archive for
      machine-to-machine transfer
