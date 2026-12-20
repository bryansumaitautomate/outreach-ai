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
7. [x] **Offer previews** — DONE. A "Preview offer" button on the campaign
       page renders the exact step a chosen contact would receive
       (`GET /api/campaigns/{id}/preview`, read-only — no draft is created,
       nothing is logged), with a recipient + step picker and token-health
       flags. Covered by `PreviewTest` and `PreviewAndAttributionApiTest`.
8. [ ] **Integrations** — calendar sync for meetings; CRM export.

## Gaps found during testing (small, real)

- [x] **Audit attribution** — DONE. `events` now has an `actor` column
      (migration `m6`, nullable, no back-attribution of legacy rows). The
      server sets the acting member per request (`models.set_actor`, a
      thread-local read by `log_event`), so approve/skip/edit/generate and
      every other logged action are attributed to the signed-in member;
      the dashboard activity feed shows who did it. Covered by
      `AttributionTest`, the `m6` migration test, and the end-to-end
      `PreviewAndAttributionApiTest`.
- [x] **Campaign sender sanity check** — DONE. `models.sender_domain_warning`
      warns (advisory, never blocks) when a campaign's `from_email` uses a
      domain not saved — or saved only for the wrong role — on the
      sending-domain page. Surfaced on save (toast) and on the campaign
      page (notice). Covered by `SenderDomainWarningTest`.
- [x] **Multi-step generation from the UI** — DONE. The generate dialog
      now has a step picker (was hard-wired to step 1); the API already
      accepted any step number.
- [x] **Meeting creation UI** — DONE. An "+ Add meeting" form on the
      dashboard (title, contact, datetime, notes) posts to the existing
      `/api/meetings`.
- [x] **Harden the test harness against a slow-import teardown race**
      (found 2026-12-20 on Python 3.14) — DONE, via the batching fix the
      note itself recommended. `csv_io.import_companies/import_contacts`
      now wrap the row loop in `db.atomic()`, so an N-row import costs one
      COMMIT instead of N. The 6,000-row test dropped from ~17.5s to
      ~0.76s, well under the client timeout, so the teardown-race crash
      can no longer occur; the whole suite runs with no excluded tests.
- [ ] **List pagination** — companies/contacts/messages cap at 500/1000
      rows with no pager; fine for now, not for real prospect volumes.
      (Still open — the only remaining local gap; a UI+API pager, lower
      value than the items above.)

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
