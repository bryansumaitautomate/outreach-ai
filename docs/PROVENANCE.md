# Provenance and licensing

## Origin

This application ("Outreach", in this workspace) is an independent,
clean-room implementation written from scratch for this project. It was
built to the functional brief of a local-first sales-outreach workspace:
prospecting lists, contacts, CSV import/export, campaign drafting, a
review queue with approval-by-default, suppressions, quiet hours, daily
limits, bounce safeguards, and a dashboard — with dispatch simulated and
clearly labeled.

**No third-party application code, CSS, JavaScript, charts, icons,
illustrations, fonts, datasets, or other assets were copied into this
project.** Everything under `outreach/`, `web/`, `tests/`, and the docs
was authored for this codebase.

## Design influence, honestly stated

The dashboard's general layout pattern (a row of key metrics, a pipeline /
progress panel, a data table, a recent-activity rail, on restrained dark
surfaces with a single legible accent color) was informed by the publicly
documented structure of a common CRM dashboard layout, referenced by name
in the project brief (Tabler's CRM demo). What was taken is the abstract
information architecture only. Concretely:

- No Tabler source files (HTML, CSS, JS, build files) were downloaded,
  fetched, viewed, or copied. The site was not accessed while building
  this.
- No ApexCharts code or output is used. All visualizations (funnel bars,
  activity bars) are original inline SVG/CSS drawn from local data.
- All icons are original inline SVG paths authored for this project.
- The stylesheet (`web/css/app.css`) was written from scratch; any
  resemblance to other frameworks is generic (buttons, tables, cards).

Tabler core is MIT-licensed; its README notes that bundled third-party
demo plugins carry separate licenses, and ApexCharts v4+ requires a
separate license for OEM redistribution. **None of that code is embedded
here, so none of those licenses apply to this project — and no such
clearance is claimed.**

## Dependencies

None beyond the Python 3.10+ standard library (sqlite3, http.server,
csv, json, unittest, etc.). There is no package manifest, no lockfile,
and nothing to install.

## Sample data

All seed/demo data is synthetic and invented for this project. Company
names, people, and locations are fictional. Every email address uses a
reserved `.example` domain (RFC 2606 / RFC 6761) so it can never resolve
or route to a real mailbox. The generator (`outreach/seed.py`) is
deterministic (fixed RNG seed).

## Licensing status of this project

- **No license has been chosen or granted for this codebase yet.** All
  rights are reserved by the owner by default.
- The owner intends to license this work as their own product. This
  document records origin to support that intent; it is **not** a legal
  opinion, and **no warranty or legal clearance is expressed or implied**.
- Before any commercial redistribution, the owner should have counsel
  review: the clean-room provenance claim above, trademark availability
  for the chosen product name, and any future third-party dependencies
  added after this writing (this repository currently has none).

## What would change this document

If any third-party code, asset, or dataset is ever added to this
project, its exact source, version, license, and copyright notice must
be recorded here **before** it is committed, and the license preserved
in the distribution. Until then, this section is a placeholder
commitment, not a record of any inclusion.
