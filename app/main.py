"""FastAPI application: UI + endpoints for search, web lookup, save, NL query."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import or_
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from . import auth, fitment, fitment_derive, kit_view, serial_intake, serials
from .ai import lookup as lookup_service
from .ai import nl_query
from .auth import current_user
from .config import settings
from .database import get_db, init_db
from .models import Forklift, Kit, KitFitment, KitForklift, SerialRecord, User
from .schemas import ForkliftSpecs

BASE_DIR = Path(__file__).resolve().parent
PDF_DIR = BASE_DIR.parent / "data" / "pdfs"

app = FastAPI(title="Forklift Spec Database")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")


def _asset_version() -> str:
    """Cache-busting token from the newest static file's mtime."""
    try:
        static = BASE_DIR / "static"
        return str(int(max(p.stat().st_mtime for p in static.glob("*"))))
    except (ValueError, OSError):
        return "1"


templates.env.globals["asset_v"] = _asset_version()
app.include_router(auth.router)


# POST endpoints that a viewer may use (read-only AI actions).
_READONLY_POSTS = {"/ask", "/lookup"}


def _needs_admin(method: str, path: str) -> bool:
    """Admin-only: user management, forklift review status, connection tiers."""
    if path.startswith("/users"):
        return True
    if path.endswith("/status"):             # forklift info status (green/yellow/red)
        return True
    if path.startswith("/connection"):       # kit-connection tier promotion
        return True
    if path.startswith("/import"):           # bulk order-record intake
        return True
    return False


def _needs_editor(method: str, path: str) -> bool:
    """Editor or admin: add / edit / delete forklifts, kits, and links."""
    if _needs_admin(method, path):
        return False                         # handled by the admin gate instead
    if path.endswith("/edit"):               # GET edit form + POST save
        return True
    if method == "POST" and path not in _READONLY_POSTS and (
        path.startswith("/forklift") or path.startswith("/kit")
        or path.startswith("/record")         # recording / superseding a serial
    ):                                        # create / delete / archive-pdf
        return True
    return False


@app.middleware("http")
async def auth_guard(request: Request, call_next):
    """Require login for non-public paths; require admin for edits/management."""
    path = request.url.path
    if any(path.startswith(p) for p in auth.PUBLIC_PREFIXES):
        return await call_next(request)
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    role = user.get("role")
    if _needs_admin(request.method, path) and role != "admin":
        return JSONResponse({"detail": "Admins only."}, status_code=403)
    if _needs_editor(request.method, path) and role not in ("admin", "editor"):
        return JSONResponse({"detail": "Editors or admins only — you have view-only access."},
                            status_code=403)
    return await call_next(request)


# SessionMiddleware is added LAST so it is the OUTERMOST layer — it must run
# before auth_guard so request.session is available inside the guard.
app.add_middleware(SessionMiddleware, secret_key=settings.session_secret,
                   same_site="lax", https_only=settings.session_https_only)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.on_event("startup")
def _startup() -> None:
    init_db()
    PDF_DIR.mkdir(parents=True, exist_ok=True)


def _ctx(request: Request, **kw) -> dict:
    user = current_user(request)
    role = user.get("role") if user else None
    base = {
        "request": request,
        "ai_enabled": settings.ai_enabled,
        "web_lookup_enabled": settings.web_lookup_enabled,
        "user": user,
        "is_admin": role == "admin",
        "can_edit": role in ("admin", "editor"),
    }
    base.update(kw)
    return base


# ----------------------------------------------------------------------------
# Home + browse/search
# ----------------------------------------------------------------------------
SORTS = {
    "oem": (Forklift.manufacturer, Forklift.series, Forklift.model),
    "az": (Forklift.model.asc(),),
    "za": (Forklift.model.desc(),),
    "serial": (Forklift.internal_serial.asc(),),
    "year": (Forklift.year_start.is_(None), Forklift.year_start.asc(), Forklift.model.asc()),
}


