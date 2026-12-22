"""Hintergrund-Ausführung für die Oberfläche: eine Warteschlange, ein Arbeiter, ein Zeitplaner.

Alles läuft bewusst nacheinander in einem einzigen Thread, damit die GENESIS-Server
nie parallel von uns belastet werden. Geplante Jobs (APScheduler, Cron-Ausdrücke)
stellen nur eine Aufgabe in dieselbe Warteschlange.
"""

from __future__ import annotations

import logging
import os
import queue
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable

import httpx

from ..errors import GenesisError
from ..ingest import DEFAULT_INTERVAL, Cancelled, Ingestor, Throttle, since_from_months
from ..sources import SOURCES, open_client
from ..state import FetchLog
from ..storage import RawStore

log = logging.getLogger("statista.web")

DATABASE_LABELS = {name: s.label for name, s in SOURCES.items()}


@dataclass
class Task:
    kind: str  # modified | tables | catalog | silver
    databases: list[str]
    trigger: str = "manuell"
    months: int | None = None
    since: date | None = None
    selection: str = ""
    tables: dict[str, list[str]] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
    force: bool = False
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    queued_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def describe(self) -> str:
        dbs = ", ".join(DATABASE_LABELS.get(d, d) for d in self.databases)
        if self.kind == "catalog":
            return f"Katalog aktualisieren ({dbs})"
        if self.kind == "silver":
            return "Neue Rohdateien in die Silver-Schicht übernehmen"
        if self.kind == "tables":
            n = sum(len(v) for v in self.tables.values())
            names = ", ".join(t for v in self.tables.values() for t in v[:3])
            return f"{n} Tabelle(n) abrufen ({dbs}): {names}{' …' if n > 3 else ''}"
        sel = f", Auswahl {self.selection}" if self.selection else ""
        # Der Zeitraum zählt nur bei GENESIS und Eurostat-Mustern
        if any(SOURCES[d].uses_period for d in self.databases if d in SOURCES):
            span = f"seit {self.since:%d.%m.%Y}" if self.since else f"letzte {self.months} Monate"
            return f"Aktualisieren {span}: {dbs}{sel}"
        return f"Aktualisieren: {dbs}{sel}"


def free_disk_gb(path: str | None = None) -> float | None:
    path = path or os.environ.get("STATISTA_DISK_CHECK_PATH")
    if not path or not os.path.exists(path):
        return None
    return shutil.disk_usage(path).free / 1e9


