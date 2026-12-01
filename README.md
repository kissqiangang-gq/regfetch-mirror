# regfetch-mirror

Public regulator pages, fetched daily from a non-CN network egress, reduced to text +
extractive digest + content hash, committed under `out/`.

Machine-readable mirror for change detection only. Not an official publication, not
legal advice. All text is verbatim excerpted from the source sites listed in
`sources.json` (TGA, Health Canada, ICH, PMDA, EMA, MFDS, WHO, PIC/S).

Layout
- `out/latest.json` - full result of the last run (per page: status/bytes/ms/sha256/digest)
- `out/history/<ts>.json` - slim snapshots, last 90 runs
- `out/text/<sid>/<pid>.txt` - latest extracted text per page
- `out/last-run.txt` - one-line human summary

Run: `node fetch.mjs` (Node 20+, no dependencies). Env: `ONLY=tga,hc`, `FETCH_TIMEOUT_MS`.
Workflow: `.github/workflows/fetch-regulators.yml` (daily 21:17 UTC, or manual dispatch).