@app.get("/", response_class=HTMLResponse)
def index(request: Request, q: str = "", sort: str = "oem",
          kitsort: str = "oem", kitq: str = "", kitoem: str = "",
          db: Session = Depends(get_db)):
    # Full forklift list for the "add kit" picker (unaffected by the filter).
    all_forklifts = db.query(Forklift).order_by(Forklift.manufacturer, Forklift.model).all()
    return templates.TemplateResponse(
        request, "index.html",
        _ctx(request, all_forklifts=all_forklifts,
             **_forklift_context(db, q, sort),
             **_kit_context(db, kitq, kitsort, kitoem)),
    )


def _forklift_context(db: Session, q: str, sort: str) -> dict:
    """The Forklifts tab's list, for the page and for its HTMX partial.

    Shared for the same reason as _kit_context: the swapped markup has to be
    exactly what a full render produces, or filtering shows something the page
    itself would not."""
    if sort not in SORTS:
        sort = "oem"
    query = db.query(Forklift).order_by(*SORTS[sort])
    if q:
        like = f"%{q.lower()}%"
        query = query.filter(
            or_(
                Forklift.manufacturer.ilike(like),
                Forklift.series.ilike(like),
                Forklift.model.ilike(like),
                Forklift.fuel_type.ilike(like),
                Forklift.internal_serial.ilike(like),
            )
        )
    forklifts = query.limit(5000).all()

    # For the OEM view, group into OEM -> series -> [forklifts] (ordered).
    oem_groups: dict[str, dict[str, list]] = {}
    if sort == "oem":
        for f in forklifts:
            series = f.series or "(no series)"
            oem_groups.setdefault(f.manufacturer, {}).setdefault(series, []).append(f)
    return {"forklifts": forklifts, "oem_groups": oem_groups, "q": q, "sort": sort}


@app.get("/forklifts/list", response_class=HTMLResponse)
def forklift_list_partial(request: Request, q: str = "", sort: str = "oem",
                          db: Session = Depends(get_db)):
    """Just the Forklifts tab's body, for its filter to swap in place.

    Same reason as GET /kits/list: a reload put the scroll position back to the
    top, and restoring it afterwards did not hold. Nothing navigates now."""
    return templates.TemplateResponse(
        request, "partials/forklift_list.html",
        _ctx(request, oob=True, **_forklift_context(db, q, sort)),
    )


def _kit_context(db: Session, kitq: str, kitsort: str, kitoem: str = "") -> dict:
    """Everything the Kits tab renders, for the page and for the HTMX partial.

    Shared so the two cannot drift: the partial has to produce exactly what a
    full render would, or filtering would quietly show something different from
    what loading the page shows.
    """
    if kitsort not in kit_view.SORTS:
        kitsort = "oem"
    # Grouped by the TRUCK's OEM, because a salesperson arrives knowing the
    # brand of the machine in front of them.
    all_kit_rows = kit_view.kit_summaries(db, kitsort)
    # The dropdown's options come from the unfiltered rows; a stale `kitoem`
    # (a manufacturer no kit names any more) falls back to all of them rather
    # than rendering an empty page with no way out.
    kitoems = kit_view.oem_options(all_kit_rows)
    if kitoem and kitoem not in kitoems:
        kitoem = ""
    kit_rows = kit_view.by_oem(kit_view.search(all_kit_rows, kitq), kitoem)
    # The three sorts that read order records are identical to "sku" until a
    # record exists, so they stay out of the dropdown until one does. They are
    # still honoured here, and the attention banner links to kitsort=attention.
    kitsorts = (kit_view.SORTS if any(r.record_count for r in all_kit_rows)
                else {k: v for k, v in kit_view.SORTS.items()
                      if k in ("oem", "sku", kitsort)})
    unlinked = (db.query(SerialRecord)
                .filter(SerialRecord.status == "active",
                        SerialRecord.kit_id.is_(None))
                .count())
    return {
        "kit_rows": kit_rows,
        # Narrowed to the chosen manufacturer: `grouped_by_oem` lists a kit
        # under every OEM it fits, which would put Yale groups back on screen
        # after you asked for Hyster.
        "kit_groups": ({k: v for k, v in kit_view.grouped_by_oem(kit_rows).items()
                        if not kitoem or k == kitoem}
                       if kitsort == "oem" else {}),
        "kitsort": kitsort,
        "kitsorts": kitsorts,
        "kitq": kitq,
        "kitoem": kitoem,
        "kitoems": kitoems,
        "unlinked": unlinked,
        "needs_attention": sum(1 for r in all_kit_rows if r.attention),
    }


