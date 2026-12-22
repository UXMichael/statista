"""Client für die GENESIS-RESTful/JSON-API (GENESIS-Online und Regionalstatistik)."""

from __future__ import annotations

import io
import os
import re
import time
import zipfile
from dataclasses import dataclass
from typing import Any, Mapping

import httpx

from .endpoints import ENDPOINTS
from .errors import GenesisAuthError, GenesisError, GenesisJobPending, GenesisNoDataError

#: Bekannte Datenbanken mit GENESIS-Webservice (REST 2020).
DATABASES: dict[str, str] = {
    "destatis": "https://genesis.destatis.de/genesisWS/rest/2020/",
    "regionalstatistik": "https://www.regionalstatistik.de/genesisws/rest/2020/",
}

#: Präfix der Umgebungsvariablen je Datenbank, z.B. ``DESTATIS_TOKEN``.
ENV_PREFIX: dict[str, str] = {"destatis": "DESTATIS", "regionalstatistik": "REGIONALSTATISTIK"}

_ERROR_TYPES = {"error", "fehler"}
_AUTH_CODES = {15, 16, 17, 18}  # Anmeldung fehlgeschlagen / gesperrt / Passwort abgelaufen
_NO_DATA_CODE = 104
_JOB_REQUIRED_CODE = 98  # Tabelle zu groß, bitte als Auftrag (job=true) abrufen
_JOB_CREATED_CODE = 99  # Auftrag wurde angelegt
_RESULT_NAME_RE = re.compile(r"(\S+_\d+)\s*\.?\s*$")


@dataclass
class FileResult:
    """Ergebnis eines Datei-Downloads (``*file``, ``chart2*``, ``map2*``)."""

    content: bytes
    content_type: str
    filename: str | None = None

    @property
    def is_zip(self) -> bool:
        return self.content[:4] == b"PK\x03\x04"

    @property
    def is_gzip(self) -> bool:
        return self.content[:2] == b"\x1f\x8b"

    def files(self) -> dict[str, bytes]:
        """Alle enthaltenen Dateien; ZIP-Archive werden entpackt."""
        if not self.is_zip:
            return {self.filename or "download": self.content}
        with zipfile.ZipFile(io.BytesIO(self.content)) as zf:
            return {n: zf.read(n) for n in zf.namelist() if not n.endswith("/")}

    def text(self, encoding: str = "utf-8") -> str:
        """Inhalt der (einzigen) Datei als Text, ZIP wird transparent entpackt."""
        files = self.files()
        if len(files) != 1:
            raise ValueError(f"Download enthält {len(files)} Dateien: {sorted(files)}")
        data = next(iter(files.values()))
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            return data.decode("cp1252")

    def dataframe(self, **read_csv_kwargs: Any) -> "Any":
        """Flatfile-CSV (``ffcsv``) als ``pandas.DataFrame`` (benötigt ``pandas``)."""
        try:
            import pandas as pd
        except ImportError as exc:  # pragma: no cover
            raise ImportError("pandas fehlt: `uv add pandas` bzw. `pip install statista[pandas]`") from exc
        kwargs: dict[str, Any] = {"sep": ";", "decimal": ",", "dtype": str}
        kwargs.update(read_csv_kwargs)
        return pd.read_csv(io.StringIO(self.text()), **kwargs)

    def save(self, path: str | os.PathLike[str], extract: bool | None = None) -> int:
        """Speichert den Download und gibt die geschriebenen Bytes zurück.

        ``extract=None`` (Standard): ZIP-Archive mit genau einer Datei werden
        entpackt, außer das Ziel endet auf ``.zip``.
        """
        if extract is None:
            extract = not os.fspath(path).lower().endswith(".zip")
        data = self.content
        if extract and self.is_zip:
            files = self.files()
            if len(files) != 1:
                raise ValueError(
                    f"Download enthält {len(files)} Dateien {sorted(files)}; als .zip speichern"
                )
            data = next(iter(files.values()))
        with open(path, "wb") as fh:
            fh.write(data)
        return len(data)


