"""FastAPI-Oberfläche: ``statista web`` bzw. Dienst ``ui`` in docker-compose (Port 8080)."""

from __future__ import annotations

import logging
import os
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import eurostat
from ..errors import GenesisError
from ..live import LiveData
from ..sources import GENESIS_DATABASES, GENESIS_FILTERS, SOURCES, grouped, open_client
from ..state import FetchLog
from ..storage import RawStore
from .worker import DATABASE_LABELS, Scheduler, Task, Worker, free_disk_gb

log = logging.getLogger("statista.web")
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
STATIC_DIR = Path(__file__).parent / "static"
TABLE_CODE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._*-]{0,40}$")
FILTER_FIELDS = GENESIS_FILTERS  # alle Filter, die irgendeine Quelle kennt
CRON_PRESETS = [
    ("0 3 * * *", "täglich 03:00"),
    ("0 3 * * 1", "montags 03:00"),
    ("0 3 1 * *", "am 1. des Monats 03:00"),
    ("0 */6 * * *", "alle 6 Stunden"),
]


def _fmt_bytes(n: Any) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


LOCAL_TZ = ZoneInfo(os.environ.get("TZ") or "Europe/Berlin")
FILTER_LABELS = {
    "startyear": "Ab Jahr", "endyear": "Bis Jahr", "timeslices": "Letzte n Zeitscheiben",
    "regionalvariable": "Regionalmerkmal", "regionalkey": "Regionalschlüssel",
    "classifyingvariable1": "Merkmal 1", "classifyingkey1": "Ausprägung 1",
    "classifyingvariable2": "Merkmal 2", "classifyingkey2": "Ausprägung 2",
}


def _fmt_dt(value: Any) -> str:
    if not value:
        return "–"
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(LOCAL_TZ).strftime("%d.%m.%Y %H:%M")
    return str(value)


TEMPLATES.env.filters["bytes"] = _fmt_bytes
TEMPLATES.env.filters["dt"] = _fmt_dt
TEMPLATES.env.globals["DB_LABELS"] = DATABASE_LABELS
TEMPLATES.env.globals["DATABASES"] = list(SOURCES)
TEMPLATES.env.globals["GENESIS_DATABASES"] = list(GENESIS_DATABASES)
TEMPLATES.env.globals["EUROSTAT_THEMES"] = eurostat.THEMES
TEMPLATES.env.globals["FILTER_LABELS"] = FILTER_LABELS
TEMPLATES.env.globals["SOURCES"] = SOURCES
TEMPLATES.env.globals["SOURCE_GROUPS"] = grouped()


VARIABLE_KINDS = {
    "Wert": ("Wertmerkmal", "accent", "die eigentlichen Zahlen"),
    "räumlich": ("Regionalmerkmal", "info", "filterbar über Regionalmerkmal/-schlüssel"),
    "zeitlich": ("Zeitmerkmal", "", "Unterteilung innerhalb des Jahres"),
    "zeitidentifizierend": ("Zeitmerkmal", "", "filterbar über Ab/Bis Jahr"),
    "sachlich": ("Sachmerkmal", "muted", "filterbar über Merkmal/Ausprägung"),
}
POSITIONS = {"Head": "Kopf", "Columns": "Spalte", "Rows": "Zeile"}


def _structure_variables(meta: dict[str, Any]) -> list[dict[str, Any]]:
    """Alle Merkmale aus ``Structure`` (Kopf, Spalten, Zeilen) in Reihenfolge, ohne Dubletten."""
    found: dict[str, dict[str, Any]] = {}

    def walk(node: Any, position: str) -> None:
        if isinstance(node, list):
            for n in node:
                walk(n, position)
            return
        if not isinstance(node, dict):
            return
        if node.get("Type") == "Merkmal" and node.get("Code") and node["Code"] not in found:
            found[node["Code"]] = {"code": node["Code"], "content": node.get("Content"),
                                   "values": node.get("Values"), "position": position}
        walk(node.get("Structure"), position)

    structure = (meta or {}).get("Structure") or {}
    for key, label in POSITIONS.items():
        walk(structure.get(key), label)
    return list(found.values())


