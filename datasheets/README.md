# Datasheet sources and cache

**English** · [한국어](README.ko.md) · [Workbench](../README.md)

[`sources.json`](sources.json) lists public manufacturer URLs for `kai datasheets <RUN>`. Keep private sources and downloaded PDFs out of this repository.

Run `kai doctor --quick` and check `paths.datasheets_cache`. Portable releases use `<release-root>/.kai-state/datasheets/`. Git checkouts use `<data_root.path>/datasheets/`. This is where PDFs, `manifest.json`, machine-specific additions to `sources.json`, and `.pdftext-cache/` belong. Back up manually supplied PDFs before clearing the cache.

See the [datasheet reference](../skills/kicad-verify-route/references/datasheets.md) for manual registration and cache handling.