class GenesisClient:
    """Schlanker Client für GENESIS-Datenbanken.

    Authentifizierung entweder per persönlichem API-Token (``token=``) oder per
    Benutzername und Passwort. Die Zugangsdaten werden – wie seit Version 5 der
    API vorgeschrieben – als HTTP-Header gesendet, alle übrigen Parameter als
    Formular im POST-Body.

    Beispiel::

        with GenesisClient.from_env("regionalstatistik") as rs:
            csv = rs.tablefile("12411-01-01-4", regionalkey="05*", format="ffcsv").text()
    """

    def __init__(
        self,
        base_url: str = DATABASES["destatis"],
        *,
        token: str | None = None,
        username: str | None = None,
        password: str | None = None,
        language: str = "de",
        timeout: float = 120.0,
        transport: httpx.BaseTransport | None = None,
        user_agent: str = "statista-genesis-client/0.1",
    ) -> None:
        if token and (username or password):
            raise ValueError("Entweder token oder username/password angeben, nicht beides.")
        self.base_url = base_url if base_url.endswith("/") else base_url + "/"
        self.language = language
        self._username = token or username
        self._password = None if token else password
        self._http = httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            transport=transport,
            headers={"User-Agent": user_agent, "Accept": "application/json, */*"},
        )

    # ------------------------------------------------------------------ setup
    @classmethod
    def destatis(cls, **kwargs: Any) -> "GenesisClient":
        return cls(DATABASES["destatis"], **kwargs)

    @classmethod
    def regionalstatistik(cls, **kwargs: Any) -> "GenesisClient":
        return cls(DATABASES["regionalstatistik"], **kwargs)

    @classmethod
    def from_env(cls, database: str = "destatis", **kwargs: Any) -> "GenesisClient":
        """Liest ``<PREFIX>_TOKEN`` oder ``<PREFIX>_USERNAME``/``<PREFIX>_PASSWORD``
        (alternativ ``<PREFIX>_USER``/``<PREFIX>_PWD``).

        ``PREFIX`` ist ``DESTATIS`` bzw. ``REGIONALSTATISTIK``. Optional
        überschreibt ``<PREFIX>_BASE_URL`` die Adresse.
        """
        prefix = ENV_PREFIX.get(database, database.upper())
        base_url = os.environ.get(f"{prefix}_BASE_URL") or DATABASES.get(database)
        if not base_url:
            raise ValueError(f"Unbekannte Datenbank {database!r}; {prefix}_BASE_URL setzen.")
        token = os.environ.get(f"{prefix}_TOKEN")
        creds: dict[str, Any] = (
            {"token": token}
            if token
            else {
                "username": os.environ.get(f"{prefix}_USERNAME") or os.environ.get(f"{prefix}_USER"),
                "password": os.environ.get(f"{prefix}_PASSWORD") or os.environ.get(f"{prefix}_PWD"),
            }
        )
        return cls(base_url, **creds, **kwargs)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "GenesisClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------- core
    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self._username:
            headers["username"] = self._username
        if self._password:
            headers["password"] = self._password
        return headers

    @staticmethod
    def _encode(value: Any) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (list, tuple, set)):
            return ",".join(str(v) for v in value)
        return str(value)

    def request(self, service: str, method: str, **params: Any) -> httpx.Response:
        """Rohaufruf einer Methode; liefert die ``httpx.Response``.

        HTTP-Fehler mit JSON-Fehlerobjekt (z.B. 401 bei fehlender Berechtigung)
        werden als :class:`GenesisError` geworfen.
        """
        endpoint = ENDPOINTS.get((service, method))
        if endpoint is None:
            raise ValueError(f"Unbekannte Methode {service}/{method}")
        allowed_lc = {a.lower() for a in endpoint.params}
        unknown = [k for k in params if k.lower() not in allowed_lc]
        if unknown:
            raise TypeError(f"{service}/{method}: unbekannte Parameter {unknown}")
        form = {k: self._encode(v) for k, v in params.items() if v is not None}
        if "language" in endpoint.params:
            form.setdefault("language", self.language)
        headers = self._headers() if endpoint.auth else {}
        if endpoint.http_method == "GET":
            response = self._http.get(f"{service}/{method}", params=form, headers=headers)
        else:
            # Ohne charset deuten die GENESIS-Server den Body als Latin-1 (Umlaute kaputt)
            headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
            response = self._http.post(f"{service}/{method}", data=form, headers=headers)
        if response.is_error:
            try:
                payload = response.json()
            except ValueError:
                payload = None
            self._check_status(payload)
            response.raise_for_status()
        return response

    def call(self, service: str, method: str, **params: Any) -> dict[str, Any]:
        """Aufruf einer JSON-Methode inkl. Statusprüfung."""
        response = self.request(service, method, **params)
        payload = response.json()
        self._check_status(payload)
        return payload

    def download(self, service: str, method: str, **params: Any) -> FileResult:
        """Aufruf einer Datei-Methode. Fehler kommen dabei als JSON zurück."""
        response = self.request(service, method, **params)
        ctype = response.headers.get("content-type", "")
        if "json" in ctype or response.content[:1] == b"{":
            payload = response.json()
            self._check_status(payload)
            # Erfolgsstatus ohne Datei (z.B. Auftrag angelegt) ist ein Sonderfall
            raise GenesisError(payload.get("Status", {}).get("Code", -1),
                               payload.get("Status", {}).get("Content", "Keine Datei erhalten"),
                               payload)
        disposition = response.headers.get("content-disposition", "")
        match = re.search(r'filename="?([^";]+)"?', disposition)
        return FileResult(response.content, ctype, match.group(1) if match else None)

    @staticmethod
    def _check_status(payload: Any) -> None:
        if not isinstance(payload, Mapping):
            return
        status = payload.get("Status")
        if not isinstance(status, Mapping):
            # Fehler kommen teils ohne "Status"-Hülle: {"Code": 15, "Content": ..., "Type": "ERROR"}
            if "Code" in payload and "Type" in payload:
                status = payload
            else:
                return  # z.B. whoami / logincheck
        code = int(status.get("Code", 0) or 0)
        content = str(status.get("Content", ""))
        kind = str(status.get("Type", "")).lower()
        if code == _JOB_CREATED_CODE:
            match = _RESULT_NAME_RE.search(content)
            raise GenesisJobPending(code, content, payload, match.group(1) if match else None)
        if code == _NO_DATA_CODE:
            raise GenesisNoDataError(code, content, payload)
        if code in _AUTH_CODES:
            raise GenesisAuthError(code, content, payload)
        if kind in _ERROR_TYPES or code == _JOB_REQUIRED_CODE:
            raise GenesisError(code, content, payload)

    # --------------------------------------------------------- helloworld/find
    def qualitysigns(self) -> list[dict[str, Any]]:
        """Bedeutung der Qualitätskennzeichen (ohne Anmeldung)."""
        return self.call("catalogue", "qualitysigns").get("List") or []

    def whoami(self) -> dict[str, Any]:
        return self.request("helloworld", "whoami").json()

    def logincheck(self) -> dict[str, Any]:
        payload = self.request("helloworld", "logincheck").json()
        status = str(payload.get("Status", ""))
        if "erfolgreich" not in status.lower() and "success" not in status.lower():
            raise GenesisAuthError(-1, status, payload)
        return payload

    def find(self, term: str, category: str = "all", pagelength: int = 100) -> dict[str, Any]:
        return self.call("find", "find", term=term, category=category, pagelength=pagelength)

    # -------------------------------------------------------------- catalogue
    def catalogue(self, method: str, **params: Any) -> list[dict[str, Any]]:
        """Listet Objekte (``tables``, ``statistics``, ``variables`` …).

        Gibt die ``List`` der Antwort zurück; bei "keine Objekte" eine leere Liste.
        """
        if "area" in ENDPOINTS[("catalogue", method)].params:
            params.setdefault("area", "all")
        try:
            payload = self.call("catalogue", method, **params)
        except GenesisNoDataError:
            return []
        return payload.get("List") or []

    def tables(self, selection: str = "*", pagelength: int = 500, **kw: Any) -> list[dict[str, Any]]:
        return self.catalogue("tables", selection=selection, pagelength=pagelength, **kw)

    def statistics(self, selection: str = "*", pagelength: int = 500, **kw: Any) -> list[dict[str, Any]]:
        return self.catalogue("statistics", selection=selection, pagelength=pagelength, **kw)

    def variables(self, selection: str = "*", pagelength: int = 500, **kw: Any) -> list[dict[str, Any]]:
        return self.catalogue("variables", selection=selection, pagelength=pagelength, **kw)

    def tables_for_statistic(self, statistic: str, selection: str = "*", **kw: Any) -> list[dict[str, Any]]:
        return self.catalogue("tables2statistic", name=statistic, selection=selection, **kw)

    def modified_data(self, date: str, selection: str = "", type: str = "all", pagelength: int = 500) -> list[dict[str, Any]]:
        """Seit ``date`` (``tt.mm.jjjj``) geänderte Objekte."""
        return self.catalogue("modifieddata", selection=selection, type=type, date=date, pagelength=pagelength)

    def jobs(self, selection: str = "", **kw: Any) -> list[dict[str, Any]]:
        return self.catalogue("jobs", selection=selection, **kw)

    # ----------------------------------------------------------------- metadata
    def metadata(self, kind: str, name: str, area: str = "all") -> dict[str, Any]:
        """Metadaten zu ``cube``, ``statistic``, ``table``, ``timeseries``, ``value``, ``variable``."""
        return self.call("metadata", kind, name=name, area=area).get("Object") or {}

    # --------------------------------------------------------------------- data
    def table(self, name: str, area: str = "all", **params: Any) -> dict[str, Any]:
        """Tabelle als JSON (``data/table``)."""
        return self.call("data", "table", name=name, area=area, **params)

    def tablefile(
        self,
        name: str,
        area: str = "all",
        format: str = "ffcsv",
        *,
        wait_for_job: bool = True,
        poll_interval: float = 10.0,
        max_wait: float = 900.0,
        **params: Any,
    ) -> FileResult:
        """Tabelle als Datei (Standard: Flatfile-CSV, kommt gezippt).

        Ist die Tabelle zu groß, legt GENESIS einen Auftrag an (``job=True``,
        benötigt Benutzername/Passwort). Mit ``wait_for_job`` wird auf das Ergebnis
        gewartet und es über ``data/resultfile`` geladen.
        """
        return self._file_with_job(
            "tablefile", name, area, format, wait_for_job, poll_interval, max_wait, **params
        )

    def timeseriesfile(self, name: str, area: str = "all", format: str = "csv", **params: Any) -> FileResult:
        wait = params.pop("wait_for_job", True)
        return self._file_with_job("timeseriesfile", name, area, format, wait, 10.0, 900.0, **params)

    def cube(self, name: str, area: str = "all", **params: Any) -> dict[str, Any]:
        return self.call("data", "cube", name=name, area=area, **params)

    def cubefile(self, name: str, area: str = "all", format: str = "csv", **params: Any) -> FileResult:
        return self.download("data", "cubefile", name=name, area=area, format=format, **params)

    def resultfile(self, name: str, area: str = "all", format: str = "ffcsv", **params: Any) -> FileResult:
        return self.download("data", "resultfile", name=name, area=area, format=format, **params)

    def _file_with_job(
        self, method: str, name: str, area: str, format: str,
        wait_for_job: bool, poll_interval: float, max_wait: float, **params: Any,
    ) -> FileResult:
        try:
            return self.download("data", method, name=name, area=area, format=format, **params)
        except GenesisError as exc:
            if exc.code != _JOB_REQUIRED_CODE or not wait_for_job or params.get("job"):
                raise
        try:
            self.download("data", method, name=name, area=area, format=format, job=True, **params)
            raise GenesisError(-1, "Auftrag erwartet, aber keine Rückmeldung erhalten")
        except GenesisJobPending as pending:
            if not pending.result_name:
                raise
            return self.wait_for_result(pending.result_name, format, poll_interval, max_wait)

    def wait_for_result(
        self, result_name: str, format: str = "ffcsv",
        poll_interval: float = 10.0, max_wait: float = 900.0,
    ) -> FileResult:
        """Wartet, bis ein Auftrag fertig ist, und lädt das Ergebnis."""
        deadline = time.monotonic() + max_wait
        while True:
            jobs = self.jobs(selection=result_name.split("_")[0] + "*")
            done = any(
                result_name in str(j.get("Content", "")) + str(j.get("Code", ""))
                and str(j.get("State", "")).lower() in {"fertig", "finished", "done"}
                for j in jobs
            )
            if done:
                return self.resultfile(result_name, area="all", format=format)
            if time.monotonic() > deadline:
                raise TimeoutError(f"Auftrag {result_name} nach {max_wait}s nicht fertig")
            time.sleep(poll_interval)
