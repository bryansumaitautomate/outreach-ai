# AGENTS.md

Outreach: a multi-tenant cold-email app with Nova, an AI assistant. Python stdlib server, vanilla JS, no build step.
Production is Vercel + Postgres (Supabase). Local runs and default tests use SQLite.

## Commands

```bash
python3 run.py                              # http://127.0.0.1:8765
python3 -W ignore -m unittest discover -s tests
OUTREACH_TEST_PG="host=127.0.0.1 port=5432 user=postgres" python3 tests/pg_suite.py
node --check web/js/new.js                  # after any JS edit (each file you touched)
```

Run the Postgres suite after touching SQL, `db.py` or `pg.py`; SQLite passing does not prove production works.
It needs `psycopg`, `cryptography` and a scratch server, never one with real data.

## Map

- `outreach/server.py`: routes, auth gate. `api.py`: handlers. `models.py`: data and business rules.
- `outreach/history.py`: when a contact, company or campaign was added and every step since.
- `outreach/replies.py`: polling Resend's receiving API (per-message signed `reply.<domain>` addresses) and forwarding reply copies; stores replies and stops follow-ups together. `msgid.py`: signed outbound Message-IDs and reply addresses.
- `outreach/worker.py`: scheduled sending and reply polling (`POST /api/worker/run`, every 15 min from n8n).
- `outreach/assistant.py`: Nova's prompt and action validation. `nova.py`: chats, turns, approval cards.
  Its actions run in `api._run_nova_action`. `outreach/filetext.py`: reads Nova's attached files and images (in memory only).
- `outreach/pg.py`: makes Postgres look like `sqlite3`. `api/index.py`: Vercel entry point.
- `web/js/new.js`: the UI. `web/js/providers.js`: AI provider cards. `web/js/nova.js`: Nova's chat, full page and widget. `web/js/bgfx.js`: the moving background (login, Home, empty Nova chat; Off in Settings). `web/js/places.js`: address search and map pin (Leaflet, in `web/vendor`). `web/js/updates.js`: the What's new page (add an entry for changes members will notice). `web/js/app.js`: shared helpers, boot, login. `web/css/new.css`: styles, including dark mode.

## Rules that must hold

- **Approval gate:** nothing sends without approval bound to that exact revision and recipient. Editing a draft clears it.
- **Follow-ups:** approving an email can also approve its later steps, but only ones whose exact text was on screen
  (`models.approve_followups`: person, address and text hash). When due, any mismatch goes to Review instead.
- **Removing from a campaign** (`models.remove_from_campaign`) stops that person's unsent mail and follow-ups there and
  keeps the contact (and any `campaign_people` row). Never offer a contact delete from a campaign. Anything that
  drafts or sends must skip `campaign_removed`.
- **Campaign audience:** people in a campaign are `campaign_people` plus contacts with messages in it, minus
  `campaign_removed`. Once anyone is added directly, `campaigns.own_people` is 1 forever and drafting without named
  contacts uses only `campaign_people`; `everyone=True` / `audience:"all"` is the explicit way to widen to all contacts.
  Duplicate email addresses get only one draft per step (`duplicate_email`).
- **Custom variables:** contact `custom` is a JSON name->text map exposed as a dict. Templates support
  `{{name}}` and backup words `{{first_name|there}}` / `{{name|}}`; custom names are lowercase `[a-z0-9_]` and may
  not shadow ready-made tokens. Render custom values everywhere a step is rendered; use one scoped workspace-name
  query per batch (never per contact), never store or log values in Nova's prompt/snapshot, and collapse control
  characters in subjects.
- **Adding people:** text, contact ids, CSV and Nova's explicit people all go through
  `models.add_people_to_campaign` (one atomic, batched transaction; dry run writes nothing). Adding never drafts,
  approves or sends. Rules/order: email validation, duplicate rows first-row-wins, suppression, removed, already
  in campaign, other campaign (`skip_other_campaigns`), then add/update contact and company.
- **Nova's cards:** its deletes, suppressions, sends and mail-releasing activations need a click on a server-written card.
  A typed "yes" never counts, and a card whose scope changed is refused.
- **Nova's turns:** one at a time per chat. A retry with the same `request_id` returns the first outcome.
- **Nova's files:** a Nova turn with attached files never runs actions and changes nothing; file contents are
  never stored or logged (only names and the plain reply). Files that may hold passwords or keys are refused
  before anything reaches the AI provider. Add a new file type in `filetext._READERS`.
- **No double sends:** live sends go through `models._transmit`, which claims the message before sending.
- **Never fake a send:** when hosted with no working sender, hold the mail; don't mark it sent.
- **Say why:** a failed send keeps its approval and records a plain reason (`mailer.explain`). It stops after
  `models.MAX_SEND_ATTEMPTS` until someone presses Retry. Raw errors go to the event log only.
  Approved mail that is only waiting says for what (`models.add_waiting`).
- **Unconfirmed sends:** if the connection drops after the email was handed over, it may have gone out. Never resend
  it automatically (`mailer.UNCONFIRMED`); a person picks "It was sent" or "Send again". Resend is exempt: it gets an
  idempotency key, valid for 24 hours.
- **Isolation:** scope every member-facing query with `models._scope()`. No actor (worker, tests) means unscoped.
- **Replies:** replies are checked before follow-ups send; if a check fails follow-ups wait; reply addresses are signed; only mail to a signed address is stored; a stored reply and its stop commit together.
- **Suppression:** opt-outs and bounces always win. Rows with a NULL owner apply to every workspace.
- **Time zones:** quiet hours use the campaign's own zone.
- **Secrets:** stored encrypted through `secrets.py`; never log or return them.

## Conventions

- Write SQL in SQLite dialect with `?` placeholders; `pg.translate` converts it. No literal `%` or `?` in SQL text.
- Schema changes go in three places: `schema.sql`, a new numbered step in `migrations.py`, and `schema_pg.sql`
  (existing tables need an explicit, idempotent `ALTER`).
- Never query once per contact; each query is a network trip. Use `db.insert_many` / `db.update_many`.
- Tables without an `id` column must be listed in `pg._NO_ID_TABLES`.
- Core code stays stdlib-only; optional packages are imported lazily.
- Escape user data in HTML with `esc()`. Send long lists of requests in small batches.
- Nova acts when a request has one sensible reading, and asks one question when it is ambiguous.
  It does the whole request and fills in ordinary details itself. An unusable step gets one automatic correction
  (`assistant._correct`), never a new send or delete. People named for drafts narrow the audience; never widen it to everyone.
- Add a test with every behaviour change.

## Shipping

Pushing `main` deploys to production. Branch, run the tests, fast-forward merge, push, then check the live site.
Never commit `.env`, credentials or `data/`.
