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
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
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
