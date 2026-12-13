# Deploying on the office NAS

Two containers from one image (`compose.yaml`): **web** (capture page + review screen, port 8080 inside,
published on `127.0.0.1:8090` only) and **worker** (mailbox, reading, rules, sandbox sending).

## Cloudflare
- Tunnel: `receipts.<domain>` → `http://127.0.0.1:8090` on the NAS. No port open on the office router.
- Access application on the whole host for Antoine and Linda (e-mail one-time PIN or Google).
- **Bypass** policy for the paths the crew uses without an account (their personal link is the key):
  `/c/*`, `/api/capture/*`, `/manifest/*`, `/static/*`, `/health`. And `/api/links` (CPN Travels, bearer token).
- The app also checks the Access e-mail header against `STAFF_EMAILS`.

## `.env` on the NAS (hidden prompt; never in git, chat or logs)
| Variable | What |
|---|---|
| `ANTHROPIC_API_KEY` | reading |
| `LINK_SECRET` | signs the capture links (random, 32+ chars; changing it cancels every link) |
| `STAFF_EMAILS` | e-mails allowed on the review screen |
| `TRAVELS_TOKEN` | lets CPN Travels create capture links |
| `PENNYLANE_SANDBOX_TOKEN`, `PENNYLANE_SEND=sandbox` | test sending (off by default) |
| `PENNYLANE_TOKEN`, `PENNYLANE_SEND=real` | real company (write): opens 1 Jan 2027 00:00 Paris, sends only documents received from that day |
| `PENNYLANE_READ_TOKEN` | real company, read only (VAT report: bank lines, customer invoices) |
| `IMAP_HOST` (`ssl0.ovh.net`), `IMAP_SINCE` (default 2026-12-01) | OVH MXPlan; older mail is never read |
| `IMAP_RECEIPTS_USER/PASSWORD`, `IMAP_INVOICES_USER/PASSWORD` | the two mailboxes; the app marks what it stored with the IMAP keyword `ReceiptsApp` (read/unread untouched) |
| `SMTP_…`, `FORWARD_…` | not set: OVH's own rule forwards invoices@ to Antoine and Marie-Aimée |

`./data/settings.json` (vehicles, people) is copied once from cpn-ops `~/receipts/data/settings.json`.

## Data and backup
`./data` holds `receipts.sqlite` (records + history), `archive/` (every original file and e-mail) and `cache/`.
Nightly backup of `./data` (sqlite `.backup` + archive) off the NAS, as for the DAM.

## Commands (as for the DAM)
`git archive <tag> | ssh receipts-nas deploy <tag>`, `ssh receipts-nas status|logs|backup`.
