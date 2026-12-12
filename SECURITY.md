# Security and release notes

This repository is prepared for source publication, not certified for production deployment. Use test credentials and synthetic PDFs only until these concerns are resolved.

- Public `/kiosk` and `/api/kiosk` expose waiting document filenames, order IDs and timestamps; PIN verification does not prevent metadata disclosure. The public tunnel also exposes PIN release endpoints. The restricted Nginx public proxy now blocks these routes when correctly installed; verify externally after every network change. Do not point a tunnel directly at Gunicorn. Remote admin uses private Tailscale Serve only.
- ProxyFix trusts one reverse proxy; use the loopback Gunicorn binding and prevent untrusted direct connections. Local HTTP development cookies are not Secure.
- The maintenance switch has an explicit session CSRF token; other same-origin POST checks are not full CSRF-token protection. Add explicit CSRF protection for remaining sensitive actions and review session/logout handling.
- Payment verification checks signature, captured status, order, amount and currency. There is no webhook reconciliation or automated refund/recovery if payment succeeds but the browser callback is lost or a PIN expires.
- A CUPS job may be accepted before the database records it. Timeouts/crashes may leave ambiguous jobs; reconcile with the spooler before retrying. CUPS completion is not proof that every physical page printed correctly.
- CUPS queue defaults determine monochrome output and duplex capability. Validate printer-specific settings.
- Cleanup runs on requests and startup, not a separate scheduled task. Retention and printer spool data should be reviewed for privacy.
- Existing legacy database migration marks old orders as paid; review any imported data. Do not publish databases, PDF uploads, logs, credentials, or generated tunnel URLs.
- Dependency ranges are not a lockfile or vulnerability audit. Review dependencies and test updates before deployment.

Report suspected vulnerabilities privately to the repository owner rather than publishing credentials or customer information in issues.
