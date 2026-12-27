"""Conservation package build: files + manifest hashes + IPdA-like index."""
import asyncio
import hashlib
import json
import threading
import traceback
import warnings
import zipfile

import httpx
import pytest

from einvoice import WebhookConservationProvider, build_conservation_package
from einvoice.errors import (
    EInvoiceWarning,
    OutcomeUnknown,
    ProductionBlocked,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
)

XML_A = b"<FatturaElettronica>uno</FatturaElettronica>"
XML_B = b"<FatturaElettronica>due</FatturaElettronica>"


def test_build_package_hashes_and_index(tmp_path):
    src = tmp_path / "b.xml"
    src.write_bytes(XML_B)
    records = [
        {
            "filename": "IT01234567897_00001.xml",
            "content": XML_A,
            "invoice_number": "2026/0001",
            "invoice_date": "2026-01-15",
            "counterpart_vat": "RSSMRA80A01F205X",
        },
        {  # from path, signed variant
            "filename": "IT01234567897_00002.xml.p7m",
            "path": str(src),
            "invoice_number": "2026/0002",
            "invoice_date": "2026-02-10",
            "counterpart_vat": "09876543217",
        },
    ]
    zip_path = build_conservation_package(records, tmp_path / "out", package_name="conservazione_2026")
    assert zip_path.name == "conservazione_2026.zip"

    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())
        assert {"IT01234567897_00001.xml", "IT01234567897_00002.xml.p7m", "manifest.json", "pdd_index.xml"} == names
        assert zf.read("IT01234567897_00001.xml") == XML_A
        assert zf.read("IT01234567897_00002.xml.p7m") == XML_B

        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["algorithm"] == "SHA-256"
        by_name = {d["filename"]: d for d in manifest["documents"]}
        assert by_name["IT01234567897_00001.xml"]["sha256"] == hashlib.sha256(XML_A).hexdigest()
        assert by_name["IT01234567897_00002.xml.p7m"]["sha256"] == hashlib.sha256(XML_B).hexdigest()
        assert by_name["IT01234567897_00001.xml"]["invoice_number"] == "2026/0001"
        assert by_name["IT01234567897_00002.xml.p7m"]["counterpart_vat"] == "09876543217"

        index = zf.read("pdd_index.xml").decode()
        assert "IT01234567897_00001.xml" in index
        assert hashlib.sha256(XML_B).hexdigest() in index
        assert 'documenti="2"' in index


def test_build_package_rejects_empty_and_duplicates(tmp_path):
    with pytest.raises(ValueError):
        build_conservation_package([], tmp_path)
    with pytest.raises(ValueError, match="duplicato"):
        build_conservation_package(
            [{"filename": "a.xml", "content": b"x"}, {"filename": "a.xml", "content": b"y"}],
            tmp_path,
        )
    with pytest.raises(ValueError, match="content"):
        build_conservation_package([{"filename": "a.xml"}], tmp_path)


def test_webhook_provider_requires_url():
    with pytest.raises(ValueError):
        WebhookConservationProvider("")


RECORDS = [{"filename": "a.xml", "content": XML_A}]


def test_a_package_replaces_another_only_as_the_caller_says(tmp_path):
    """Lo stesso nome riscriveva in silenzio dieci anni di fatture. Chi rifà ogni volta il
    pacchetto dell'anno continua a farlo; adesso il pacchetto lo dice."""
    other = [{"filename": "b.xml", "content": XML_B}]
    first = build_conservation_package(RECORDS, tmp_path, package_name="2026-12")
    before = first.read_bytes()
    with pytest.raises(FileExistsError, match=r"2026-12\.zip"):
        build_conservation_package(other, tmp_path, package_name="2026-12", overwrite=False)
    assert first.read_bytes() == before

    with pytest.warns(EInvoiceWarning, match=r"2026-12\.zip esisteva già"):
        again = build_conservation_package(other, tmp_path, package_name="2026-12")
    assert again == first and first.read_bytes() != before
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        build_conservation_package(RECORDS, tmp_path, package_name="2026-12", overwrite=True)
        build_conservation_package(RECORDS, tmp_path, package_name="2027-01")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["2026-12.zip", "2027-01.zip"]


