"""Kommandozeile: ``statista --db regionalstatistik download 12411-01-01-4 -o out.csv``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import httpx

from .client import DATABASES, GenesisClient
from .errors import GenesisError


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="statista", description="GENESIS-/Regionalstatistik-Client")
    p.add_argument("--db", default="destatis", choices=sorted(DATABASES), help="Datenbank")
    p.add_argument("--language", default="de", choices=["de", "en"])
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("whoami", help="Verbindung testen (ohne Anmeldung)")
    sub.add_parser("logincheck", help="Zugangsdaten prüfen")

    f = sub.add_parser("find", help="Volltextsuche")
    f.add_argument("term")
    f.add_argument("--category", default="all")
    f.add_argument("--pagelength", type=int, default=50)

    t = sub.add_parser("tables", help="Tabellen auflisten")
    t.add_argument("selection", nargs="?", default="*")
    t.add_argument("--pagelength", type=int, default=100)

    m = sub.add_parser("metadata", help="Metadaten abrufen")
    m.add_argument("kind", choices=["cube", "statistic", "table", "timeseries", "value", "variable"])
    m.add_argument("name")

    d = sub.add_parser("download", help="Tabelle herunterladen (data/tablefile)")
    d.add_argument("name")
    d.add_argument("-o", "--output", type=Path, help="Zieldatei (Standard: stdout als Text)")
    d.add_argument("--format", default="ffcsv", choices=["ffcsv", "csv", "datencsv", "xlsx", "html", "genml"])
    for opt in ("startyear", "endyear", "timeslices", "regionalvariable", "regionalkey", "contents",
                "classifyingvariable1", "classifyingkey1", "classifyingvariable2", "classifyingkey2"):
        d.add_argument(f"--{opt}")

    i = sub.add_parser("ingest", help="Geänderte Tabellen als Rohdaten in S3 ablegen (Status in Postgres)")
    i.add_argument("--databases", default="destatis,regionalstatistik",
                   help="Kommagetrennt: destatis, regionalstatistik, eurostat, oilbulletin, eia, smard, ezb, "
                        "bundesbank (Standard: die beiden deutschen; --db wird hier ignoriert)")
    g = i.add_mutually_exclusive_group()
    g.add_argument("--since", help="Stichtag tt.mm.jjjj oder jjjj-mm-tt")
    g.add_argument("--months", type=int, default=3, help="Zeitraum in Monaten (Standard 3)")
    i.add_argument("--selection", default="", help="Filter auf Statistik-/Tabellencode, z.B. 12411*; bei eurostat "
                   "Themen (bevoelkerung, arbeitsmarkt, bip, preise, energie), Codes oder Muster (nama_10*)")
    i.add_argument("--format", default="ffcsv", choices=["ffcsv", "csv", "datencsv", "xlsx"])
    i.add_argument("--startyear", type=int, default=1900,
                   help="Ab welchem Jahr (Standard 1900 = ganze Zeitreihe; 0 = Server-Standard, nur jüngste Jahre)")
    i.add_argument("--limit", type=int, help="Höchstens so viele Tabellen je Datenbank")
    i.add_argument("--force", action="store_true", help="Auch bereits aktuelle Tabellen neu holen")
    i.add_argument("--dry-run", action="store_true", help="Nur auflisten, nichts speichern")
    i.add_argument("-v", "--verbose", action="store_true")

    s = sub.add_parser("silver", help="Neue Rohdateien in die Silver-Schicht (Iceberg) übernehmen")
    s.add_argument("action", nargs="?", default="load", choices=["load", "setup", "maintain"],
                   help="load (Standard): übernehmen; setup: Lakekeeper/Warehouse einrichten; "
                        "maintain: verdichten, Snapshots ablaufen lassen, verwaiste Dateien löschen")
    s.add_argument("--database", help="Nur diese Datenbank")
    s.add_argument("--table", help="Nur diese Tabelle")
    s.add_argument("--retry-errors", action="store_true", help="Fehlgeschlagene Dateien erneut versuchen")
    s.add_argument("--older-than-days", type=int, default=7, help="maintain: Snapshots und verwaiste Dateien älter als N Tage (Dateien mindestens 1 Tag)")
    s.add_argument("-v", "--verbose", action="store_true")

    geo = sub.add_parser("geo", help="Gebietsgrenzen für Karten nach Iceberg laden: Deutschland (BKG) "
                                        "oder mit --europa die NUTS-Regionen (EuroGeographics)")
    geo.add_argument("--europa", action="store_true",
                     help="NUTS-Regionen nach geo.europa laden; Schlüssel in EUROGEOGRAPHICS_TOKEN oder --datei")
    geo.add_argument("--datei", help="Mit --europa: EuroGlobalMap als GeoPackage (.gpkg oder .zip)")
    geo.add_argument("--ebenen", default="DINSG,DLAND,REGBEZ,KREISE,GEMEINDE",
                     help="Kommagetrennt: DINSG, DLAND, REGBEZ, KREISE, GEMEINDE (Standard: alle)")
    geo.add_argument("-v", "--verbose", action="store_true")

    w = sub.add_parser("web", help="Weboberfläche starten (gezielte Abrufe, geplante Jobs)")
    w.add_argument("--host", default="127.0.0.1")
    w.add_argument("--port", type=int, default=8080)
    return p


def _ingest(args: argparse.Namespace) -> int:
    import logging
    from datetime import date, datetime

    from .ingest import Ingestor, since_from_months

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.since:
        fmt = "%d.%m.%Y" if "." in args.since else "%Y-%m-%d"
        since: date = datetime.strptime(args.since, fmt).date()
    else:
        since = since_from_months(args.months)
    databases = [d.strip() for d in args.databases.split(",") if d.strip()]
    from .sources import SOURCES
    unknown = [d for d in databases if d not in SOURCES]
    if unknown:
        print(f"Unbekannte Datenbank {', '.join(unknown)} – möglich: {', '.join(SOURCES)}", file=sys.stderr)
        return 2
    if args.dry_run:
        store = state = None
    else:
        from .state import FetchLog
        from .storage import RawStore
        store, state = RawStore(), FetchLog()
    results = Ingestor(store, state, fmt=args.format, startyear=args.startyear or None).run(  # type: ignore[arg-type]
        databases, since, selection=args.selection, limit=args.limit,
        force=args.force, dry_run=args.dry_run)
    failed = 0
    for db, st in results.items():
        print(f"{db}: geplant {st.planned}, gespeichert {st.ok} ({st.bytes / 1e6:.1f} MB), "
              f"aktuell/übersprungen {st.skipped}, keine Daten {st.no_data}, Fehler {st.failed}",
              file=sys.stderr)
        for line in st.failures:
            print(f"  {line}", file=sys.stderr)
        failed += st.failed
    return 1 if failed else 0


def _silver(args: argparse.Namespace) -> int:
    import logging

    from . import silver

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.action == "setup":
        print(f"Warehouse bereit: {silver.ensure_warehouse()}", file=sys.stderr)
        return 0
    if args.action == "maintain":
        for line in silver.maintain(silver.load_catalog(), older_than_days=args.older_than_days,
                                    orphan_days=max(args.older_than_days, 1)):
            print(line, file=sys.stderr)
        return 0
    stats = silver.run_from_env(retry_errors=args.retry_errors, database=args.database, table=args.table)
    print(stats.summary(), file=sys.stderr)
    for line in stats.failures:
        print(f"  {line}", file=sys.stderr)
    return 1 if stats.failed else 0


def _geo(args: argparse.Namespace) -> int:
    import logging

    from . import geo

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    for name in ("httpx", "httpcore"):  # Adressen können den Schlüssel enthalten
        logging.getLogger(name).setLevel(logging.WARNING)
    if args.europa or args.datei:
        return _geo_europa(args)
    result = geo.load([e.strip() for e in args.ebenen.split(",") if e.strip()])
    for level, n in result.regions.items():
        print(f"{geo.LEVELS[level].label}: {n} Gebiete", file=sys.stderr)
    print(f"Teilflächen: {result.parts}. Quelle: {geo.ATTRIBUTION}", file=sys.stderr)
    return 0


def _geo_europa(args: argparse.Namespace) -> int:
    from . import geo_europa

    try:
        result = geo_europa.load(args.datei)
    except geo_europa.GeoSourceError as exc:
        print(f"Europakarten: {exc}", file=sys.stderr)
        return 1
    for label, n in result.regions.items():
        print(f"{label}: {n} Gebiete", file=sys.stderr)
    print(f"Länder mit Regionen: {', '.join(result.countries)}", file=sys.stderr)
    print(f"Nur als ganzer Staat: {', '.join(result.states) or 'keine'}", file=sys.stderr)
    print(f"Teilflächen: {result.parts}. Quelle: {geo_europa.ATTRIBUTION}", file=sys.stderr)
    if not result.missing:
        print("Abgleich: noch keine Eurostat-Tabellen vorhanden", file=sys.stderr)
    for table, (used, missing) in result.missing.items():
        more = " …" if len(missing) > 15 else ""
        rest = f", ohne Fläche: {', '.join(missing[:15])}{more}" if missing else ""
        print(f"Abgleich {table}: {used - len(missing)} von {used} Regionen haben eine Fläche{rest}", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.cmd == "geo":
        return _geo(args)
    if args.cmd == "ingest":
        return _ingest(args)
    if args.cmd == "silver":
        return _silver(args)
    if args.cmd == "web":
        from .web.app import main as web_main

        web_main(args.host, args.port)
        return 0
    try:
        with GenesisClient.from_env(args.db, language=args.language) as client:
            if args.cmd == "whoami":
                out = client.whoami()
            elif args.cmd == "logincheck":
                out = client.logincheck()
            elif args.cmd == "find":
                out = client.find(args.term, args.category, args.pagelength)
            elif args.cmd == "tables":
                out = client.tables(args.selection, args.pagelength)
            elif args.cmd == "metadata":
                out = client.metadata(args.kind, args.name)
            else:
                filters = {k: v for k, v in vars(args).items()
                           if k not in {"db", "language", "cmd", "name", "output", "format"} and v}
                result = client.tablefile(args.name, format=args.format, **filters)
                if args.output:
                    size = result.save(args.output)
                    print(f"{size} Bytes nach {args.output} geschrieben", file=sys.stderr)
                else:
                    sys.stdout.write(result.text())
                return 0
    except GenesisError as exc:
        print(f"GENESIS-Fehler {exc}", file=sys.stderr)
        return 1
    except httpx.HTTPStatusError as exc:
        print(f"HTTP-Fehler {exc.response.status_code} von {exc.request.url}", file=sys.stderr)
        return 1
    except httpx.HTTPError as exc:
        print(f"Verbindungsfehler: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
