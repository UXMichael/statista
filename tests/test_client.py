import io
import json
import zipfile
from urllib.parse import parse_qs

import httpx
import pytest

from statista import (
    GenesisAuthError,
    GenesisClient,
    GenesisError,
    GenesisNoDataError,
)
from statista.cli import main as cli_main


def make_client(handler, **kw):
    kw.setdefault("token", "T" * 32)
    return GenesisClient.regionalstatistik(transport=httpx.MockTransport(handler), **kw)


def status(code=0, content="erfolgreich", type_="Information", **extra):
    return {"Status": {"Code": code, "Content": content, "Type": type_}, **extra}


def test_credentials_in_header_and_params_in_form_body():
    seen = {}

    def handler(request: httpx.Request):
        seen["url"] = str(request.url)
        seen["headers"] = request.headers
        seen["form"] = parse_qs(request.content.decode())
        return httpx.Response(200, json=status(List=[{"Code": "12411-01-01-4"}]))

    with make_client(handler) as c:
        tables = c.tables("12411*", pagelength=5)

    assert tables == [{"Code": "12411-01-01-4"}]
    assert seen["url"] == "https://www.regionalstatistik.de/genesisws/rest/2020/catalogue/tables"
    assert seen["headers"]["username"] == "T" * 32
    assert "password" not in seen["headers"]
    assert seen["headers"]["content-type"] == "application/x-www-form-urlencoded; charset=UTF-8"
    assert seen["form"] == {"selection": ["12411*"], "pagelength": ["5"], "area": ["all"], "language": ["de"]}


def test_username_password_headers():
    def handler(request):
        assert request.headers["username"] == "USER"
        assert request.headers["password"] == "secret"
        return httpx.Response(200, json={"Status": "Sie wurden erfolgreich an- und abgemeldet!"})

    with make_client(handler, token=None, username="USER", password="secret") as c:
        assert "erfolgreich" in c.logincheck()["Status"]


def test_token_and_password_are_exclusive():
    with pytest.raises(ValueError):
        GenesisClient(token="x", password="y")


def test_unknown_parameter_rejected():
    with make_client(lambda r: httpx.Response(200, json={})) as c:
        with pytest.raises(TypeError):
            c.call("catalogue", "tables", foo="bar")


def test_logincheck_failure_raises_auth_error():
    def handler(request):
        return httpx.Response(200, json={"Status": "Sie konnten nicht angemeldet werden."})

    with make_client(handler) as c, pytest.raises(GenesisAuthError):
        c.logincheck()


def test_error_status_raises():
    def handler(request):
        return httpx.Response(200, json=status(-1, "Fehler", "Error"))

    with make_client(handler) as c, pytest.raises(GenesisError) as exc:
        c.metadata("table", "x")
    assert exc.value.code == -1


def test_catalogue_no_objects_returns_empty_list():
    def handler(request):
        return httpx.Response(200, json=status(104, "Es gibt keine Objekte", "Information", List=None))

    with make_client(handler) as c:
        assert c.statistics("99999*") == []


def _zip(name, data):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, data)
    return buf.getvalue()


FFCSV = "statistics_code;time;value\n12411;2023;1.234,5\n"


def test_tablefile_zip_is_unpacked_and_filters_sent():
    def handler(request):
        form = parse_qs(request.content.decode())
        assert form["regionalkey"] == ["05,09"]
        assert form["compress"] == ["true"]
        assert form["format"] == ["ffcsv"]
        return httpx.Response(
            200,
            content=_zip("12411-01-01-4_flat.csv", FFCSV.encode()),
            headers={"content-type": "application/zip",
                     "content-disposition": 'attachment; filename="12411-01-01-4.zip"'},
        )

    with make_client(handler) as c:
        res = c.tablefile("12411-01-01-4", regionalkey=["05", "09"], compress=True)
    assert res.is_zip
    assert res.filename == "12411-01-01-4.zip"
    assert res.text() == FFCSV


def test_tablefile_no_data_raises():
    def handler(request):
        return httpx.Response(200, json=status(104, "Es gibt keine Objekte"))

    with make_client(handler) as c, pytest.raises(GenesisNoDataError):
        c.tablefile("0000-0000")


