# Security and privacy

**English** · [한국어](SECURITY.ko.md)

## Trust boundary

Windows 10/11 x64 and Linux support KiCad 10.0.x. Linux uses supervised process groups with timeouts. Windows directory handles protect source updates and Job Objects contain durable jobs. Linux refuses both operations, including dry runs of source publication. Other systems are unsupported.

The workbench limits accidental changes. A process running under your account with unrestricted shell access can still modify files or invoke the CLI directly. The job catalog restricts only requests submitted through that interface. Treat design text, PDFs, command suggestions and journal fields as untrusted input. Review the evidence and requested action before granting permission.

## Approval and publication

- Require human confirmation in the host for final decisions and changes to work, source or host settings. Cover every shell and entry point, including `kai`, `kai.exe`, `kai.ps1` and `python -m kai`. Use a separate OS account or host permission rules for enforcement.
- For unattended review, set `KAI_PLAN_ONLY=1` or use `kai --plan-only`. This blocks acceptance, closing, optimization, rollback, bench preparation, applying edits, gate PASS, recording decisions on findings, rule refresh, integration changes and source publication. On Windows, `source-apply --dry-run` remains available. Linux refuses both publication modes. Other commands can still create run data, including exports. Plan-only mode does not grant permission to run them.
- Verification and editing use isolated copies. The original snapshot is read-only. [Source publication](skills/kicad-verify-route/references/source-apply.md) checks KiCad locks, pins directory handles, verifies backups and binds `--plan` to a specific dry run. Approval text and reasons provide an audit trail. They cannot authenticate the person who supplied them.

## Local data and network access

Keep the release directory private. Runs, archives, logs and review packets can contain designs, absolute paths, manufacturing files and downloaded PDFs. Check `doctor --quick` before working. Never repack a used installation.

KiCad processes use isolated configuration, cache and temporary directories. Path checks restrict traversal, links, network paths and alternate data streams. Local PCB analysis uses staged inputs, bounded execution and Python-level I/O restrictions. Use host firewall rules if offline operation must be enforced.

- Setup downloads dependencies. See [third-party notices](THIRD_PARTY_NOTICES.md).
- `kai datasheets` fetches public HTTPS URLs on request. It checks destination addresses at every redirect, limits redirects, download time and size, and checks the PDF signature. A matching header cannot establish that a PDF is safe.
- Optional Freerouting runs with analytics, GUI and embedded servers disabled. Its startup version check can still contact GitHub Releases.

## Report a security issue

Use this repository's private GitHub Security Advisories. Include the version or commit, impact and reproduction steps using sanitized inputs. Keep private designs and vulnerability details out of public issues.
