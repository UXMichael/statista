"""Fehlerklassen für GENESIS-Antworten."""

from __future__ import annotations

from typing import Any


class GenesisError(Exception):
    """GENESIS hat einen Fehlerstatus geliefert (``Status.Code`` != 0)."""

    def __init__(self, code: int, message: str, payload: Any = None) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.payload = payload


class GenesisAuthError(GenesisError):
    """Anmeldung fehlgeschlagen (falscher Token, Benutzername oder Passwort)."""


class GenesisNoDataError(GenesisError):
    """Code 104: Es gibt keine Objekte zum angegebenen Selektionskriterium."""


class GenesisJobPending(GenesisError):
    """Code 99: Ein Auftrag wurde angelegt; das Ergebnis kommt später."""

    def __init__(self, code: int, message: str, payload: Any = None, result_name: str | None = None) -> None:
        super().__init__(code, message, payload)
        self.result_name = result_name