@app.get("/kits/list", response_class=HTMLResponse)
def kit_list_partial(request: Request, kitq: str = "", kitsort: str = "oem",
                     kitoem: str = "", db: Session = Depends(get_db)):
    """Just the Kits tab's body, for the filter to swap in place.

    The filter used to submit a GET and reload the whole page, which put the
    scroll position back to the top every time you touched a control.
    Remembering and restoring the position across that reload was tried twice
    and did not hold, so the page no longer navigates at all: there is nothing
    to restore when nothing moves.
    """
    return templates.TemplateResponse(
        request, "partials/kit_list.html",
        _ctx(request, oob=True, **_kit_context(db, kitq, kitsort, kitoem)),
    )


@app.get("/forklift/{fid}", response_class=HTMLResponse)
def detail(fid: int, request: Request, db: Session = Depends(get_db)):
    fk = db.get(Forklift, fid)
    if not fk:
        raise HTTPException(404, "Forklift not found")
    twins = fk.twins(db)
    return templates.TemplateResponse(request, "detail.html", _ctx(request, fk=fk, twins=twins))


@app.get("/about", response_class=HTMLResponse)
def about(request: Request):
    return templates.TemplateResponse(request, "about.html", _ctx(request))


# ----------------------------------------------------------------------------
# Web lookup -> review -> confirm-save
# ----------------------------------------------------------------------------
@app.post("/lookup", response_class=HTMLResponse)
def lookup(request: Request, query: str = Form(...), web: bool = Form(False),
           mode: str = Form(""), db: Session = Depends(get_db)):
    result = lookup_service.lookup(db, query, web=web, mode=mode)
    return templates.TemplateResponse(
        request, "partials/lookup_result.html", _ctx(request, result=result, query=query)
    )


def next_company_serial(db: Session) -> str:
    """Next FLT-xxxx serial: one past the highest currently in the database.
    Serials freed by deletes below the high-water mark are never reused, so
    old paperwork/kit links can't silently attach to a different machine."""
    import re

    top = 0
    for (s,) in db.query(Forklift.internal_serial).all():
        m = re.fullmatch(r"FLT-(\d+)", s or "")
        if m:
            top = max(top, int(m.group(1)))
    return f"FLT-{top + 1:04d}"


def _num(data: dict, key: str) -> float | None:
    """Parse an optional numeric form field; bad input becomes None."""
    val = data.get(key)
    try:
        return float(val) if val not in (None, "") else None
    except ValueError:
        return None


@app.post("/forklift", response_class=HTMLResponse)
async def create(request: Request, db: Session = Depends(get_db)):
    """Save a forklift after the user confirms the reviewed specs."""
    form = await request.form()
    data = {k: (v or None) for k, v in form.items()}

    def num(key):
        return _num(data, key)

    ys, ye = _num(data, "year_start"), _num(data, "year_end")
    fk = Forklift(
        manufacturer=data.get("manufacturer") or "Unknown",
        series=data.get("series"),
        model=data.get("model") or "Unknown",
        year_start=int(ys) if ys else None,
        year_end=int(ye) if ye else None,
        internal_serial=data.get("internal_serial") or None,
        capacity_kg=num("capacity_kg"),
        fuel_type=data.get("fuel_type"),
        chassis=data.get("chassis"),
        truck_class=data.get("truck_class"),
        source_url=data.get("source_url"),
        pdf_url=data.get("pdf_url"),
        notes=data.get("notes"),
        fetched_at=datetime.now(timezone.utc),
    )
    db.add(fk)
    db.flush()
    if not fk.internal_serial:
        fk.internal_serial = next_company_serial(db)
    db.commit()
    db.refresh(fk)
    return RedirectResponse(url=f"/forklift/{fk.id}", status_code=303)


@app.get("/forklift/{fid}/edit", response_class=HTMLResponse)
def edit_forklift_form(fid: int, request: Request, db: Session = Depends(get_db)):
    fk = db.get(Forklift, fid)
    if not fk:
        raise HTTPException(404, "Forklift not found")
    return templates.TemplateResponse(request, "edit_forklift.html", _ctx(request, fk=fk))