def test_two_packages_in_the_same_second_are_two_files(tmp_path):
    made = [build_conservation_package(RECORDS, tmp_path) for _ in range(3)]
    assert len({p.name for p in made}) == 3
    results: list = []
    barrier = threading.Barrier(8)

    def build() -> None:
        barrier.wait()
        results.append(build_conservation_package(RECORDS, tmp_path))

    threads = [threading.Thread(target=build) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(set(results)) == 8 and all(zipfile.is_zipfile(p) for p in results)


def test_an_error_leaves_no_package_behind(tmp_path):
    """Un file che manca a metà lasciava uno ZIP leggibile e incompleto."""
    records = [*RECORDS, {"filename": "b.xml", "path": str(tmp_path / "manca.xml")}]
    out = tmp_path / "out"
    with pytest.raises(FileNotFoundError):
        build_conservation_package(records, out, package_name="2026-12")
    assert list(out.iterdir()) == []


@pytest.mark.parametrize("twin", ["A.XML", "à.xml"])
def test_names_that_become_one_on_disk_are_duplicates(tmp_path, twin):
    """Estratti su Windows o su un Mac, il secondo cancellava il primo."""
    name = "a.xml" if twin == "A.XML" else "a\u0300.xml"
    with pytest.raises(ValueError, match="duplicato"):
        build_conservation_package(
            [{"filename": name, "content": b"x"}, {"filename": twin, "content": b"y"}], tmp_path)


_Client = httpx.AsyncClient


def _upload(tmp_path, monkeypatch, handler, **options):
    package = build_conservation_package(RECORDS, tmp_path, package_name="p", overwrite=True)
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: _Client(transport=httpx.MockTransport(handler), **kw))
    provider = WebhookConservationProvider("https://ponte.example/carica?token=SEGRETO",
                                           headers={"Authorization": "Bearer SEGRETO2"}, **options)
    return asyncio.run(provider.upload(package))


def test_the_reference_of_the_receiver_is_returned(tmp_path, monkeypatch):
    assert _upload(tmp_path, monkeypatch, lambda r: httpx.Response(200, json={"id": 7})) == "7"
    for body in ({"json": ["x"]}, {"text": "ok"}, {"json": {}}):
        assert _upload(tmp_path, monkeypatch, lambda r, b=body: httpx.Response(201, **b)) == "201:p.zip"


@pytest.mark.parametrize(("variable", "value"), [
    ("EINVOICE_BLOCK_PRODUCTION", "1"), ("EINVOICE_ENVIRONMENT", "sandbox"), ("EINVOICE_ENVIRONMENT", "simulator")])
def test_a_process_closed_to_production_sends_no_archive(tmp_path, monkeypatch, variable, value):
    """Lo staging con una copia del database mandava al conservatore le fatture vere."""
    monkeypatch.setenv(variable, value)
    sent = []
    with pytest.raises(ProductionBlocked, match=variable):
        _upload(tmp_path, monkeypatch, sent.append)
    assert sent == []


def test_an_address_for_tests_is_declared(tmp_path, monkeypatch):
    monkeypatch.setenv("EINVOICE_BLOCK_PRODUCTION", "1")
    answer = httpx.Response(200, json={"id": "prova"})
    assert _upload(tmp_path, monkeypatch, lambda r: answer, environment="sandbox") == "prova"
    monkeypatch.delenv("EINVOICE_BLOCK_PRODUCTION")
    for name in ("staging", "simulator"):
        with pytest.raises(ProviderConfigError, match="simulator"):
            _upload(tmp_path, monkeypatch, lambda r: answer, environment=name)


def _refused(_request):
    return httpx.Response(401, text="token SEGRETO2 scaduto")


def _down(_request):
    raise httpx.ConnectError("connessione rifiutata a https://ponte.example/carica?token=SEGRETO")


def _dropped(_request):
    raise httpx.ReadTimeout("nessuna risposta da ?token=SEGRETO")


@pytest.mark.parametrize(("handler", "error"), [
    (_refused, ProviderError), (_down, ProviderUnreachable), (_dropped, OutcomeUnknown)])
def test_a_failed_upload_says_what_to_do_without_the_address(tmp_path, monkeypatch, handler, error):
    """L'errore di httpx porta l'indirizzo intero, gettone compreso, nei log."""
    with pytest.raises(error) as caught:
        _upload(tmp_path, monkeypatch, handler)
    assert "SEGRETO" not in "".join(traceback.format_exception(caught.value))
    assert "ponte.example" in str(caught.value)
