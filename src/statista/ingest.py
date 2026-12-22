"""Rohdaten-Import: geänderte Tabellen finden, unverändert in S3 ablegen, Status in Postgres.

Ablauf je Datenbank:

1. ``catalogue/modifieddata`` seit ``since`` liefert aktualisierte Statistiken und neue Tabellen.
2. ``catalogue/tables2statistic`` löst jede Statistik in ihre Tabellen auf.
3. Jede Tabelle wird als Flatfile-CSV (``data/tablefile``, ``ffcsv``) geholt und so,
   wie der Server sie liefert (meist ZIP), in den Bucket ``raw`` geschrieben.
   Zu große Tabellen gehen als Auftrag (``job=true``) raus; die Ergebnisse werden
   am Ende gesammelt abgeholt.

Bereits geholte Tabellen werden übersprungen, wenn der letzte erfolgreiche Abruf
nach der letzten Aktualisierung der Statistik liegt. Damit ist ein erneuter Lauf
nach einem Abbruch billig.

Die Server mögen keine schnellen Anfragefolgen (Regionalstatistik setzt dann die
Verbindung zurück). Deshalb läuft alles nacheinander mit Mindestabstand je
Datenbank und exponentiellem Backoff bei Verbindungs- oder 5xx-Fehlern.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable, Iterable, TypeVar

import httpx

from .client import FileResult, GenesisClient
from .errors import GenesisError, GenesisJobPending, GenesisNoDataError
from .sources import SOURCES, open_client
from .state import FetchLog
from .storage import RawStore

log = logging.getLogger("statista.ingest")
T = TypeVar("T")

#: Mindestabstand zwischen zwei Anfragen in Sekunden.
DEFAULT_INTERVAL = {name: s.interval for name, s in SOURCES.items()}
#: GENESIS-Codes, die "keine Daten für diese Tabelle" bedeuten.
NO_DATA_CODES = {104, 7000}
JOB_REQUIRED_CODE = 98
#: Ab diesem Startjahr gilt ein Abruf als ganze Zeitreihe.
FULL_STARTYEAR = 1900


@dataclass
class TableRef:
    database: str
    table: str
    statistic: str | None
    source_updated: date | None
    label: str = ""


@dataclass
class PendingJob:
    ref: TableRef
    fetch_id: int
    result_name: str


@dataclass
class RunStats:
    planned: int = 0
    ok: int = 0
    skipped: int = 0
    no_data: int = 0
    failed: int = 0
    bytes: int = 0
    failures: list[str] = field(default_factory=list)


def parse_genesis_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.strptime(value.strip(), "%d.%m.%Y").date()
    except ValueError:
        return None


class Throttle:
    """Nacheinander, mit Mindestabstand und Backoff bei Netz-/Serverfehlern."""

    def __init__(self, interval: float, retries: int = 5, backoff: float = 30.0,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.interval = interval
        self.retries = retries
        self.backoff = backoff
        self._sleep = sleep
        self._last = 0.0

    def __call__(self, fn: Callable[[], T]) -> T:
        for attempt in range(self.retries + 1):
            wait = self._last + self.interval - time.monotonic()
            if wait > 0:
                self._sleep(wait)
            try:
                return fn()
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                retryable = isinstance(exc, httpx.TransportError) or (
                    exc.response.status_code >= 500 or exc.response.status_code == 429
                )
                if not retryable or attempt == self.retries:
                    raise
                pause = self.backoff * 2**attempt
                log.warning("%s – neuer Versuch in %.0f s", type(exc).__name__, pause)
                self._sleep(pause)
            finally:
                self._last = time.monotonic()
        raise AssertionError("unreachable")


def discover(client: GenesisClient, database: str, since: date, throttle: Throttle,
             selection: str = "") -> list[TableRef]:
    """Alle Tabellen, deren Statistik seit ``since`` aktualisiert wurde, plus neue Tabellen."""
    if hasattr(client, "changed_tables"):  # Quelle kennt den Stand je Tabelle selbst (Eurostat)
        items = throttle(lambda: client.changed_tables(since, selection))
        return sorted((TableRef(database, i["Code"], i["Code"], i["Updated"], i["Content"] or "") for i in items),
                      key=lambda r: r.table)
    changes = throttle(lambda: client.modified_data(
        since.strftime("%d.%m.%Y"), selection=selection, type="all", pagelength=2500))
    refs: dict[str, TableRef] = {}
    statistics: dict[str, tuple[date | None, str]] = {}
    for item in changes:
        if not item:
            continue
        code, kind = str(item.get("Code", "")), str(item.get("Type", ""))
        updated = parse_genesis_date(item.get("Date"))
        if "tabelle" in kind.lower() or "table" in kind.lower():
            refs.setdefault(code, TableRef(database, code, code.split("-")[0], updated, item.get("Content", "")))
        elif "statisti" in kind.lower():
            prev = statistics.get(code)
            if prev is None or (updated and (prev[0] is None or updated > prev[0])):
                statistics[code] = (updated, item.get("Content", ""))
    log.info("%s: %d Statistiken, %d neue Tabellen seit %s", database, len(statistics), len(refs), since)
    for stat, (updated, _) in sorted(statistics.items()):
        try:
            tables = throttle(lambda: client.tables_for_statistic(stat, pagelength=2500))
        except GenesisError as exc:
            log.warning("%s: Tabellen zu Statistik %s nicht abrufbar: %s", database, stat, exc)
            continue
        for t in tables:
            code = str(t.get("Code", ""))
            if code and code not in refs:
                refs[code] = TableRef(database, code, stat, updated, t.get("Content", ""))
            elif code:
                refs[code].statistic = refs[code].statistic or stat
    return sorted(refs.values(), key=lambda r: r.table)


class Cancelled(Exception):
    """Lauf wurde über die Oberfläche abgebrochen."""


def _variant(params: dict[str, Any]) -> str | None:
    """Kurzer Hash für Abrufe mit Filtern, damit sie Vollabrufe nicht überschreiben.

    Vollständig ist nur ein Abruf ab ``FULL_STARTYEAR``. Ein späteres Startjahr liefert
    ebenso nur einen Ausschnitt wie ein fehlendes (GENESIS schickt dann die jüngsten Jahre).
    """
    filters = {k: v for k, v in params.items()
               if k not in {"startyear", "job", "result"} and v not in (None, "")}
    startyear = str(params.get("startyear") or "")
    if not (startyear.isdigit() and int(startyear) <= FULL_STARTYEAR):
        filters["startyear"] = startyear or "server"
    if not filters:
        return None
    raw = json.dumps(filters, sort_keys=True, default=str)
    return hashlib.sha1(raw.encode()).hexdigest()[:8]


def _store(store: RawStore, ref: TableRef, result: FileResult, fmt: str, source: str,
           params: dict[str, Any] | None = None):
    params = params or {}
    if result.is_gzip:
        ext = f"{fmt}.csv.gz"
    elif fmt == "xlsx":  # ist selbst ein ZIP
        ext = fmt
    else:
        ext = f"{fmt}.zip" if result.is_zip else {"ffcsv": "ffcsv.csv", "sdmxcsv": "sdmxcsv.csv",
                                                  "eiajson": "json", "ecbcsv": "csv", "smardjson": "json"}.get(fmt, fmt)
    variant = _variant(params)
    return store.put_raw(
        ref.database, ref.statistic, ref.table, result.content,
        extension=ext, content_type=result.content_type or "application/octet-stream",
        variant=variant,
        metadata={
            "source": source,
            "params": {"name": ref.table, "area": "all", "format": fmt, **params},
            "source_filename": result.filename,
            "source_updated": ref.source_updated.isoformat() if ref.source_updated else None,
            "label": ref.label,
        },
    )


class Ingestor:
    """Holt Tabellen nacheinander und legt sie unverändert in S3 ab.

    ``params`` sind zusätzliche ``data/tablefile``-Parameter (``endyear``,
    ``regionalkey`` …). ``should_stop`` wird vor jeder Tabelle geprüft; liefert es
    ``True``, endet der Lauf mit Status ``cancelled``.
    """

    def __init__(self, store: RawStore, state: FetchLog, *, fmt: str = "ffcsv",
                 job_wait: float = 1800.0, startyear: int | None = FULL_STARTYEAR,
                 params: dict[str, Any] | None = None, trigger: str = "cli",
                 should_stop: Callable[[], bool] = lambda: False,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.store = store
        self.state = state
        self.fmt = fmt
        self.job_wait = job_wait
        # Ohne startyear liefert GENESIS nur die jüngsten Jahre; 1900 = gesamte Zeitreihe
        self.params: dict[str, Any] = {"startyear": startyear} if startyear else {}
        self.params.update({k: v for k, v in (params or {}).items() if v not in (None, "")})
        self.variant = _variant(self.params)
        self.trigger = trigger
        self.should_stop = should_stop
        self._sleep = sleep
        self.run_id: Any = None
        self._throttle = Throttle(0, sleep=sleep)
        self._totals = RunStats()

    def run(self, databases: Iterable[str], since: date | None = None, *, selection: str = "",
            tables: dict[str, list[str]] | None = None, limit: int | None = None,
            force: bool = False, dry_run: bool = False,
            client_factory: Callable[[str], Any] = open_client,
            intervals: dict[str, float] | None = None) -> dict[str, RunStats]:
        """Entweder geänderte Tabellen seit ``since`` oder gezielt ``tables`` je Datenbank."""
        databases = list(databases)
        if since is None and not tables:
            raise ValueError("since oder tables angeben")
        intervals = {**DEFAULT_INTERVAL, **(intervals or {})}
        if not dry_run:
            self.store.ensure_bucket()
            self.state.migrate()
            self.run_id = self.state.start_run(databases, since, trigger=self.trigger)
        results: dict[str, RunStats] = {}
        status, error = "ok", None
        try:
            for db in databases:
                throttle = self._throttle = Throttle(intervals.get(db, 2.0), sleep=self._sleep)
                with client_factory(db) as client:
                    if tables is not None:
                        refs = [self._table_ref(db, t) for t in tables.get(db, [])]
                    else:
                        try:
                            refs = discover(client, db, since, throttle, selection)  # type: ignore[arg-type]
                        except (GenesisError, httpx.HTTPError) as exc:
                            # Quelle nicht erreichbar: als Fehler zählen, die übrigen Datenbanken trotzdem holen
                            log.error("%s: Tabellenliste nicht abrufbar: %s", db, exc)
                            results[db] = RunStats(failed=1, failures=[f"Tabellenliste: {exc}"])
                            self._totals.failed += 1
                            self._progress()
                            continue
                        if not dry_run and hasattr(self.state, "upsert_catalog"):
                            # Nebenbei den Tabellenkatalog der Oberfläche ergänzen
                            self.state.upsert_catalog(db, [{"Code": r.table, "Content": r.label or None}
                                                           for r in refs])
                    if limit:
                        refs = refs[:limit]
                    stats = RunStats(planned=len(refs))
                    results[db] = stats
                    self._totals.planned += len(refs)
                    log.info("%s: %d Tabellen geplant", db, len(refs))
                    if dry_run:
                        for r in refs:
                            print(f"{db}\t{r.statistic}\t{r.table}\t{r.source_updated}\t{r.label}")
                        continue
                    self._progress()
                    self._fetch_all(client, throttle, self.run_id, refs, stats, force or tables is not None)
        except Cancelled:
            status = "cancelled"
            log.warning("Lauf abgebrochen")
        except Exception as exc:
            status, error = "error", f"{type(exc).__name__}: {exc}"
            raise
        finally:
            if self.run_id is not None:
                self._progress(finished_at=datetime.now(timezone.utc), status=status, error=error)
        return results

    @staticmethod
    def _table_ref(database: str, table: str) -> TableRef:
        if SOURCES.get(database) and SOURCES[database].fmt:  # keine GENESIS-Codes <statistik>-<tabelle>
            return TableRef(database, table.lower(), table.lower(), None)
        return TableRef(database, table, table.split("-")[0], None)

    def _format(self, database: str) -> str:
        source = SOURCES.get(database)
        return (source.fmt if source else None) or self.fmt

    def _progress(self, **extra: Any) -> None:
        if self.run_id is None:
            return
        t = self._totals
        self.state.update_run(self.run_id, tables_planned=t.planned, ok=t.ok,
                              skipped=t.skipped + t.no_data, failed=t.failed, bytes=t.bytes, **extra)

    def _check_stop(self) -> None:
        if self.should_stop():
            raise Cancelled()

    def _fetch_all(self, client: GenesisClient, throttle: Throttle, run_id: Any,
                   refs: list[TableRef], stats: RunStats, force: bool) -> None:
        pending: list[PendingJob] = []
        try:
            for i, ref in enumerate(refs, 1):
                self._check_stop()
                if not force and self._is_current(ref):
                    self._count(stats, "skipped")
                    continue
                fetch_id = self.state.begin(run_id, ref.database, ref.statistic, ref.table,
                                            ref.source_updated, self._format(ref.database),
                                            variant=self.variant)
                try:
                    result = throttle(lambda: client.tablefile(ref.table, format=self._format(ref.database),
                                                               wait_for_job=False, **self.params))
                except GenesisError as exc:
                    if exc.code == JOB_REQUIRED_CODE:
                        job = self._start_job(client, throttle, ref, fetch_id, stats)
                        if job:
                            pending.append(job)
                        continue
                    self._record_error(fetch_id, ref, exc, stats)
                    continue
                except httpx.HTTPError as exc:
                    self._record_error(fetch_id, ref, exc, stats)
                    continue
                self._save(client, ref, fetch_id, result, stats)
                if i % 25 == 0:
                    log.info("%s: %d/%d (ok %d, übersprungen %d, keine Daten %d, Fehler %d, Aufträge %d)",
                             ref.database, i, len(refs), stats.ok, stats.skipped, stats.no_data,
                             stats.failed, len(pending))
            self._collect_jobs(client, throttle, pending, stats)
        except Cancelled:
            for job in pending:
                self.state.finish(job.fetch_id, "error", error="abgebrochen")
            raise

    def _count(self, stats: RunStats, field_name: str, size: int = 0) -> None:
        setattr(stats, field_name, getattr(stats, field_name) + 1)
        setattr(self._totals, field_name, getattr(self._totals, field_name) + 1)
        stats.bytes += size
        self._totals.bytes += size
        self._progress()

    def _is_current(self, ref: TableRef) -> bool:
        last = self.state.last_ok(ref.database, ref.table, self.variant)
        if last is None:
            return False
        return ref.source_updated is None or last.date() >= ref.source_updated

    def _save(self, client: GenesisClient, ref: TableRef, fetch_id: int, result: FileResult,
              stats: RunStats, extra: dict[str, Any] | None = None) -> None:
        source = client.source_url(ref.table) if hasattr(client, "source_url") else client.base_url + "data/tablefile"
        obj = _store(self.store, ref, result, self._format(ref.database), source, {**self.params, **(extra or {})})
        if hasattr(client, "store_labels"):
            client.store_labels(self.store, result, self._throttle)
        self.state.finish(fetch_id, "ok", bucket=obj.bucket, key=obj.key, size=obj.size, sha256=obj.sha256)
        self._count(stats, "ok", obj.size)
        log.debug("%s %s -> %s (%d B)", ref.database, ref.table, obj.key, obj.size)

    def _record_error(self, fetch_id: int, ref: TableRef, exc: Exception, stats: RunStats) -> None:
        code = getattr(exc, "code", None)
        if isinstance(exc, GenesisNoDataError) or code in NO_DATA_CODES:
            self.state.finish(fetch_id, "no_data", error=str(exc))
            self._count(stats, "no_data")
            return
        self.state.finish(fetch_id, "error", error=f"{type(exc).__name__}: {exc}")
        stats.failures.append(f"{ref.table}: {exc}")
        self._count(stats, "failed")
        log.warning("%s %s: %s", ref.database, ref.table, exc)

    def _start_job(self, client: GenesisClient, throttle: Throttle, ref: TableRef, fetch_id: int,
                   stats: RunStats) -> PendingJob | None:
        try:
            throttle(lambda: client.download("data", "tablefile", name=ref.table, area="all",
                                             format=self.fmt, job=True, **self.params))
        except GenesisJobPending as pending:
            if pending.result_name:
                log.info("%s %s: Auftrag %s angelegt", ref.database, ref.table, pending.result_name)
                return PendingJob(ref, fetch_id, pending.result_name)
            self._record_error(fetch_id, ref, pending, stats)
        except (GenesisError, httpx.HTTPError) as exc:
            self._record_error(fetch_id, ref, exc, stats)
        else:
            self._record_error(fetch_id, ref, GenesisError(-1, "Auftrag erwartet, keine Rückmeldung"), stats)
        return None

    def _collect_jobs(self, client: GenesisClient, throttle: Throttle, pending: list[PendingJob],
                      stats: RunStats) -> None:
        deadline = time.monotonic() + self.job_wait
        open_jobs = list(pending)
        while open_jobs:
            still_open = []
            for job in open_jobs:
                self._check_stop()
                try:
                    result = throttle(lambda: client.resultfile(job.result_name, format=self.fmt))
                except (GenesisError, httpx.HTTPError) as exc:
                    if time.monotonic() > deadline:
                        self._record_error(job.fetch_id, job.ref, exc, stats)
                    else:
                        still_open.append(job)
                    continue
                pending.remove(job)
                self._save(client, job.ref, job.fetch_id, result, stats, {"job": True, "result": job.result_name})
            open_jobs = still_open
            if open_jobs:
                log.info("%d Aufträge noch nicht fertig, warte …", len(open_jobs))
                for _ in range(6):
                    self._check_stop()
                    self._sleep(5)


def since_from_months(months: int, today: date | None = None) -> date:
    today = today or date.today()
    month = today.month - months
    year = today.year
    while month <= 0:
        month += 12
        year -= 1
    return date(year, month, min(today.day, 28))
