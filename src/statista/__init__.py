"""Datenimport aus GENESIS-Online (Destatis) und der Regionalstatistik."""

from .client import DATABASES, FileResult, GenesisClient
from .errors import GenesisAuthError, GenesisError, GenesisJobPending, GenesisNoDataError

__all__ = [
    "DATABASES",
    "FileResult",
    "GenesisAuthError",
    "GenesisClient",
    "GenesisError",
    "GenesisJobPending",
    "GenesisNoDataError",
    "main",
]


def main() -> None:
    from .cli import main as _main

    raise SystemExit(_main())
