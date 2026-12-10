"""Background worker: mailboxes → store → reading → rules → (sandbox) Pennylane.

    python -m receipts.worker            # loop forever (container)
    python -m receipts.worker --once     # one round

Environment (NAS .env): RECEIPTS_DATA, RECEIPTS_SETTINGS, ANTHROPIC_API_KEY,
IMAP_HOST, IMAP_USER, IMAP_PASSWORD (the app's mailbox where receipts@ and invoices@ are redirected),
SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, FORWARD_FROM, FORWARD_TO (invoices@ forward),
PENNYLANE_SEND = "off" (default) | "sandbox"  — the real company is not reachable from here before 2027.
"""

from __future__ import annotations

import argparse
import logging
import os
import time
from pathlib import Path

from .intake import build_forward, fetch_unseen, mailbox_of, mark_done, send_mail
from .reader import Reader
from .rules import load_settings
from .service import App
from .store import State, Store

log = logging.getLogger("receipts.worker")


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def one_round(app: App) -> None:
    store = app.store
    if env("IMAP_HOST"):
        done = []
        for uid, raw in fetch_unseen(env("IMAP_HOST"), env("IMAP_USER"), env("IMAP_PASSWORD")):
            mailbox = mailbox_of(raw) or "receipts"
            mail, docs = app.ingest_email(raw, mailbox)
            log.info("e-mail to %s@: %d document(s)", mailbox, len(docs))
            done.append(uid)
        mark_done(env("IMAP_HOST"), env("IMAP_USER"), env("IMAP_PASSWORD"), done)

    if app.reader:
        app.read_pending()
    app.decide_recent()

    # invoices@: forward to Antoine and Linda once read (amount and due date in the subject).
    if env("SMTP_HOST") and env("FORWARD_TO"):
        from .intake import parse_email

        done_parents = {d.parent_id for d in store.list() if d.review.get("forwarded")}
        for doc in store.list([State.ready, State.needs_review, State.set_aside, State.failed]):
            # One forward per e-mail, even when it carries several invoices.
            if doc.mailbox != "invoices" or not doc.parent_id or doc.parent_id in done_parents:
                continue
            done_parents.add(doc.parent_id)
            mail = parse_email((store.root / doc.parent_id).read_bytes())
            msg = build_forward(mail, doc.extraction, env("FORWARD_FROM"), [a.strip() for a in env("FORWARD_TO").split(",")])
            send_mail(msg, env("SMTP_HOST"), int(env("SMTP_PORT", "465")), env("SMTP_USER"), env("SMTP_PASSWORD"))
            doc.review = {**doc.review, "forwarded": True}
            store.update(doc, event="forwarded", detail=msg["Subject"])

    if env("PENNYLANE_SEND") == "sandbox":
        from .pennylane import Client

        n = app.send_ready(Client.sandbox_from_env(), limit=20)
        if n:
            log.info("sent %d document(s) to the Pennylane sandbox", n)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--every", type=int, default=120, help="seconds between rounds")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    data = Path(env("RECEIPTS_DATA", str(Path.home() / "receipts/data/app")))
    store = Store(data)
    reader = Reader(data / "cache") if env("ANTHROPIC_API_KEY") else None
    while True:
        try:
            one_round(App(store, reader, load_settings(env("RECEIPTS_SETTINGS", str(data / "settings.json")))))
        except Exception:  # keep the worker alive; the error is in the log
            log.exception("round failed")
        if args.once:
            return 0
        time.sleep(args.every)


if __name__ == "__main__":
    raise SystemExit(main())