@app.post("/forklift/{fid}/edit", response_class=HTMLResponse)
async def edit_forklift(fid: int, request: Request, db: Session = Depends(get_db)):
    fk = db.get(Forklift, fid)
    if not fk:
        raise HTTPException(404, "Forklift not found")
    form = await request.form()
    data = {k: (v.strip() if isinstance(v, str) else v) or None for k, v in form.items()}

    # Company serial: blank keeps the current one; changes must stay unique.
    old_serial = fk.internal_serial
    new_serial = data.get("internal_serial") or old_serial
    if new_serial != old_serial:
        clash = (
            db.query(Forklift)
            .filter(Forklift.internal_serial == new_serial, Forklift.id != fid)
            .first()
        )
        if clash:
            return templates.TemplateResponse(
                request, "edit_forklift.html",
                _ctx(request, fk=fk,
                     error=f'Serial "{new_serial}" is already used by '
                           f"{clash.manufacturer} {clash.model}."),
            )

    fk.manufacturer = data.get("manufacturer") or fk.manufacturer
    fk.series = data.get("series")
    fk.model = data.get("model") or fk.model
    ys, ye = _num(data, "year_start"), _num(data, "year_end")
    fk.year_start = int(ys) if ys else None
    fk.year_end = int(ye) if ye else None
    fk.capacity_kg = _num(data, "capacity_kg")
    fk.fuel_type = data.get("fuel_type")
    fk.chassis = data.get("chassis")
    fk.truck_class = data.get("truck_class")
    fk.source_url = data.get("source_url")
    fk.pdf_url = data.get("pdf_url")
    fk.notes = data.get("notes")

    if new_serial != old_serial:
        fk.internal_serial = new_serial
        # Kit links are by forklift id (many-to-many), so they survive a
        # serial change automatically — nothing to update here.

    # An editor's edit invalidates a prior admin review -> back to Yellow.
    # An admin's own edit leaves the status as they set it.
    if (current_user(request) or {}).get("role") == "editor":
        fk.info_status = "yellow"
    db.commit()
    return RedirectResponse(url=f"/forklift/{fid}", status_code=303)


@app.post("/forklift/{fid}/delete")
def delete(fid: int, db: Session = Depends(get_db)):
    fk = db.get(Forklift, fid)
    if fk:
        db.delete(fk)
        db.commit()
    return RedirectResponse(url="/", status_code=303)


# ----------------------------------------------------------------------------
# Kits: products the company sells, linked many-to-many to forklift models
# ----------------------------------------------------------------------------
def _forklifts_from_ids(db: Session, ids: list[str]) -> list[Forklift]:
    """Resolve submitted forklift-id strings to Forklift rows (order preserved)."""
    out = []
    for raw in ids:
        raw = (raw or "").strip()
        if raw.isdigit():
            fk = db.get(Forklift, int(raw))
            if fk and fk not in out:
                out.append(fk)
    return out


def _sync_kit_links(db: Session, kit: Kit, ids: list[str], reviewer: str | None) -> None:
    """Set a kit's forklift connections from submitted ids, PRESERVING the tier of
    connections that remain (only new links are added as bronze; deselected are
    removed). Avoids resetting review tiers on an unrelated kit edit."""
    want = {f.id for f in _forklifts_from_ids(db, ids)}
    current = {link.forklift_id: link for link in kit.forklift_links}
    for fid, link in list(current.items()):
        if fid not in want:
            kit.forklift_links.remove(link)          # deselected -> drop
    for fid in want:
        if fid not in current:
            fk = db.get(Forklift, fid)
            kit.forklift_links.append(
                KitForklift(forklift=fk, tier="bronze", reviewed_by=reviewer))


