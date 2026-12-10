"""Web app: phone capture page (crew, personal link) and review screen (Antoine, Linda).

Run:  uvicorn receipts.web.app:app --host 0.0.0.0 --port 8080

Access (SPEC §3, CLAUDE.md): only through the Cloudflare tunnel.
- /c/*, /api/capture/*, /static/*, /manifest/*  : public (Cloudflare Access "bypass"); the
  capture link itself is the key.
- /api/links                                     : CPN Travels, with its own bearer token.
- everything else (review, files, settings)      : Cloudflare Access; the app also requires
  the Access e-mail header and checks it against STAFF_EMAILS.

Environment (NAS .env, never in git): RECEIPTS_DATA, RECEIPTS_SETTINGS, LINK_SECRET,
STAFF_EMAILS, TRAVELS_TOKEN, ANTHROPIC_API_KEY, RECEIPTS_DEV=1 (local tests only).
"""

from __future__ import annotations

import hmac
import json
import os
import tempfile
import threading
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from ..models import Flag, Folder, Status
from ..rules import load_settings, match_person
from ..service import App
from ..store import State, Store
from .links import check_token, make_token

HERE = Path(__file__).parent
MAX_FILE = 25 * 1024 * 1024
MAX_FILES = 8
FOLDERS = [f for f in Folder]
STATE_FR = {
    State.received: "Reçu", State.read: "Lu", State.needs_review: "À vérifier", State.ready: "Prêt",
    State.validated: "Validé", State.sent: "Dans Pennylane", State.set_aside: "Mis de côté", State.failed: "Illisible",
}
PAYMENT_FR = {"company_card": "Carte société", "own_money": "Argent perso", "not_paid": "Pas encore payé"}


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


class Ctx:
    """Everything the web app needs, built once (tests build their own)."""

    def __init__(self, data: Path, settings_path: Path, secret: str, reader=None):
        self.store = Store(data)
        self.settings_path = settings_path
        self.secret = secret
        self.reader = reader
        self.lock = threading.Lock()

    @property
    def settings(self):
        return load_settings(self.settings_path)

    def app(self) -> App:
        return App(self.store, self.reader, self.settings)

    def process_async(self) -> None:
        """Read and decide new documents in the background (one worker at a time)."""
        if self.reader is None:
            return

        def work():
            if not self.lock.acquire(blocking=False):
                return
            try:
                a = self.app()
                while a.read_pending():
                    a.decide_recent()
                a.decide_recent()
            finally:
                self.lock.release()

        threading.Thread(target=work, daemon=True).start()


def build_ctx() -> Ctx:
    data = Path(env("RECEIPTS_DATA", str(Path.home() / "receipts/data/app")))
    secret = env("LINK_SECRET")
    if not secret:
        if env("RECEIPTS_DEV") != "1":
            raise RuntimeError("LINK_SECRET is not set")
        secret = "dev-only-secret"
    reader = None
    if env("ANTHROPIC_API_KEY"):
        from ..reader import Reader

        reader = Reader(data / "cache")
    return Ctx(data, Path(env("RECEIPTS_SETTINGS", str(Path.home() / "receipts/data/settings.json"))), secret, reader)