TEMPLATES.env.globals["VARIABLE_KINDS"] = VARIABLE_KINDS


def _filters(form: Any, databases: list[str]) -> dict[str, str]:
    """Ausgefüllte Filter, aber nur solche, die alle gewählten Quellen kennen."""
    allowed = set(FILTER_FIELDS)
    for db in databases:
        allowed &= set(SOURCES[db].filters)
    params = {f: str(form.get(f)).strip() for f in FILTER_FIELDS if f in allowed and str(form.get(f) or "").strip()}
    if params.get("startyear") == "1900":  # Standard = ganze Zeitreihe, kein Filter
        del params["startyear"]
    return params


def _split_codes(raw: str) -> list[str]:
    codes = [c.strip() for c in re.split(r"[\s,;]+", raw or "") if c.strip()]
    bad = [c for c in codes if not TABLE_CODE.match(c) or "*" in c]
    if bad:
        raise HTTPException(400, f"Ungültige Tabellencodes: {', '.join(bad)}")
    return list(dict.fromkeys(codes))


def create_app(worker: Worker | None = None, scheduler: Scheduler | None = None,
               state_factory: Callable[[], FetchLog] = FetchLog,
               store_factory: Callable[[], RawStore] = RawStore,
               client_factory: Callable[[str], Any] = open_client,
               start_background: bool = True, live: LiveData | None = None) -> FastAPI:
    worker = worker or Worker(store_factory, state_factory, client_factory)
    live = live or LiveData()
    scheduler = scheduler or Scheduler(worker, state_factory)
    meta_cache: dict[tuple[str, str], tuple[float, Any]] = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_background:
            with state_factory() as state:
                state.migrate()
                state.mark_orphaned_runs()
            worker.start()
            scheduler.start()
        yield
        if start_background:
            scheduler.shutdown()

    app = FastAPI(title="statista", lifespan=lifespan)
    app.state.worker = worker
    app.state.scheduler = scheduler
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def render(request: Request, name: str, **ctx: Any) -> HTMLResponse:
        ctx.setdefault("worker", worker)
        ctx.setdefault("flash", request.query_params.get("msg"))
        return TEMPLATES.TemplateResponse(request, name, ctx)

    def back(url: str, msg: str | None = None) -> RedirectResponse:
        if msg:
            url += ("&" if "?" in url else "?") + urlencode({"msg": msg})
        return RedirectResponse(url, status_code=303)

    # ------------------------------------------------------------ übersicht
    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        with state_factory() as state:
            run_id = worker.current_run()
            return render(request, "dashboard.html",
                          current_run=state.run(str(run_id)) if run_id else None,
                          runs=state.runs(10), storage=state.storage_summary(),
                          catalog=state.catalog_stats(), schedules=state.schedules(),
                          scheduler=scheduler, free_gb=free_disk_gb(),
                          stored_gb=worker.stored_gb(max_age=0), max_gb=worker.max_storage_gb,
                          silver=state.silver_summary() if hasattr(state, "silver_summary") else None,
                          silver_auto=getattr(worker, "silver_auto", False),
                          last_silver=getattr(worker, "last_silver", None))

    @app.post("/silver")
    def run_silver():
        worker.submit(Task("silver", []))
        return back("/", "Übernahme in die Silver-Schicht eingereiht.")

    @app.post("/aufgaben/abbrechen")
    def cancel():
        worker.cancel_current()
        return back("/", "Abbruch angefordert. Die laufende Tabelle wird noch fertig geholt.")

    @app.post("/aufgaben/{task_id}/entfernen")
    def remove(task_id: str):
        worker.remove_pending(task_id)
        return back("/", "Aufgabe aus der Warteschlange entfernt.")

    # --------------------------------------------------------------- quellen
    @app.get("/quellen", response_class=HTMLResponse)
    def sources_page(request: Request):
        with state_factory() as state:
            storage = {s["database"]: s for s in state.storage_summary()}
            catalog = {c["database"]: c for c in state.catalog_stats()}
            datasets = {db: state.search_catalog(db, "") for db, s in SOURCES.items() if s.kind != "genesis"}
        return render(request, "sources.html", storage=storage, catalog=catalog, datasets=datasets)

    @app.post("/quellen/{db}/import")
    async def source_import(request: Request, db: str):
        """Eine Quelle aktualisieren, mit genau den Optionen, die sie kennt."""
        if db not in SOURCES:
            raise HTTPException(404)
        source, form = SOURCES[db], await request.form()
        months = max(1, min(int(form.get("months") or 3), 120))
        force = bool(form.get("force"))
        codes = _split_codes(" ".join(str(v) for v in form.getlist("codes")))
        if source.kind == "datensaetze" and form.get("action") == "auswahl":
            if not codes:
                return back("/quellen", "Keinen Datensatz ausgewählt.")
            task = worker.submit(Task("tables", [db], tables={db: codes}, params=_filters(form, [db])))
        else:
            parts = [str(t) for t in form.getlist("themes")] + [str(form.get("selection") or "").strip()]
            selection = ",".join(p for p in parts if p) if source.selection_hint else ""
            task = worker.submit(Task("modified", [db], months=months, selection=selection, force=force))
        return back("/quellen", f"Eingereiht: {task.describe()}")

    # -------------------------------------------------------------- katalog
    @app.get("/tabellen", response_class=HTMLResponse)
    def tables(request: Request, q: str = "", db: str = "", live: int = 0):
        rows: list[dict[str, Any]] = []
        error = None
        if live and q:
            if db not in SOURCES:
                raise HTTPException(400, "Für die Live-Suche eine Datenbank wählen")
            selection = q if "*" in q else f"{q}*"
            try:
                with client_factory(db) as client:
                    rows = [{"database": db, "code": t.get("Code"), "content": t.get("Content"),
                             "time_range": t.get("Time")} for t in client.tables(selection, pagelength=500)]
            except (GenesisError, Exception) as exc:  # noqa: BLE001 - Anzeige im UI
                error = f"Live-Suche fehlgeschlagen: {exc}"
        else:
            with state_factory() as state:
                rows = state.search_catalog(db or None, q) if (q or db) else []
                catalog = state.catalog_stats()
            if not catalog:
                error = "Der Tabellenkatalog ist noch leer. Lade ihn einmal (dauert einige Minuten) oder nutze die Live-Suche."
        return render(request, "tables.html", rows=rows, q=q, db=db, live=live, error=error)

    @app.post("/katalog/aktualisieren")
    def refresh_catalog(databases: list[str] = Form(default=list(SOURCES))):
        worker.submit(Task("catalog", [d for d in databases if d in SOURCES]))
        return back("/", "Katalog-Aktualisierung eingereiht.")

    def cached(key: tuple[str, ...], loader: Callable[[], Any]) -> Any:
        hit = meta_cache.get(key)  # type: ignore[arg-type]
        if hit and time.monotonic() - hit[0] < 3600:
            return hit[1]
        value = loader()
        meta_cache[key] = (time.monotonic(), value)  # type: ignore[index]
        return value

    @app.get("/tabellen/{db}/{code}", response_class=HTMLResponse)
    def table_detail(request: Request, db: str, code: str):
        if db not in SOURCES or not TABLE_CODE.match(code):
            raise HTTPException(404)
        if SOURCES[db].kind != "genesis":
            return dataset_detail(request, db, code.lower())
        meta, statistic, variables, error = None, None, [], None
        try:
            with client_factory(db) as client:
                meta = cached((db, "table", code), lambda: client.metadata("table", code))
                variables = _structure_variables(meta)
                for v in variables:
                    try:
                        info = cached((db, "variable", v["code"]), lambda: client.metadata("variable", v["code"]))
                    except Exception:  # noqa: BLE001 - Merkmal ohne Metadaten
                        info = {}
                    v["type"] = info.get("Type")
                    v["information"] = (info.get("Information") or "").strip()
                    v["count"] = info.get("Values") if str(info.get("Values") or "") not in ("", "-1") else None
                stat_code = (((meta or {}).get("Structure") or {}).get("Head") or {}).get("Code") or code.split("-")[0]
                try:
                    statistic = cached((db, "statistic", stat_code), lambda: client.metadata("statistic", stat_code))
                except Exception:  # noqa: BLE001
                    statistic = None
        except Exception as exc:  # noqa: BLE001
            error = f"Metadaten nicht abrufbar: {exc}"
        with state_factory() as state:
            history = state.fetches(database=db, table=code, limit=50)
            history = [h for h in history if h["table_code"] == code]
        return render(request, "table_detail.html", db=db, code=code, meta=meta, error=error,
                      statistic=statistic, variables=variables, history=history,
                      filter_fields=FILTER_FIELDS)

    def dataset_detail(request: Request, db: str, code: str) -> HTMLResponse:
        """Quellen ohne GENESIS-Metadaten: Eurostat, Weekly Oil Bulletin, EIA."""
        with state_factory() as state:
            entry = state.catalog_entry(db, code)
            history = [h for h in state.fetches(database=db, table=code, limit=50) if h["table_code"] == code]
        return render(request, "dataset_detail.html", db=db, code=code, entry=entry, history=history,
                      source=SOURCES[db], max_values=eurostat.MAX_VALUES,
                      excerpt=eurostat.DATASET_KEYS.get(code) if db == eurostat.DATABASE else None)

    @app.get("/merkmale/{db}/{code}", response_class=HTMLResponse)
    def variable_values(request: Request, db: str, code: str, tabelle: str = ""):
        if db not in GENESIS_DATABASES or not TABLE_CODE.match(code):
            raise HTTPException(404)
        error, info, values = None, {}, []
        try:
            with client_factory(db) as client:
                info = cached((db, "variable", code), lambda: client.metadata("variable", code))
                values = cached((db, "values", code),
                                lambda: client.catalogue("values2variable", name=code, pagelength=2500))
        except Exception as exc:  # noqa: BLE001
            error = f"Ausprägungen nicht abrufbar: {exc}"
        return render(request, "variable.html", db=db, code=code, info=info, values=values,
                      error=error, table=tabelle if TABLE_CODE.match(tabelle or "x") else "")

    # ---------------------------------------------------------------- abruf
    @app.post("/abruf")
    async def fetch(request: Request):
        form = await request.form()
        default_db = str(form.get("db", ""))
        tables: dict[str, list[str]] = {}
        for raw in form.getlist("codes"):  # „db|code“ bei Treffern aus mehreren Quellen
            db, _, codes = str(raw).rpartition("|") if "|" in str(raw) else (default_db, "", str(raw))
            if db not in SOURCES:
                raise HTTPException(400, "Unbekannte Datenbank")
            tables.setdefault(db, []).extend(_split_codes(codes))
        if not any(tables.values()):
            return back(str(form.get("back") or "/tabellen"), "Keine Tabelle ausgewählt.")
        task = worker.submit(Task("tables", list(tables), tables=tables, params=_filters(form, list(tables))))
        return back("/", f"Abruf eingereiht: {task.describe()}")

    @app.post("/import")
    def run_import(databases: list[str] = Form(default=[]), months: int = Form(3),
                   selection: str = Form(""), force: bool = Form(False)):
        dbs = [d for d in databases if d in SOURCES]
        if not dbs:
            return back("/", "Keine Quelle ausgewählt.")
        task = worker.submit(Task("modified", dbs, months=max(1, min(months, 120)),
                                  selection=selection.strip(), force=force))
        return back("/", f"Import eingereiht: {task.describe()}")

    # ----------------------------------------------------------------- daten
    @app.get("/daten", response_class=HTMLResponse)
    def data(request: Request, db: str = "", q: str = "", status: str = "ok"):
        with state_factory() as state:
            rows = state.fetches(database=db or None, table=q or None, status=status or None, limit=500)
            summary = state.storage_summary()
        return render(request, "data.html", rows=rows, db=db, q=q, status=status, summary=summary)

    @app.get("/daten/{fetch_id}/download")
    def download(fetch_id: int):
        with state_factory() as state:
            row = state.fetch(fetch_id)
        if not row or not row.get("s3_key"):
            raise HTTPException(404)
        content, ctype = store_factory().get(row["s3_key"])
        filename = row["s3_key"].rsplit("/", 1)[-1]
        return Response(content, media_type=ctype,
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"})

    # ---------------------------------------------------------------- läufe
    @app.get("/laeufe", response_class=HTMLResponse)
    def runs(request: Request):
        with state_factory() as state:
            return render(request, "runs.html", runs=state.runs(200))

    @app.get("/laeufe/{run_id}", response_class=HTMLResponse)
    def run_detail(request: Request, run_id: str, status: str = ""):
        with state_factory() as state:
            run = state.run(run_id)
            if not run:
                raise HTTPException(404)
            rows = state.fetches(run_id=run_id, status=status or None, limit=5000)
        return render(request, "run_detail.html", run=run, rows=rows, status=status,
                      is_current=str(worker.current_run()) == run_id)

    # ------------------------------------------------------------ zeitpläne
    @app.get("/jobs", response_class=HTMLResponse)
    def schedules(request: Request):
        with state_factory() as state:
            items = state.schedules()
        return render(request, "schedules.html", schedules=items, scheduler=scheduler,
                      presets=CRON_PRESETS, filter_fields=FILTER_FIELDS)

    @app.post("/jobs")
    async def create_schedule(request: Request):
        form = await request.form()
        name = str(form.get("name") or "").strip() or "Import"
        cron = str(form.get("cron_custom") or "").strip() or str(form.get("cron") or "").strip()
        mode = str(form.get("mode") or "modified")
        if mode not in {"modified", "tables", "catalog"}:
            raise HTTPException(400, "Unbekannter Modus")
        dbs = [d for d in form.getlist("databases") if d in SOURCES]
        if not dbs:
            return back("/jobs", "Mindestens eine Datenbank wählen.")
        try:
            Scheduler.validate(cron, scheduler.tz)
        except ValueError as exc:
            return back("/jobs", f"Ungültiger Zeitplan „{cron}“: {exc}")
        tables = _split_codes(str(form.get("tables") or "")) if mode == "tables" else []
        if mode == "tables" and not tables:
            return back("/jobs", "Für „feste Tabellen“ mindestens einen Tabellencode angeben.")
        params = _filters(form, dbs)
        months = int(form.get("months") or 3)
        with state_factory() as state:
            state.add_schedule(name=name, cron=cron, mode=mode, databases=dbs, months=months,
                               selection=str(form.get("selection") or "").strip(), tables=tables, params=params)
        scheduler.reload()
        return back("/jobs", f"Zeitplan „{name}“ angelegt.")

    @app.post("/jobs/{schedule_id}/umschalten")
    def toggle_schedule(schedule_id: int):
        with state_factory() as state:
            s = state.schedule(schedule_id)
            if not s:
                raise HTTPException(404)
            state.set_schedule_enabled(schedule_id, not s["enabled"])
        scheduler.reload()
        return back("/jobs")

    @app.post("/jobs/{schedule_id}/ausfuehren")
    def run_schedule(schedule_id: int):
        task = scheduler.fire(schedule_id)
        if task is None:
            raise HTTPException(404)
        return back("/", f"Eingereiht: {task.describe()}")

    @app.post("/jobs/{schedule_id}/loeschen")
    def delete_schedule(schedule_id: int):
        with state_factory() as state:
            state.delete_schedule(schedule_id)
        scheduler.reload()
        return back("/jobs", "Zeitplan gelöscht.")

    # ----------------------------------------------------------------- live
    @app.get("/live", response_class=HTMLResponse)
    def live_page(request: Request):
        return render(request, "live.html")

    @app.get("/api/live/{panel}")
    def api_live(panel: str, zone: str = ""):
        try:
            return live.get(panel, zone if panel == "strompreis" else "")
        except KeyError:
            raise HTTPException(404, f"unbekannte Kachel {panel!r}") from None

    @app.get("/api/status")
    def api_status():
        return {
            "current": worker.current.describe() if worker.current else None,
            "run_id": str(worker.current_run()) if worker.current_run() else None,
            "pending": [t.describe() for t in worker.pending],
            "last_error": worker.last_error,
        }

    return app


def main(host: str = "0.0.0.0", port: int = 8080) -> None:  # pragma: no cover
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    uvicorn.run(create_app(), host=host, port=port)