@app.post("/kit")
async def create_kit(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    sku = (form.get("sku") or "").strip()
    if not sku:
        raise HTTPException(400, "SKU (part number) is required.")
    kit = Kit(
        sku=sku,
        name=(form.get("name") or "").strip() or None,
        notes=(form.get("notes") or "").strip() or None,
    )
    db.add(kit)
    reviewer = (current_user(request) or {}).get("email")
    _sync_kit_links(db, kit, form.getlist("forklift_ids"), reviewer)
    db.commit()
    return RedirectResponse(url="/#kits", status_code=303)


# ----------------------------------------------------------------------------
# Kit-centric views. The kit is the spine now: these answer "which kit does
# this truck need", where the older routes answer "what do we know about this
# truck". See CLAUDE.md, "Fitment keyed on serials".
# ----------------------------------------------------------------------------
@app.get("/kits")
def kit_list_redirect():
    """The kit list lives in the Kits tab on the home page -- there is one kit
    list, not two. Kept as a redirect so older links and bookmarks still land."""
    return RedirectResponse(url="/#kits", status_code=307)


@app.get("/kit/{kid}", response_class=HTMLResponse)
def kit_detail(kid: int, request: Request, db: Session = Depends(get_db)):
    kit = db.get(Kit, kid)
    if not kit:
        raise HTTPException(404, "Kit not found")
    blocks = kit_view.kit_models(db, kit)
    return templates.TemplateResponse(
        request, "kit_detail.html",
        _ctx(request, kit=kit, blocks=blocks,
             superseded=[r for r in kit.serial_records if r.status != "active"]),
    )


@app.get("/fit", response_class=HTMLResponse)
def fit_page(request: Request, oem: str = "", model: str = "", serial: str = "",
             db: Session = Depends(get_db)):
    """The salesperson's lookup. A GET so a result can be sent to someone."""
    oems = [row[0] for row in db.query(KitFitment.manufacturer)
            .distinct().order_by(KitFitment.manufacturer).all()]
    result = None
    if oem and model:
        result = _fit_result(db, oem, model, serial)
    return templates.TemplateResponse(
        request, "fit.html",
        _ctx(request, oems=oems, oem=oem, model=model, serial=serial, result=result),
    )


@app.post("/fit", response_class=HTMLResponse)
def fit_lookup(request: Request, oem: str = Form(""), model: str = Form(""),
               serial: str = Form(""), db: Session = Depends(get_db)):
    """The same lookup over HTMX, for the result panel alone."""
    return templates.TemplateResponse(
        request, "partials/fit_result.html",
        _ctx(request, result=_fit_result(db, oem, model, serial)),
    )


def _fit_result(db: Session, oem: str, model: str, serial: str) -> dict:
    """Everything the result panel needs, including why it is empty."""
    oem, model, serial = oem.strip(), model.strip(), serial.strip()
    if not oem or not model:
        return {"error": "Pick a truck manufacturer and type a model."}

    hits = fitment.kits_for(db, oem, model, serial or None)
    note = None
    if serial and not serials.scheme_is_ordered(oem):
        # Say this before the results, not after: it changes how every verdict
        # below should be read.
        note = serials.explain(oem)
    return {
        "oem": oem, "model": model, "serial": serial,
        "hits": hits,
        "quotable": fitment.confirmed(hits),
        "unconfirmed": [h for h in hits if h.verdict == fitment.UNCONFIRMED],
        "excluded": [h for h in hits if h.verdict == fitment.EXCLUDED],
        "scheme_note": note,
        "records": fitment.records_for(db, oem, model, serial or None),
    }


@app.get("/records", response_class=HTMLResponse)
def record_list(request: Request, db: Session = Depends(get_db)):
    """Order records, newest first, with the form for typing one in.

    The CSV importer is the bulk path; this is the one-off a clerk types when a
    single kit ships. Both go through app/serial_intake.py so they cannot
    disagree about what a valid record is.
    """
    records = (db.query(SerialRecord)
               .order_by(SerialRecord.recorded_at.desc(), SerialRecord.id.desc())
               .limit(500).all())
    oems = [row[0] for row in db.query(KitFitment.manufacturer)
            .distinct().order_by(KitFitment.manufacturer).all()]
    return templates.TemplateResponse(
        request, "records.html",
        _ctx(request, records=records, oems=oems,
             total=db.query(SerialRecord).count()),
    )


@app.post("/record")
def create_record(request: Request, part_number: str = Form(""),
                  manufacturer: str = Form(""), model: str = Form(""),
                  serial: str = Form(""), customer: str = Form(""),
                  location: str = Form(""), order_ref: str = Form(""),
                  note: str = Form(""), db: Session = Depends(get_db)):
    row = serial_intake.judge(db, 0, {
        "part_number": part_number, "manufacturer": manufacturer,
        "model": model, "serial": serial, "customer": customer,
        "location": location, "order_ref": order_ref, "note": note,
    })
    if row.errors:
        raise HTTPException(400, "; ".join(row.errors))
    if row.duplicate_of is not None:
        # Already on record. Not an error -- the clerk is told, not scolded.
        return RedirectResponse(url="/records?dup=1", status_code=303)

    recorded_by = (current_user(request) or {}).get("email")
    db.add(serial_intake.to_record(row, recorded_by))
    db.commit()
    # The record changes what the derived ranges say, so rebuild them now
    # rather than leaving the kit pages stale until someone runs the script.
    fitment_derive.apply(db)
    return RedirectResponse(url="/records?saved=1", status_code=303)


# ----------------------------------------------------------------------------
# Bulk intake (admin only -- enforced by the auth_guard middleware)
#
# A thin door onto app/serial_intake.py. Every judgement about what a valid
# record is -- required fields, duplicate identity, whether a serial can be
# placed -- stays in that module, so this page and import_serials.py cannot
# drift apart about it.
# ----------------------------------------------------------------------------

# The sample is the flagship case from CLAUDE.md -- GP40K at serial 05000 is
# the truck that resolves to MCA1 -- so pasting it unchanged produces a row
# that actually links to a kit rather than a warning.
#
# `Dallas, TX` is quoted because it holds a comma. That is on purpose: it is
# the shape that breaks a naive importer, and showing it here is cheaper than
# explaining it.
_IMPORT_SAMPLE = """Part number,Truck manufacturer,Model,Serial,Customer,Location
174-MCA1-00G05-01,CAT/Mitsubishi,GP40K,05000,Acme Freight,"Dallas, TX"
"""


@app.get("/import", response_class=HTMLResponse)
def import_form(request: Request):
    return templates.TemplateResponse(
        request, "import.html", _ctx(request, sample=_IMPORT_SAMPLE))


@app.post("/import/preview", response_class=HTMLResponse)
async def import_preview(request: Request, pasted: str = Form(""),
                         sheet: UploadFile | None = File(None),
                         db: Session = Depends(get_db)):
    """Judge a pasted sheet and show what would happen. Writes nothing."""
    text = pasted
    if sheet is not None and sheet.filename:
        raw = await sheet.read()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            # Excel's "CSV (Comma delimited)" on a Windows box is cp1252, and
            # a customer name with an accent in it is not a reason to fail.
            text = raw.decode("cp1252", errors="replace")
    if not text.strip():
        return templates.TemplateResponse(
            request, "import.html",
            _ctx(request, sample=_IMPORT_SAMPLE,
                 error="Nothing to read — paste a sheet or choose a file."))
    report = serial_intake.read_csv(db, text)
    return templates.TemplateResponse(
        request, "import.html",
        _ctx(request, sample=_IMPORT_SAMPLE, report=report, text=text))


@app.post("/import/commit")
def import_commit(request: Request, text: str = Form(""),
                  db: Session = Depends(get_db)):
    """Write the rows the preview showed as writable.

    The text is re-parsed here rather than carried over from the preview as
    parsed rows. Nothing is stashed server-side between the two requests, and
    the duplicate check runs again against the database as it stands now --
    so a record someone else added in between is still caught.
    """
    if not text.strip():
        return RedirectResponse(url="/import", status_code=303)
    report = serial_intake.read_csv(db, text)
    written = serial_intake.commit(
        db, report, (current_user(request) or {}).get("email"))
    if written:
        # Same reason as the single-record form: the ranges are derived from
        # these rows, so rebuild now rather than leave the kit pages stale.
        fitment_derive.apply(db)
    return RedirectResponse(
        url=f"/records?imported={len(written)}", status_code=303)


@app.post("/record/{rid}/supersede")
def supersede_record(rid: int, request: Request, db: Session = Depends(get_db)):
    """Retire a record without deleting it.

    The derived ranges are rebuilt FROM these rows, so deleting one would
    rewrite history with nothing left to show what changed. A superseded row
    keeps its data and stops counting.
    """
    rec = db.get(SerialRecord, rid)
    if not rec:
        raise HTTPException(404, "Record not found")
    rec.status = "superseded"
    db.commit()
    fitment_derive.apply(db)
    return RedirectResponse(url="/records", status_code=303)


@app.post("/record/{rid}/restore")
def restore_record(rid: int, request: Request, db: Session = Depends(get_db)):
    """Undo a supersede: the record counts again.

    Superseding is reversible precisely because it is not a delete -- the row
    kept all its data, so putting it back is a status change and a re-derive,
    with nothing to reconstruct. `superseded_by_id` is cleared too: a record
    that is active again is not standing behind a replacement.
    """
    rec = db.get(SerialRecord, rid)
    if not rec:
        raise HTTPException(404, "Record not found")
    if rec.status == "active":
        # Already active -- nothing to undo, and re-deriving would be noise.
        return RedirectResponse(url="/records", status_code=303)
    rec.status = "active"
    rec.superseded_by_id = None
    db.commit()
    fitment_derive.apply(db)
    return RedirectResponse(url="/records", status_code=303)


@app.get("/kit/{kid}/edit", response_class=HTMLResponse)
def edit_kit_form(kid: int, request: Request, db: Session = Depends(get_db)):
    kit = db.get(Kit, kid)
    if not kit:
        raise HTTPException(404, "Kit not found")
    all_forklifts = db.query(Forklift).order_by(Forklift.manufacturer, Forklift.model).all()
    return templates.TemplateResponse(
        request, "edit_kit.html", _ctx(request, kit=kit, all_forklifts=all_forklifts)
    )


@app.post("/kit/{kid}/edit")
async def edit_kit(kid: int, request: Request, db: Session = Depends(get_db)):
    kit = db.get(Kit, kid)
    if not kit:
        raise HTTPException(404, "Kit not found")
    form = await request.form()
    sku = (form.get("sku") or "").strip()
    if not sku:
        raise HTTPException(400, "SKU (part number) is required.")
    kit.sku = sku
    kit.name = (form.get("name") or "").strip() or None
    kit.notes = (form.get("notes") or "").strip() or None
    reviewer = (current_user(request) or {}).get("email")
    _sync_kit_links(db, kit, form.getlist("forklift_ids"), reviewer)
    db.commit()
    return RedirectResponse(url="/#kits", status_code=303)


@app.post("/kit/{kid}/delete")
def delete_kit(kid: int, db: Session = Depends(get_db)):
    kit = db.get(Kit, kid)
    if kit:
        db.delete(kit)
        db.commit()
    return RedirectResponse(url="/#kits", status_code=303)


# ----------------------------------------------------------------------------
# Review workflow (admin only — enforced by auth_guard)
# ----------------------------------------------------------------------------
@app.post("/forklift/{fid}/status")
def set_forklift_status(fid: int, status: str = Form(...), db: Session = Depends(get_db)):
    """Set a forklift's info status: green | yellow | red."""
    fk = db.get(Forklift, fid)
    if not fk:
        raise HTTPException(404, "Forklift not found")
    if status in ("green", "yellow", "red"):
        fk.info_status = status
        db.commit()
    return RedirectResponse(url=f"/forklift/{fid}", status_code=303)


@app.post("/connection/{kit_id}/{forklift_id}/tier")
def set_connection_tier(kit_id: int, forklift_id: int, request: Request,
                        tier: str = Form(...), technician_name: str = Form(""),
                        install_date: str = Form(""), return_to: str = Form("/#kits"),
                        db: Session = Depends(get_db)):
    """Set a kit↔forklift connection's tier. Gold requires technician + date."""
    link = db.get(KitForklift, (kit_id, forklift_id))
    if not link:
        raise HTTPException(404, "Connection not found")
    if tier not in ("bronze", "silver", "gold"):
        raise HTTPException(400, "Invalid tier")
    if tier == "gold" and not (technician_name.strip() and install_date.strip()):
        raise HTTPException(400, "Gold requires a technician name and install date.")
    link.tier = tier
    link.reviewed_by = (current_user(request) or {}).get("email")
    link.technician_name = technician_name.strip() or None if tier == "gold" else None
    link.install_date = install_date.strip() or None if tier == "gold" else None
    db.commit()
    return RedirectResponse(url=return_to or "/#kits", status_code=303)


# ----------------------------------------------------------------------------
# User management (admin only; enforced by the auth_guard middleware)
# ----------------------------------------------------------------------------
@app.get("/users", response_class=HTMLResponse)
def users_page(request: Request, db: Session = Depends(get_db)):
    users = db.query(User).order_by(User.role, User.email).all()
    return templates.TemplateResponse(request, "users.html", _ctx(request, users=users))


@app.post("/users/{uid}/role")
def set_user_role(uid: int, request: Request, role: str = Form(...),
                  db: Session = Depends(get_db)):
    user = db.get(User, uid)
    me = current_user(request) or {}
    if user and role in ("admin", "viewer"):
        # Don't let an admin demote themselves (avoid locking out the last admin).
        if user.email == me.get("email") and role != "admin":
            raise HTTPException(400, "You cannot remove your own admin role.")
        user.role = role
        db.commit()
    return RedirectResponse(url="/users", status_code=303)


@app.post("/users/{uid}/delete")
def delete_user(uid: int, request: Request, db: Session = Depends(get_db)):
    user = db.get(User, uid)
    me = current_user(request) or {}
    if user and user.email != me.get("email"):
        db.delete(user)
        db.commit()
    return RedirectResponse(url="/users", status_code=303)


# ----------------------------------------------------------------------------
# PDF on request: link + live download, plus optional permanent archive
# ----------------------------------------------------------------------------
@app.get("/forklift/{fid}/pdf")
def get_pdf(fid: int, db: Session = Depends(get_db)):
    """Serve the locally archived PDF if saved; otherwise redirect the browser to
    the spec-sheet link. We never proxy remote content as a PDF — many sources
    403 the server or return HTML, which would produce a broken 'PDF'. The
    browser handles the real link (PDF or page) directly."""
    fk = db.get(Forklift, fid)
    if not fk:
        raise HTTPException(404, "Forklift not found")

    if fk.pdf_path and (PDF_DIR / Path(fk.pdf_path).name).exists():
        path = PDF_DIR / Path(fk.pdf_path).name
        return Response(path.read_bytes(), media_type="application/pdf")

    target = fk.pdf_url or fk.source_url
    if not target:
        raise HTTPException(404, "No spec-sheet link on this record.")
    return RedirectResponse(target, status_code=307)


@app.post("/forklift/{fid}/archive-pdf")
def archive_pdf(fid: int, db: Session = Depends(get_db)):
    """Save a permanent local copy of the PDF for this record."""
    fk = db.get(Forklift, fid)
    if not fk:
        raise HTTPException(404, "Forklift not found")
    target = fk.pdf_url or fk.source_url
    if not target:
        raise HTTPException(404, "No PDF or source link on this record.")
    try:
        r = httpx.get(target, follow_redirects=True, timeout=30)
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Could not fetch the PDF: {e}")

    fname = f"{fid}_{fk.manufacturer}_{fk.model}.pdf".replace(" ", "_").replace("/", "-")
    (PDF_DIR / fname).write_bytes(r.content)
    fk.pdf_path = fname
    db.commit()
    return RedirectResponse(url=f"/forklift/{fid}", status_code=303)


# ----------------------------------------------------------------------------
# Plain-English question -> safe SQL -> answer
# ----------------------------------------------------------------------------
@app.post("/ask", response_class=HTMLResponse)
def ask(request: Request, question: str = Form(...), db: Session = Depends(get_db)):
    if not settings.ai_enabled:
        result = nl_query.NLQueryResult(
            question=question,
            error="AI is disabled. Add ANTHROPIC_API_KEY to .env to enable questions.",
        )
    else:
        result = nl_query.ask(db, question)
    return templates.TemplateResponse(
        request, "partials/ask_result.html", _ctx(request, result=result)
    )
