# Datasheet cache

Use this reference to add sources or manually obtained PDFs during [schematic review](schematic-review.md).

Read `paths.datasheets_seed` (a file) and `paths.datasheets_cache` (a directory) from `kai doctor --quick`. Portable releases use `<release-root>/.kai-state/datasheets/` for the cache. Put local overrides in `sources.json` inside that cache.

`kai datasheets <run>` reuses a valid managed PDF unless you request `--refresh`. For downloads, local entries override the seed for the same key. The schematic's `Datasheet` field comes next. Downloads go into the cache and then into `work/<project>/datasheets/`. Both `kicad-happy` and `kai review-merge` read the run copy.

| File | Location | Git | Purpose |
|---|---|---|---|
| `sources.json` (seed) | `paths.datasheets_seed` | Tracked | Preferred manufacturer URL per public MPN. Prefer the original to distributor mirrors. |
| `sources.json` (local) | `paths.datasheets_cache` | Ignored | Machine-specific additions and overrides: `{"<MPN or Value>": "https://..."}` |
| `manifest.json` | `paths.datasheets_cache` | Ignored | Source, SHA-256, page count and download time |
| `*.pdf` | `paths.datasheets_cache` | Ignored | Copyrighted manufacturer PDFs. Download again or retain manually. |
| `.pdftext-cache/` | `paths.datasheets_cache` | Ignored | Extracted text for `kai pdftotext` and `kai.pdfshim` |

Inspect `missing`, `skipped_no_mpn` and `no_mpn_or_url`. Use the netlist MPN as the exact lookup key. Without an MPN, Value can match a registered source or managed PDF. A PDF alone is invisible without its manifest entry.

If a site blocks scripted access (e.g. HTTP 403), place the manually obtained PDF in `paths.datasheets_cache` and record its source and SHA-256 in `manifest.json`. `kai datasheets` requires HTTPS and rejects redirects to private, loopback or link-local IPs, oversized files and files without the `%PDF-` header.

Merge the MPN into the existing manifest's components map. Use the exact MPN, a local filename without directories, the actual source URL and the measured SHA-256. Preserve other entries.

```json
{"components":{"EXAMPLE-MPN":{"file":"part.pdf","source":"https://example.org/part.pdf","sha256":"<measured SHA-256>"}}}
```

Rerun `kai datasheets <run> --refs U1` with the relevant reference and verify that the component and PDF are present in the run before citing them.
