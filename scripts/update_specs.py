"""Lädt die aktuellen OpenAPI-Spezifikationen der GENESIS-Webservices herunter."""

import json
from pathlib import Path

import httpx

SPECS = {
    "destatis": "https://genesis.destatis.de/genesisWS/rest/2020/GOJsonApi.json",
    "regionalstatistik": "https://www.regionalstatistik.de/genesisws/rest/2020/GOJsonApi.json",
}
TARGET = Path(__file__).resolve().parents[1] / "src" / "statista" / "specs"

for name, url in SPECS.items():
    spec = httpx.get(url, timeout=60, follow_redirects=True).raise_for_status().json()
    (TARGET / f"{name}.json").write_text(json.dumps(spec, ensure_ascii=False, indent=1), "utf-8")
    print(f"{name}: {len(spec['paths'])} Pfade -> {TARGET / (name + '.json')}")