def create_app(ctx: Optional[Ctx] = None) -> FastAPI:
    ctx = ctx or build_ctx()
    web = FastAPI(title="Receipts · CyclingPro.net", docs_url=None, redoc_url=None, openapi_url=None)
    web.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    tpl = Jinja2Templates(directory=HERE / "templates")
    tpl.env.globals.update(STATE_FR=STATE_FR, PAYMENT_FR=PAYMENT_FR, FOLDERS=FOLDERS)

    def staff(request: Request) -> str:
        email = request.headers.get("cf-access-authenticated-user-email", "").lower()
        allowed = {e.strip().lower() for e in env("STAFF_EMAILS").split(",") if e.strip()}
        if email and email in allowed:
            return email
        if env("RECEIPTS_DEV") == "1":
            return email or "dev"
        raise HTTPException(403, "Accès réservé")

    def holder(token: str):
        h = check_token(ctx.secret, token)
        if not h:
            raise HTTPException(404, "Lien inconnu ou expiré")
        return h

    # ------------------------------------------------------------------ capture (crew)

    @web.get("/c/{token}", response_class=HTMLResponse)
    def capture_page(request: Request, token: str, tx: Optional[str] = None):
        h = holder(token)
        st = ctx.settings
        person = match_person(h.name, st.people)
        usual = (person.usual_vehicle_plate if person else None) or next(
            (v.plate for v in st.vehicles if v.kind == "utility"), "")
        vehicles = [{"name": v.name, "plate": v.plate, "kind": v.kind} for v in st.vehicles]
        return tpl.TemplateResponse(request, "capture.html", {
            "token": token, "name": h.name.split(" ")[0], "until": h.until, "tx": tx or "",
            "vehicles": vehicles, "usual": usual})

    @web.get("/manifest/{token}.webmanifest")
    def manifest(token: str):
        holder(token)
        return JSONResponse({
            "name": "Reçus · CyclingPro.net", "short_name": "Reçus", "start_url": f"/c/{token}",
            "display": "standalone", "background_color": "#111111", "theme_color": "#111111",
            "icons": [{"src": "/static/android-chrome-192x192.png", "sizes": "192x192", "type": "image/png"},
                      {"src": "/static/android-chrome-512x512.png", "sizes": "512x512", "type": "image/png"}],
        }, media_type="application/manifest+json")

    @web.post("/api/capture/{token}")
    async def capture(token: str, files: list[UploadFile] = File(...), payment: str = Form(...),
                      vehicle: str = Form(""), fuel: str = Form(""), client_id: str = Form(...), tx: str = Form(""),
                      note: str = Form("")):
        h = holder(token)
        if payment not in PAYMENT_FR:
            raise HTTPException(400, "payment")
        if not 1 <= len(files) <= MAX_FILES:
            raise HTTPException(400, "files")
        key = f"capture:{client_id[:64]}"
        if ctx.store.seen_email(key):  # the offline queue may send the same receipt twice
            return {"ok": True, "duplicate_upload": True}
        plates = {v.plate for v in ctx.settings.vehicles}
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for i, f in enumerate(files):
                data = await f.read(MAX_FILE + 1)
                if len(data) > MAX_FILE:
                    raise HTTPException(413, "file too large")
                suffix = Path(f.filename or "").suffix.lower()
                if suffix not in {".jpg", ".jpeg", ".png", ".heic", ".webp", ".pdf"}:
                    suffix = ".pdf" if data[:4] == b"%PDF" else ".jpg"
                p = Path(tmp) / f"{i}{suffix}"
                p.write_bytes(data)
                paths.append(p)
            doc = ctx.store.add(paths[0], "capture", date.today().isoformat(), extra_pages=paths[1:],
                                sender=h.name, captured_by=h.name, payment_choice=payment,
                                vehicle_plate=vehicle if fuel and vehicle in plates else None,
                                card_transaction_id=tx[:64] or None, subject=note[:300] or None)
        ctx.store.remember_email(key, doc.file_path, "capture", 1)
        ctx.process_async()
        return {"ok": True, "id": doc.id}

    @web.get("/api/capture/{token}/recent")
    def my_recent(token: str):
        """The holder's own receipts of the last 60 days (nothing about anyone else)."""
        h = holder(token)
        since = (date.today() - timedelta(days=60)).isoformat()
        out = []
        for d in reversed(ctx.store.list(since=since)):
            if d.source == "capture" and d.captured_by == h.name:
                ex = d.extraction
                out.append({"date": d.received_date, "supplier": ex.supplier_name if ex else None,
                            "total": ex.total_incl_vat if ex else None, "currency": ex.currency if ex else None,
                            "payment": PAYMENT_FR.get(d.payment_choice or "", ""),
                            "state": "reçu" if d.state in (State.received, State.read) else "lu"})
        return out[:30]

    # ------------------------------------------------------------------ CPN Travels

    @web.post("/api/links")
    async def api_link(request: Request):
        token = env("TRAVELS_TOKEN")
        auth = request.headers.get("authorization", "")
        if not token or not hmac.compare_digest(auth, f"Bearer {token}"):
            raise HTTPException(401)
        body = await request.json()
        t = make_token(ctx.secret, str(body["name"]).strip(), str(body["until"]))
        return {"url": f"{str(request.base_url).rstrip('/')}/c/{t}", "until": body["until"]}

    # ------------------------------------------------------------------ staff

    @web.get("/", response_class=HTMLResponse)
    def home(request: Request, who: str = Depends(staff), state: Optional[str] = None, q: str = ""):
        docs = ctx.store.list()
        counts = {s: 0 for s in State}
        for d in docs:
            counts[d.state] += 1
        shown = [d for d in docs if (not state or d.state.value == state)]
        if q:
            ql = q.lower()
            shown = [d for d in shown if ql in " ".join(filter(None, [
                d.extraction.supplier_name if d.extraction else "", d.sender, d.subject, d.captured_by])).lower()]
        shown = list(reversed(shown))[:300]
        return tpl.TemplateResponse(request, "home.html", {"who": who, "docs": shown, "counts": counts,
                                                           "state": state or "", "q": q})

    @web.get("/doc/{doc_id}", response_class=HTMLResponse)
    def doc_page(request: Request, doc_id: str, who: str = Depends(staff)):
        d = ctx.store.get(doc_id)
        if not d:
            raise HTTPException(404)
        st = ctx.settings
        return tpl.TemplateResponse(request, "doc.html", {
            "who": who, "d": d, "history": ctx.store.history(doc_id), "vehicles": st.vehicles,
            "is_fuel": d.decision is not None and d.decision.folder == Folder.fuel,
            "pages": len(d.extra_pages) + 1})

    @web.get("/file/{doc_id}/{page}")
    def file(doc_id: str, page: int, who: str = Depends(staff)):
        d = ctx.store.get(doc_id)
        if not d:
            raise HTTPException(404)
        rels = [d.file_path] + d.extra_pages
        if not 0 <= page < len(rels):
            raise HTTPException(404)
        p = ctx.store.root / rels[page]
        if p.suffix in {".html", ".htm", ".txt"}:
            # E-mail bodies are shown as text only: never run a sender's HTML in our origin.
            return FileResponse(p, media_type="text/plain; charset=utf-8")
        types = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                 ".webp": "image/webp", ".heic": "image/heic", ".eml": "text/plain; charset=utf-8"}
        return FileResponse(p, media_type=types.get(p.suffix, "application/octet-stream"),
                            headers={"X-Content-Type-Options": "nosniff"})

    @web.post("/doc/{doc_id}")
    async def doc_action(request: Request, doc_id: str, who: str = Depends(staff)):
        d = ctx.store.get(doc_id)
        if not d:
            raise HTTPException(404)
        form = await request.form()
        action = form.get("action")
        a = ctx.app()
        if action == "set_aside":
            a.validate(d, who, {"folder": Folder.duplicate_or_non_receipt, "status": Status.non_receipt})
        elif action == "reread":
            d.state = State.received
            ctx.store.update(d, who=who, event="reread_asked")
            ctx.process_async()
        elif action == "validate":
            changes: dict = {}
            if form.get("folder") and (not d.decision or form["folder"] != d.decision.folder.value):
                changes["folder"] = Folder(form["folder"])
            for field in ("real_date", "supplier"):
                v = (form.get(field) or "").strip()
                if v and (not d.decision or v != (getattr(d.decision, field) or "")):
                    changes[field] = v
            for field in ("total_incl_vat", "vat_recoverable"):
                v = (form.get(field) or "").strip().replace(",", ".")
                if v:
                    num = round(float(v), 2)
                    if not d.decision or num != getattr(d.decision, field):
                        changes[field] = num
            if form.get("vehicle") and form["vehicle"] != (d.vehicle_plate or ""):
                # Another car changes the recoverable fuel VAT: decide again with it first.
                d.vehicle_plate = str(form["vehicle"])
                ctx.store.update(d, who=who, event="vehicle_set", detail=d.vehicle_plate)
                a.decide_recent()
                d = ctx.store.get(doc_id)
                changes["vehicle_plate"] = d.vehicle_plate
                changes.pop("vat_recoverable", None)
            if form.get("comment"):
                changes["comment"] = str(form["comment"])[:1000]
            changes["status"] = Status.ok if not changes.get("folder") == Folder.other_month else Status.other_month
            a.validate(d, who, changes)
        else:
            raise HTTPException(400)
        if action == "reread":
            return RedirectResponse(f"/doc/{doc_id}", status_code=303)
        nxt = next((x for x in ctx.store.list(State.needs_review) if x.id != doc_id), None)
        return RedirectResponse(f"/doc/{nxt.id}" if nxt else "/?state=needs_review", status_code=303)

    @web.get("/links", response_class=HTMLResponse)
    def links_page(request: Request, who: str = Depends(staff), name: str = "", until: str = ""):
        url = None
        if name and until:
            url = f"{str(request.base_url).rstrip('/')}/c/{make_token(ctx.secret, name.strip(), until)}"
        return tpl.TemplateResponse(request, "links.html", {
            "who": who, "people": ctx.settings.people, "url": url, "name": name,
            "until": until or (date.today() + timedelta(days=30)).isoformat()})

    @web.get("/health")
    def health():
        return {"ok": True}

    return web


def __getattr__(name):  # `uvicorn receipts.web.app:app` builds the app on first access
    if name == "app":
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)
