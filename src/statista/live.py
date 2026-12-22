"""Aktuelle Werte für das Live-Dashboard, direkt von den Schnittstellen (ohne Import).

„Live“ heißt hier: so aktuell, wie die freien Quellen es hergeben.

- **Strompreis** (SMARD): Day-Ahead-Preise je Viertelstunde, für morgen ab etwa 13 Uhr.
- **Strommix** (SMARD): Erzeugung und Netzlast, etwa 1–2 Stunden Verzug.
- **Devisen** (EZB): Referenzkurse einmal je Arbeitstag gegen 16 Uhr.
- **Rohöl** (EIA): Spotpreise je Handelstag, einige Tage Verzug.

Jede Kachel wird höchstens alle ``TTL`` Sekunden neu geholt, egal wie viele Browser die Seite
offen haben; das schont Abruflimits (EIA-``DEMO_KEY``: 10 Abrufe je Stunde). Schlägt ein
Abruf fehl, bleibt der letzte gute Stand sichtbar, mit Fehlerhinweis.
"""

from __future__ import annotations

import csv
import io
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import httpx

from . import ezb, smard
from .energie import EiaClient
from .errors import GenesisError

log = logging.getLogger("statista.live")

#: Kachel → Sekunden bis zum nächsten Abruf
TTL = {"strompreis": 600, "strommix": 600, "devisen": 1800, "oel": 1800}
EIA_DEMO_TTL = 7200
FX_CURRENCIES = ("USD", "GBP", "CHF", "JPY", "CNY", "PLN", "CZK", "SEK", "NOK", "DKK", "HUF", "TRY")
FX_DAYS = 30
OIL_DAYS = 90
NETZLAST = 410


def _ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def _iso(ms: int | None) -> str | None:
    return None if ms is None else datetime.fromtimestamp(ms / 1000, timezone.utc).astimezone(smard.TZ).isoformat()


def _stats(values: list[float]) -> dict[str, float] | None:
    return {"min": min(values), "max": max(values), "mittel": sum(values) / len(values)} if values else None


