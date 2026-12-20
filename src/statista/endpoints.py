"""Methoden der GENESIS-RESTful/JSON-API (Version 2020), gelesen aus den
offiziellen OpenAPI-Spezifikationen (``GOJsonApi.json``) beider Datenbanken.

Die Kopien liegen in ``statista/specs/`` und lassen sich mit
``python scripts/update_specs.py`` aktualisieren.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cache
from importlib import resources

_PREFIX = "/rest/2020/"
_CREDENTIALS = {"username", "password", "user-agent"}


@dataclass(frozen=True)
class Endpoint:
    service: str
    method: str
    http_method: str  # "POST" oder "GET"
    params: frozenset[str]  # Formular-/Query-Parameter ohne Zugangsdaten
    auth: bool  # benötigt username/password-Header


@cache
def load_spec(database: str) -> dict:
    text = resources.files("statista.specs").joinpath(f"{database}.json").read_text("utf-8")
    return json.loads(text)


def _endpoints(spec: dict) -> dict[tuple[str, str], Endpoint]:
    out: dict[tuple[str, str], Endpoint] = {}
    for path, ops in spec["paths"].items():
        service, method = path.removeprefix(_PREFIX).split("/", 1)
        # POST ist der dokumentierte Standard; GET nur, wenn es kein POST gibt
        http = "post" if "post" in ops else "get"
        op = ops[http]
        params = {p["name"] for p in op.get("parameters", []) if p.get("in") == "query"}
        headers = {p["name"] for p in op.get("parameters", []) if p.get("in") == "header"}
        body = op.get("requestBody", {}).get("content", {}).get("application/x-www-form-urlencoded", {})
        params |= set((body.get("schema", {}).get("properties") or {}).keys())
        out[(service, method)] = Endpoint(
            service, method, http.upper(), frozenset(params - _CREDENTIALS),
            auth={"username", "password"} <= headers,
        )
    return out


@cache
def endpoints(database: str | None = None) -> dict[tuple[str, str], Endpoint]:
    """Endpunkte einer Datenbank, ohne Angabe die Vereinigung beider Spezifikationen."""
    if database:
        return _endpoints(load_spec(database))
    merged: dict[tuple[str, str], Endpoint] = {}
    for db in ("destatis", "regionalstatistik"):
        for key, ep in _endpoints(load_spec(db)).items():
            if key in merged:
                ep = Endpoint(ep.service, ep.method, ep.http_method,
                              merged[key].params | ep.params, merged[key].auth or ep.auth)
            merged[key] = ep
    return merged


ENDPOINTS = endpoints()