def test_tablefile_large_table_runs_job_and_fetches_result(monkeypatch):
    calls = []

    def handler(request):
        path = request.url.path.rsplit("/", 2)[-2:]
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        calls.append(("/".join(path), form))
        if path == ["data", "tablefile"] and form.get("job") != "true":
            return httpx.Response(200, json=status(98, "Tabelle zu groß, bitte Auftrag", "Fehler"))
        if path == ["data", "tablefile"]:
            return httpx.Response(200, json=status(
                99, "Der Bearbeitungsauftrag wurde erstellt. Die Tabelle kann in Kürze als "
                    "Ergebnis mit folgendem Namen abgerufen werden: 12411-0001_123456789"))
        if path == ["catalogue", "jobs"]:
            return httpx.Response(200, json=status(List=[
                {"Code": "Werteabruf 12411-0001", "Content": "12411-0001_123456789", "State": "Fertig"}]))
        if path == ["data", "resultfile"]:
            assert form["name"] == "12411-0001_123456789"
            return httpx.Response(200, content=FFCSV.encode(), headers={"content-type": "text/csv"})
        raise AssertionError(path)

    with make_client(handler, token=None, username="U", password="P") as c:
        res = c.tablefile("12411-0001", poll_interval=0)
    assert res.text() == FFCSV
    assert [p for p, _ in calls] == ["data/tablefile", "data/tablefile", "catalogue/jobs", "data/resultfile"]


def test_dataframe():
    pd = pytest.importorskip("pandas")
    from statista import FileResult

    df = FileResult(FFCSV.encode(), "text/csv").dataframe()
    assert isinstance(df, pd.DataFrame)
    assert df.loc[0, "value"] == "1.234,5"


def test_from_env(monkeypatch):
    monkeypatch.setenv("REGIONALSTATISTIK_TOKEN", "abc")
    c = GenesisClient.from_env("regionalstatistik")
    assert c.base_url.startswith("https://www.regionalstatistik.de/")
    assert c._headers() == {"username": "abc"}


def test_cli_find(monkeypatch, capsys):
    def handler(request):
        return httpx.Response(200, json=status(Tables=[{"Code": "12411-0001"}]))

    real_init = GenesisClient.__init__

    def init(self, *a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        real_init(self, *a, **kw)

    monkeypatch.setattr(GenesisClient, "__init__", init)
    monkeypatch.setenv("DESTATIS_TOKEN", "abc")
    assert cli_main(["find", "Bevölkerung"]) == 0
    assert json.loads(capsys.readouterr().out)["Tables"][0]["Code"] == "12411-0001"


def test_whoami_is_get_without_credentials():
    def handler(request):
        assert request.method == "GET"
        assert "username" not in request.headers
        return httpx.Response(200, json={"User-Agent": "x"})

    with make_client(handler) as c:
        assert c.whoami() == {"User-Agent": "x"}


def test_http_401_with_flat_error_object_raises_auth_error():
    def handler(request):
        return httpx.Response(401, json={"Code": 15, "Content": "Sie sind nicht berechtigt", "Type": "ERROR"})

    with make_client(handler) as c, pytest.raises(GenesisAuthError) as exc:
        c.tables()
    assert exc.value.code == 15


def test_endpoints_cover_both_specs():
    from statista.endpoints import endpoints

    for db in ("destatis", "regionalstatistik"):
        eps = endpoints(db)
        assert len(eps) == 45
        assert eps[("data", "tablefile")].http_method == "POST"
        assert eps[("data", "tablefile")].auth
        assert {"name", "regionalkey", "format", "job"} <= eps[("data", "tablefile")].params
        assert not eps[("catalogue", "qualitysigns")].auth


def test_from_env_user_pwd_aliases(monkeypatch):
    monkeypatch.delenv("DESTATIS_TOKEN", raising=False)
    monkeypatch.setenv("DESTATIS_USER", "u")
    monkeypatch.setenv("DESTATIS_PWD", "p")
    assert GenesisClient.from_env("destatis")._headers() == {"username": "u", "password": "p"}


def test_save_unpacks_single_file_zip_unless_target_is_zip(tmp_path):
    from statista import FileResult

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("t_flat.csv", "a;b\n1;2\n")
    result = FileResult(buf.getvalue(), "application/zip")

    assert result.save(tmp_path / "t.csv") == 8
    assert (tmp_path / "t.csv").read_text() == "a;b\n1;2\n"
    result.save(tmp_path / "t.zip")
    assert (tmp_path / "t.zip").read_bytes() == buf.getvalue()


def test_umlauts_sent_as_utf8():
    def handler(request):
        assert parse_qs(request.content.decode("utf-8"))["term"] == ["Bevölkerung"]
        return httpx.Response(200, json=status(Tables=[]))

    with make_client(handler) as c:
        c.find("Bevölkerung", "tables")