class LiveData:
    """Holt und puffert die Kacheln; Clients kommen aus Fabriken (Tests setzen eigene ein)."""

    def __init__(self, *, smard_factory: Callable[[], Any] | None = None,
                 ezb_factory: Callable[[], Any] | None = None, eia_factory: Callable[[], Any] | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.smard_factory = smard_factory or (lambda: smard.SmardClient.from_env(timeout=30.0, pause=0))
        self.ezb_factory = ezb_factory or (lambda: ezb.EzbClient.from_env(timeout=30.0))
        self.eia_factory = eia_factory or (lambda: EiaClient.from_env(timeout=30.0))
        self.clock = clock
        self._cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._locks: dict[tuple[str, str], threading.Lock] = {}
        self._guard = threading.Lock()

    # ------------------------------------------------------------------ puffer
    def get(self, panel: str, key: str = "") -> dict[str, Any]:
        loaders: dict[str, Callable[[str], tuple[dict[str, Any], int]]] = {
            "strompreis": self._strompreis, "strommix": self._strommix, "devisen": self._devisen, "oel": self._oel}
        if panel not in loaders:
            raise KeyError(panel)
        with self._guard:
            lock = self._locks.setdefault((panel, key), threading.Lock())
        with lock:  # gleichzeitige Anfragen warten auf denselben Abruf
            now = self.clock()
            entry = self._cache.get((panel, key))
            if entry and now < entry["expires"]:
                return entry["payload"]
            try:
                data, ttl = loaders[panel](key)
                payload = {"ok": True, "daten": data, "abgerufen": now, "fehler": None}
            except (GenesisError, httpx.HTTPError, ValueError, KeyError, IndexError) as exc:
                log.warning("Live %s: %s", panel, exc)
                message = str(exc) or exc.__class__.__name__
                old = entry["payload"] if entry else None
                payload = {"ok": False, "daten": old["daten"] if old else None,
                           "abgerufen": old["abgerufen"] if old else None, "fehler": message}
                ttl = 120  # bald erneut versuchen
            payload["naechster_abruf"] = now + ttl
            self._cache[(panel, key)] = {"expires": now + ttl, "payload": payload}
            return payload

    # --------------------------------------------------------------- strompreis
    def _strompreis(self, zone: str) -> tuple[dict[str, Any], int]:
        zones = {code: (f, label) for f, (code, label) in smard.PRICE_ZONES.items()}
        filter_id, label = zones.get(zone or "DE-LU") or zones["DE-LU"]
        now = datetime.fromtimestamp(self.clock(), smard.TZ)
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        tomorrow = (today + timedelta(days=1, hours=2)).replace(hour=0)  # robust bei Zeitumstellung
        after = (tomorrow + timedelta(days=1, hours=2)).replace(hour=0)
        with self.smard_factory() as client:
            resolution = "quarterhour"
            try:
                points = client.series(filter_id, smard.PRICE_REGION, resolution, _ms(today), _ms(after))
            except (GenesisError, httpx.HTTPStatusError):
                resolution = "hour"
                points = client.series(filter_id, smard.PRICE_REGION, resolution, _ms(today), _ms(after))
        points = [p for p in points if p[1] is not None]
        if not points:
            raise ValueError(f"keine Preise für {label} seit heute 0 Uhr")
        step = 900_000 if resolution == "quarterhour" else 3_600_000
        now_ms = _ms(now)
        current = next((p for p in points if p[0] <= now_ms < p[0] + step), None)
        split = _ms(tomorrow)
        return {
            "zone": zone or "DE-LU", "bezeichnung": label, "aufloesung": resolution, "einheit": "EUR/MWh",
            "punkte": points, "jetzt": current[1] if current else None, "jetzt_ab": _iso(current[0]) if current else None,
            "heute": _stats([v for t, v in points if t < split]),
            "morgen": _stats([v for t, v in points if t >= split]), "morgen_ab": split,
            "stand": _iso(points[-1][0]),
            "zonen": [{"code": c, "bezeichnung": lbl} for c, (_, lbl) in zones.items()],
            "quelle": smard.ATTRIBUTION, "hinweis": smard.LICENSE_NOTE,
        }, TTL["strompreis"]

    # ----------------------------------------------------------------- strommix
    def _strommix(self, _: str) -> tuple[dict[str, Any], int]:
        now = datetime.fromtimestamp(self.clock(), smard.TZ)
        start = _ms(now - timedelta(hours=30))
        series: dict[int, dict[int, float]] = {}
        with self.smard_factory() as client:
            for f in [*smard.GENERATION, NETZLAST]:
                series[f] = {t: v for t, v in client.series(f, smard.MIX_REGION, "quarterhour", start)
                             if v is not None}
        # Energieträger ohne Werte im Zeitraum (Kernenergie seit April 2023) fallen weg
        generation = {f: info for f, info in smard.GENERATION.items() if series[f]}
        # jüngste Viertelstunde, für die alle übrigen Energieträger gemeldet sind
        common = set.intersection(*(set(series[f]) for f in generation)) if generation else set()
        if not common:
            raise ValueError("SMARD: keine gemeinsame Viertelstunde mit Werten aller Energieträger")
        # Netzlast kommt oft eine Viertelstunde später: dann die letzte Viertelstunde mit allen Werten
        latest = max(common & set(series[NETZLAST]) or common)
        mw = 4  # MWh je Viertelstunde → mittlere Leistung in MW
        sources = sorted(({"code": code, "bezeichnung": label, "erneuerbar": renewable,
                           "mw": series[f][latest] * mw}
                          for f, (code, label, renewable) in generation.items()),
                         key=lambda s: -s["mw"])
        total = sum(s["mw"] for s in sources)
        renewable = sum(s["mw"] for s in sources if s["erneuerbar"])
        history = []
        for t in sorted(t for t in common if t >= latest - 24 * 3_600_000):
            ren = sum(series[f][t] for f, (_, _, r) in generation.items() if r) * mw
            conv = sum(series[f][t] for f, (_, _, r) in generation.items() if not r) * mw
            history.append([t, round(ren), round(conv), round(series[NETZLAST][t] * mw) if t in series[NETZLAST] else None])
        return {
            "zeitpunkt": _iso(latest), "zeitpunkt_ms": latest, "quellen": sources, "erzeugung_mw": total,
            "erneuerbar_mw": renewable, "anteil_erneuerbar": renewable / total if total else None,
            "netzlast_mw": series[NETZLAST][latest] * mw if latest in series[NETZLAST] else None,
            "verlauf": history, "quelle": smard.ATTRIBUTION,
        }, TTL["strommix"]

    # ------------------------------------------------------------------ devisen
    def _devisen(self, _: str) -> tuple[dict[str, Any], int]:
        key = f"D.{'+'.join(FX_CURRENCIES)}.EUR.SP00.A"
        with self.ezb_factory() as client:
            text = client._get(f"{client.base_url}data/EXR/{key}", format="csvdata", detail="dataonly",
                               lastNObservations=FX_DAYS).text
        history: dict[str, list[tuple[str, float]]] = {}
        for r in csv.DictReader(io.StringIO(text)):
            if (r.get("OBS_VALUE") or "").strip():
                history.setdefault(r["CURRENCY"], []).append((r["TIME_PERIOD"], float(r["OBS_VALUE"])))
        rates = []
        for code in FX_CURRENCIES:
            points = sorted(history.get(code, []))
            if not points:
                continue
            last, prev = points[-1], points[-2] if len(points) > 1 else None
            rates.append({"code": code, "bezeichnung": ezb.CURRENCIES.get(code, code), "kurs": last[1],
                          "datum": last[0], "vortag": prev[1] if prev else None,
                          "aenderung": (last[1] / prev[1] - 1) if prev else None, "verlauf": points})
        if not rates:
            raise ValueError("EZB: Antwort ohne Kurse")
        return {"kurse": rates, "stand": max(r["datum"] for r in rates), "quelle": ezb.ATTRIBUTION}, TTL["devisen"]

    # ---------------------------------------------------------------------- öl
    def _oel(self, _: str) -> tuple[dict[str, Any], int]:
        with self.eia_factory() as client:
            series = client.DATASETS["rohoel_spot"][2]
            body = client._get(client.source_url("rohoel_spot"), frequency="daily", **{
                "data[0]": "value", "facets[series][]": list(series), "sort[0][column]": "period",
                "sort[0][direction]": "desc", "length": OIL_DAYS * len(series)}).json()
            demo = client.demo_key
        rows = (body.get("response") or {}).get("data")
        if not rows:
            raise ValueError(f"EIA: {body.get('error') or 'Antwort ohne Daten'}")
        out = []
        for code, label in series.items():
            points = sorted((str(r["period"]), float(r["value"])) for r in rows
                            if r.get("series") == code and r.get("value") not in (None, ""))
            if points:
                prev = points[-2] if len(points) > 1 else None
                out.append({"code": code, "name": "Brent" if code == "RBRTE" else "WTI", "bezeichnung": label,
                            "preis": points[-1][1], "datum": points[-1][0], "vortag": prev[1] if prev else None,
                            "aenderung": (points[-1][1] / prev[1] - 1) if prev else None, "verlauf": points})
        if not out:
            raise ValueError("EIA: keine Brent- oder WTI-Werte")
        return {"reihen": out, "einheit": "USD/Barrel", "stand": max(r["datum"] for r in out),
                "demo_key": demo, "quelle": "Quelle: U.S. Energy Information Administration (EIA)"}, (
            EIA_DEMO_TTL if demo else TTL["oel"])


__all__ = ["LiveData", "TTL"]
