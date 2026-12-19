# Backlog — pending and nice-to-have

Pending items are committed direction (order matters); nice-to-haves are
quality-of-life and polish, safe to take in any order. Nothing here is
stubbed in the product — everything unbuilt is labeled as unbuilt.

## Immediate

- [ ] **Finish the GitHub push** — commit `b61af6b` (+ this file) is ready
      on `main`; blocked on one interactive login (`gh auth login` or a
      direct `git push` in your terminal).
- [ ] **Choose a license** — no LICENSE file yet; all rights reserved by
      default (see PROVENANCE.md). Decide before any distribution.

## Pending (roadmap order)

1. [ ] **Timezone + DST policy for scheduling** — replace naive local
       wall-clock scheduling with an explicit stored zone and defined
       gap/fold handling. Prerequisite for real dispatch.
2. [ ] **Deliverability checks (opt-in, networked)** — DNS/MX lookups
       behind an explicit consent gate, cached locally. Includes
       verifying the SPF/DKIM/DMARC records the sending-domain page
       currently only templates. First feature that needs network;
       must stay off by default.
3. [ ] **Real dispatch (opt-in, approval-gated, dry-run default)** — SMTP
       provider integration behind the existing evidence-bound approval
       gate and safeguards. Approval-before-dispatch stays invariant.
4. [ ] **Member-management UI** — list/remove members, unlock locked
       accounts (API surface already exists; UI does not).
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
- [ ] GitHub Actions CI running the 130-test suite on push (once the
      repo is pushed)
- [ ] Trends on the dashboard (reply rate over time, not just totals)
- [ ] Duplicate-company merge helper (same domain, variant names)
- [ ] Keyboard shortcuts for the review queue (a=approve, s=skip, e=edit)
- [ ] Export the whole workspace (DB + settings) as a single archive for
      machine-to-machine transfer
