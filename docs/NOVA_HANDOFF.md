# Nova reliability and UI handoff

Audit baseline `3522f0e`. Implement the server safeguards first, then wire both chat surfaces to the same turn and action state. Keep immediate execution for clear, low-risk actions such as creating a list or drafting for an explicitly selected audience. Give decisions that can send email, delete records, or start delivery an explicit review step.

## What was verified

- All 422 existing SQLite tests passed. Both JavaScript files passed `node --check`.
- A disposable SQLite database with two concurrent turns at the same thread version persisted **both** harmless list creations. One request returned HTTP 409 and its action disappeared from chat history. The current concurrency check runs after action execution. See [assistant_threads](../outreach/api.py#L1335) and the [late update](../outreach/api.py#L1438).
- A stub model returning valid JSON with a number for `actions` or `steps` raised `TypeError` instead of the handled provider error. A plain reply claiming it created a list was returned with no verified action. See [respond](../outreach/assistant.py#L914).
- Chromium with synthetic chat responses reproduced the floating widget repeating a stale request after HTTP 409. Both attempts sent the same old message count. The composer kept the text. The full-page request omitted the device time zone that the widget includes. See [full-page submit](../web/js/new.js#L1106) and [widget submit](../web/js/new.js#L3863).
- Code review found the approval and send-order issues below. Production, real AI providers, real delivery and scratch Postgres were outside this verification. The current environment lacks psycopg and an available scratch Postgres server.

## 1. Enforce approval and exact scope on the server

**Priority P0.** The executor trusts the model to have obtained confirmation. Nova's send action builds its approval batch from the current pending drafts at execution time. The user can therefore agree to a request without reviewing the exact revisions and recipients used to build that batch. Campaign activation can release previously approved mail through the worker. The current shared batch handler also persists approvals before resolving the live sender, and its per-message approval lookup needs an explicit campaign/workspace check. See [Nova execution](../outreach/api.py#L1180), [batch send](../outreach/api.py#L620) and [message approval](../outreach/models.py#L1037).

- Route sending through the existing Review flow initially. If approval in chat is implemented, persist a server-generated proposal bound to the member, workspace, thread, action and target. For a send, show the exact campaign, sender, count and reviewable draft revisions and recipients. Recheck that selection and accept an explicit approval for that proposal once. Stale, cancelled or expired proposals should require a new review.
- Apply the same server policy to destructive actions and activation that enables scheduled delivery. Show the affected target and its impact. A casual yes, unrelated turn, model prose, history summary or saved memory cannot authorize a proposal.
- Check live sender readiness before persisting approval for a combined approve-and-send request. Validate every selected message against the specified campaign and acting workspace. Use the existing delivery claim and suppression, scheduling and rate-limit checks, and keep dispatch constrained to the reviewed scope. Report separately what was approved, sent, held or failed.
- Stabilize ambiguous targeting. Ask one question when the campaign, contact or list could have multiple meanings. Use durable IDs for selected targets and resolve references to objects created in the turn from the actual creation result. Require an explicit audience for a bulk draft and preserve lists, exclusions and segment context across follow-ups.
- Replace the current destructive-action test assumption with tests for explicit proposal approval, rejection, expiry, changed recipient or revision, a changed audience, and replay. Keep normal UI Review and worker behavior in the regression suite. See [current action test](../tests/test_server.py#L2084).

## 2. Make chat turns recoverable

**Priority P0.** Claim a turn against a monotonic thread version before any model-driven or local-command mutation. A visible transcript length can stay constant after compaction, so use a revision independent of the transcript. Give the client a stable request identifier, including for the first message. Use durable turn and action outcomes so a retry can return the existing status safely. Avoid holding a database transaction during a provider call.

- Persist outcomes alongside side effects where practical. Use transaction boundaries or resumable checkpoints for dependent steps, with recovery for an interrupted request. Skip dependent actions when a prerequisite fails, and accurately report partial success. Treat uncertain delivery as requiring reconciliation and preserve the existing send claim.
- Use a shared chat client for the full page and widget. Keep the selected thread, draft composer text, in-flight request identity and workspace context consistent. Refresh on a conflict, preserve typed text, and expose the next safe action inline. Show a load failure with a retry; avoid treating it as an empty history. On a timeout, reconcile the existing request before retrying a mutation.
- Return structured outcomes from successful action execution and use those to update affected screens. Test simultaneous turns, duplicate first requests, response loss after commit, deletion or switching during a pending request, and memory or model commands under the same concurrency rules.

## 3. Harden provider output and chat context

**Priority P1.** Validate the response envelope and field types before slicing or iterating. Return a recoverable, sanitized error for malformed replies and provider failures. Display an action as completed only when the server has a verified outcome. Budget the whole turn across planning, recovery, drafting and compaction. Show progress only for stages the server can report.

- Send the same device time zone and scoped page context from both surfaces. Reconcile the 4,000-character composer limit with the 2,000-character per-message prompt slice so instructions near the end are handled visibly. See [prompt history](../outreach/assistant.py#L430).
- Review what goes into the provider prompt. The snapshot includes contact emails and can include unsent draft content from the focused campaign. Send only fields needed for the user's task and describe the data sharing in AI settings. Review large-workspace target lookup because the snapshot truncates campaigns, lists and contacts. See [workspace snapshot](../outreach/assistant.py#L211).
- Test malformed JSON and valid JSON with incorrect field types, missing and revoked keys, upstream timeout and rate limiting, long chat compaction, duplicate names, clear instructions and ambiguity. Include a low-risk smoke test for each configured provider path in a disposable workspace with synthetic data.

## 4. Give Nova a clearer interface

Grok Bot's approval cards make the decision and scope visible in the thread. The self-hosted OpenBot shown here provides an example of task history, a focused conversation and optional details. Adapt those interactions using Outreach's typography, palette and components. [Grok Bot product demos](https://grok.com/product/bot) · [OpenBot README and screenshots](https://github.com/Leka74/openbot) · [OpenBot layout notes](https://github.com/Leka74/openbot/blob/main/docs/decisions.md)

- **Full page** — Keep a collapsible chat history and a readable central thread. Give the composer a sticky position with a visible send control, compact model picker and optional campaign context that the user can clear. Seed a new chat with three editable prompts such as “Summarize my campaigns,” “Draft for a list,” and “Show emails waiting for review.”
- **Results in the thread** — Put verified work in a compact card with an object name, count and one primary link. A typical result is “12 drafts ready” with the campaign and list shown underneath and an **Open Review** button. An expandable activity view can show what was created, skipped, held or failed, and why.
- **Decisions in the thread** — Use a card that names the decision, shows the scope and gives the user clear actions. For example, offer **Review drafts** and **Cancel** for a proposed send, then show the verified result after review. Use quick replies for small clarifications, such as choosing between two named lists. Expired proposals should tell the user how to refresh them.
- **Widget and mobile** — Show the same thread and outcomes in the widget. Open that exact conversation in the full view. Stack cards, keep the composer above the phone keyboard, use touch-friendly controls and move optional activity into a drawer. Maintain keyboard focus, screen-reader status announcements, readable contrast in both themes and a reduced-motion experience.

## Release checks

- Run the full SQLite and scratch Postgres suites and add a focused regression for each behavior change. Run JavaScript syntax checks after edits.
- In a real browser, cover desktop and phone, full chat and widget, a normal draft-to-review flow, clarification, cancel and stale approval, in-flight retry, workspace switching, and a simulated provider outage. Check the database and a fake transport for exact action counts and verified status.
- Exercise worker overlap and review/send behavior with synthetic recipients and a fake transport. Keep the replay, approval-binding and workspace-isolation checks mandatory for release.