class Worker:
    def __init__(self, store_factory: Callable[[], RawStore] = RawStore,
                 state_factory: Callable[[], FetchLog] = FetchLog,
                 client_factory: Callable[[str], Any] = open_client,
                 min_free_gb: float | None = None, intervals: dict[str, float] | None = None) -> None:
        self.intervals = {**DEFAULT_INTERVAL, **(intervals or {})}
        # Obergrenze für alles, was im Bucket liegt (Summe aller gespeicherten Abrufe).
        # Unter Docker Desktop sieht der Container den freien Platz von C: nicht, daher diese Grenze.
        max_gb = os.environ.get("STATISTA_MAX_STORAGE_GB", "20")
        self.max_storage_gb = float(max_gb) if max_gb else None
        self._stored_checked = 0.0
        self._stored_gb = 0.0
        self._warehouse_checked: float | None = None
        self.warehouse_gb = 0.0
        self._maintained: float | None = None
        self.store_factory = store_factory
        self.state_factory = state_factory
        self.client_factory = client_factory
        self.min_free_gb = min_free_gb if min_free_gb is not None else float(os.environ.get("STATISTA_MIN_FREE_GB", "10"))
        self.queue: "queue.Queue[Task]" = queue.Queue()
        self.pending: list[Task] = []
        self.current: Task | None = None
        self.current_run_id: Any = None
        self.last_error: str | None = None
        self.last_silver: str | None = None
        # Nach jedem Import neue Rohdateien in die Silver-Schicht (Iceberg) übernehmen
        from ..silver import silver_enabled

        self.silver_auto = silver_enabled()
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------ steuerung
    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="statista-worker", daemon=True)
            self._thread.start()

    def submit(self, task: Task) -> Task:
        with self._lock:
            self.pending.append(task)
        self.queue.put(task)
        log.info("Aufgabe eingereiht: %s", task.describe())
        return task

    def cancel_current(self) -> None:
        self._cancel.set()

    def remove_pending(self, task_id: str) -> None:
        with self._lock:
            self.pending = [t for t in self.pending if t.id != task_id]

    def stored_gb(self, max_age: float = 20.0) -> float:
        """Rohdaten (alle 20 s neu gelesen) plus Iceberg-Dateien (alle 10 min) in GB."""
        if time.monotonic() - self._stored_checked > max_age:
            with self.state_factory() as state:
                self._stored_gb = state.stored_bytes() / 1e9
            self._stored_checked = time.monotonic()
        return self._stored_gb + self._warehouse_size()

    def _warehouse_size(self, max_age: float = 600.0) -> float:
        now = time.monotonic()
        if self.silver_auto and (self._warehouse_checked is None or now - self._warehouse_checked > max_age):
            self._warehouse_checked = now
            try:
                bucket = os.environ.get("S3_BUCKET_WAREHOUSE") or "warehouse"
                self.warehouse_gb = self.store_factory().bucket_bytes(bucket) / 1e9
            except Exception as exc:  # letzter bekannter Wert gilt weiter
                log.warning("Größe der Iceberg-Dateien nicht lesbar: %s", exc)
        return self.warehouse_gb

    def _should_stop(self) -> bool:
        if self._cancel.is_set():
            return True
        if self.max_storage_gb and self.stored_gb() >= self.max_storage_gb:
            self.last_error = (f"Abbruch: Speicher enthält {self.stored_gb():.1f} GB, Obergrenze "
                               f"{self.max_storage_gb:.0f} GB (STATISTA_MAX_STORAGE_GB)")
            log.error(self.last_error)
            return True
        free = free_disk_gb()
        if free is not None and free < self.min_free_gb:
            self.last_error = f"Abbruch: nur noch {free:.1f} GB frei (Grenze {self.min_free_gb:.0f} GB)"
            log.error(self.last_error)
            return True
        return False

    # ----------------------------------------------------------------- loop
    def _loop(self) -> None:
        while True:
            task = self.queue.get()
            with self._lock:
                if task not in self.pending:  # aus der Warteschlange entfernt
                    continue
                self.pending.remove(task)
                self.current = task
            self._cancel.clear()
            try:
                self.run_task(task)
            except Exception as exc:  # pragma: no cover - nur Protokoll
                self.last_error = f"{task.describe()}: {type(exc).__name__}: {exc}"
                log.exception("Aufgabe fehlgeschlagen")
            finally:
                with self._lock:
                    self.current = None
                    self.current_run_id = None

    def run_task(self, task: Task) -> Any:
        self._ingestor = None
        if task.kind == "catalog":
            return self._refresh_catalog(task)
        if task.kind == "silver":
            return self._silver()
        state = self.state_factory()
        try:
            # startyear in params überschreibt den Standard 1900 (ganze Zeitreihe)
            ingestor = Ingestor(self.store_factory(), state, params=dict(task.params), trigger=task.trigger,
                                should_stop=self._should_stop)
            self._ingestor = ingestor
            if task.kind == "tables":
                ingestor.run(list(task.tables), tables=task.tables, force=True,
                             client_factory=self.client_factory, intervals=self.intervals)
            else:
                since = task.since or since_from_months(task.months or 3)
                ingestor.run(task.databases, since, selection=task.selection, force=task.force,
                             client_factory=self.client_factory, intervals=self.intervals)
            return ingestor.run_id
        finally:
            state.close()
            if self.silver_auto and not self._cancel.is_set():
                self._silver()

    def _silver(self) -> Any:
        """Neue Rohdateien nach Silver übernehmen; Fehler hier stoppen keinen Import."""
        try:
            from ..silver import run_from_env

            stats = run_from_env(should_stop=self._cancel.is_set)
            self.last_silver = stats.summary()
            if stats.failures:
                self.last_error = f"{stats.summary()}: {stats.failures[0]}"
            self._maintain()
            return stats
        except Exception as exc:
            self.last_silver = f"Silver fehlgeschlagen: {type(exc).__name__}: {exc}"
            self.last_error = self.last_silver
            log.exception("Silver fehlgeschlagen")
            return None

    def _maintain(self) -> None:
        """Höchstens einmal täglich alte Iceberg-Stände und verwaiste Dateien entfernen."""
        from ..silver import maintain_days, maintain_from_env

        if maintain_days() <= 0 or self._cancel.is_set():
            return
        if self._maintained is not None and time.monotonic() - self._maintained < 86400:
            return
        self._maintained = time.monotonic()
        try:
            for line in maintain_from_env():
                log.info("Bereinigung: %s", line)
            self._warehouse_checked = None
        except Exception as exc:
            self.last_error = f"Bereinigung fehlgeschlagen: {type(exc).__name__}: {exc}"
            log.exception("Bereinigung fehlgeschlagen")

    def current_run(self) -> Any:
        """Run-ID der laufenden Aufgabe (für Fortschrittsanzeige)."""
        if self.current is None:
            return None
        ing = getattr(self, "_ingestor", None)
        if self.current.kind != "catalog" and ing is not None:
            return ing.run_id
        return self.current_run_id

    def _refresh_catalog(self, task: Task) -> Any:
        """Tabellenkatalog je Datenbank über ``catalogue/tables`` mit Präfixen laden."""
        state = self.state_factory()
        try:
            state.migrate()
            run_id = state.start_run(task.databases, None, trigger=f"{task.trigger} (Katalog)")
            self.current_run_id = run_id
            total = failed = 0
            status = "ok"
            try:
                for db in task.databases:
                    throttle = Throttle(self.intervals.get(db, 2.0))
                    with self.client_factory(db) as client:
                        if hasattr(client, "catalog_items"):  # ganzer Katalog in einer Anfrage
                            try:
                                total += state.upsert_catalog(db, throttle(client.catalog_items))
                            except (GenesisError, httpx.HTTPError) as exc:  # übrige Datenbanken trotzdem laden
                                log.warning("Katalog %s: %s", db, exc)
                                failed += 1
                            state.update_run(run_id, ok=total, tables_planned=total, failed=failed)
                            continue
                        # Große Listen brauchen bei beiden Servern Minuten (Regionalstatistik
                        # "12*" ~110 s), daher kleine Präfixe und langer Timeout.
                        client._http.timeout = httpx.Timeout(600.0)
                        prefixes = ["0"] + [f"{a}{b}" for a in range(1, 10) for b in range(10)]
                        while prefixes:
                            if self._should_stop():
                                raise Cancelled()
                            prefix = prefixes.pop(0)
                            try:
                                items = throttle(lambda: client.tables(f"{prefix}*", pagelength=2500))
                            except GenesisError as exc:
                                log.warning("Katalog %s %s*: %s", db, prefix, exc)
                                continue
                            if len(items) >= 2500 and len(prefix) < 5:
                                prefixes = [prefix + str(d) for d in range(10)] + prefixes
                                continue
                            total += state.upsert_catalog(db, items)
                            state.update_run(run_id, ok=total, tables_planned=total)
            except Cancelled:
                status = "cancelled"
            state.update_run(run_id, ok=total, tables_planned=total, failed=failed, status=status,
                             finished_at=datetime.now(timezone.utc))
            return run_id
        finally:
            state.close()


class Scheduler:
    """Cron-Zeitpläne aus ``ingest.schedules`` → Aufgaben in der Warteschlange."""

    def __init__(self, worker: Worker, state_factory: Callable[[], FetchLog] = FetchLog,
                 timezone_name: str | None = None) -> None:
        from apscheduler.schedulers.background import BackgroundScheduler

        self.worker = worker
        self.state_factory = state_factory
        self.tz = timezone_name or os.environ.get("TZ") or "Europe/Berlin"
        self.scheduler = BackgroundScheduler(timezone=self.tz)

    def start(self) -> None:
        self.scheduler.start()
        self.reload()

    def shutdown(self) -> None:
        self.scheduler.shutdown(wait=False)

    @staticmethod
    def validate(cron: str, tz: str = "Europe/Berlin") -> None:
        from apscheduler.triggers.cron import CronTrigger

        CronTrigger.from_crontab(cron, timezone=tz)

    def reload(self) -> None:
        from apscheduler.triggers.cron import CronTrigger

        self.scheduler.remove_all_jobs()
        with self.state_factory() as state:
            for s in state.schedules():
                if not s["enabled"]:
                    continue
                try:
                    trigger = CronTrigger.from_crontab(s["cron"], timezone=self.tz)
                except ValueError as exc:
                    log.error("Zeitplan %s: ungültiger Cron-Ausdruck %r: %s", s["id"], s["cron"], exc)
                    continue
                self.scheduler.add_job(self.fire, trigger, args=[s["id"]], id=f"s{s['id']}",
                                       replace_existing=True, misfire_grace_time=3600, coalesce=True)

    def next_run(self, schedule_id: int) -> datetime | None:
        job = self.scheduler.get_job(f"s{schedule_id}")
        return getattr(job, "next_run_time", None) if job else None

    def fire(self, schedule_id: int) -> Task | None:
        with self.state_factory() as state:
            s = state.schedule(schedule_id)
            if not s:
                return None
            task = task_from_schedule(s)
            state.schedule_ran(schedule_id, None)
        return self.worker.submit(task)


def task_from_schedule(s: dict[str, Any]) -> Task:
    trigger = f"Zeitplan „{s['name']}“"
    params = dict(s.get("params") or {})
    if s["mode"] == "catalog":
        return Task("catalog", list(s["databases"]), trigger=trigger)
    if s["mode"] == "tables":
        tables: dict[str, list[str]] = {db: list(s["tables"]) for db in s["databases"]}
        return Task("tables", list(s["databases"]), trigger=trigger, tables=tables, params=params)
    return Task("modified", list(s["databases"]), trigger=trigger, months=s.get("months") or 3,
                selection=s.get("selection") or "", params=params)
