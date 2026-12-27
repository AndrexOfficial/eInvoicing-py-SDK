"""I programmi di ``examples/`` girano per intero, ognuno in una cartella vuota e senza rete."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"
#: Per ogni programma, ciò che deve comparire nell'uscita.
EXPECTED = {
    "first_invoice": ["IT01234567897_00001.xml: imponibile 224.10, IVA 49.30, totale 273.40"],
    "send_in_simulator": ["delivered: simulator, delivered", "rejected:00404: simulator, rejected",
                          "timeout_after: dopo il controllo, received"],
    "sandbox_to_production": ["ambiente simulator", "pronto", "produzione ferma"],
    "receive_notification": ["HTTP 200, fattura InvoiceState.DELIVERED", "notifica falsa: HTTP 401",
                             "00404 Fattura duplicata", "che cosa fare:"],
    "received_invoice": ["allegato foglio lavori.txt", "integrazione INT-1: IVA 110.00"],
    "deferred_invoice": ["per 2 DDT, totale 417.24", "IT01234567897_000DX.xml", "IT01234567897_000DY.xml"],
    "receipt_and_closing": ["3 scontrini, 214.80", "IVA del mese, fattura compresa: 36.18"],
}
NEEDS_HTTPX = {"send_in_simulator", "sandbox_to_production", "receive_notification"}


def _run(name: str, where: Path, **environ: str) -> str:
    clean = {key: value for key, value in os.environ.items()
             if not key.startswith(("EINVOICE_", "APP_INVOICE_")) and key != "PYTHONPATH"}
    done = subprocess.run(
        [sys.executable, "-W", "error", str(EXAMPLES / f"{name}.py")], cwd=where, capture_output=True, text=True,
        timeout=60, env={**clean, "PYTHONPATH": str(ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1",
                         "PYTHONIOENCODING": "utf-8", **environ})
    assert done.returncode == 0, done.stderr
    assert done.stderr == ""
    return done.stdout


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_the_example_runs(name, tmp_path):
    if name in NEEDS_HTTPX:
        pytest.importorskip("httpx")
    out = _run(name, tmp_path)
    for piece in EXPECTED[name]:
        assert piece in out, out
    assert "da guardare" not in out  # gli esempi non hanno rilievi


def test_every_example_is_run_and_listed():
    programs = {path.stem for path in EXAMPLES.glob("*.py")}
    assert programs == {*EXPECTED, "fastapi_service"}
    page = (EXAMPLES / "README.md").read_text(encoding="utf-8")
    assert programs == set(re.findall(r"^\| \[(\w+)\.py\]\(\1\.py\)", page, re.MULTILINE))


def test_a_received_file_is_read_from_the_command_line(tmp_path):
    _run("first_invoice", tmp_path)
    broken = tmp_path / "rotta.xml"
    broken.write_bytes(b"<fattura>")
    script = [sys.executable, str(EXAMPLES / "received_invoice.py"), "IT01234567897_00001.xml", "rotta.xml"]
    done = subprocess.run(script, cwd=tmp_path, capture_output=True, text=True, timeout=60,
                          env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONIOENCODING": "utf-8",
                               "PYTHONDONTWRITEBYTECODE": "1"})
    assert done.returncode == 0, done.stderr
    assert "n. 2026/1" in done.stdout
    assert "file da rimandare a chi lo ha scritto" in done.stdout


def test_staging_stays_in_the_simulator(tmp_path):
    """La configurazione chiede la produzione, il processo la vieta: il programma lo dice e non si collega."""
    pytest.importorskip("httpx")
    out = _run("sandbox_to_production", tmp_path, APP_INVOICE_ENVIRONMENT="production", APP_INVOICE_USERNAME="x",
               APP_INVOICE_PASSWORD="segreto-da-non-stampare", EINVOICE_ENVIRONMENT="simulator")
    assert "da sistemare prima di mandare" in out
    assert "segreto-da-non-stampare" not in out


# ── l'esempio con FastAPI ─────────────────────────────────────────────

ORDER = {"customer": "Cliente Esempio S.p.A.", "vat_number": "09876543217", "sdi_code": "ABCDEFG",
         "street": "Corso Italia 2", "postcode": "20122", "city": "Milano", "province": "MI",
         "items": [{"description": "Tagliando", "quantity": 1, "unit_price": "180.00"}]}


@pytest.fixture
def service(monkeypatch):
    pytest.importorskip("fastapi", reason="l'esempio dichiara da sé FastAPI: in CI c'è un passo che lo installa")
    pytest.importorskip("httpx")
    for name in [key for key in os.environ if key.startswith(("EINVOICE_", "APP_INVOICE_", "APP_WEBHOOK_"))]:
        monkeypatch.delenv(name)
    monkeypatch.syspath_prepend(str(EXAMPLES))
    monkeypatch.delitem(sys.modules, "fastapi_service", raising=False)
    import fastapi_service

    yield fastapi_service
    sys.modules.pop("fastapi_service", None)


@pytest.fixture
def client(service):
    from fastapi.testclient import TestClient

    return TestClient(service.app)


@pytest.mark.filterwarnings("ignore:Using `httpx` with `starlette.testclient`")
def test_the_service_issues_and_follows_an_invoice(service, client):
    from einvoice.simulator import simulator_of

    created = client.post("/invoices", json=ORDER)
    assert (created.status_code, created.json()["total"], created.json()["warnings"]) == (202, "219.60", [])
    page = f"/invoices/{created.json()['number']}"
    assert client.get(page).json()["state"] == "sent"
    for hook in simulator_of(service.transport).webhooks():
        assert client.post("/webhooks/invoices", content=hook.body + b" ", headers=dict(hook.headers)).status_code == 401
        assert client.get(page).json()["state"] == "sent"
        assert client.post("/webhooks/invoices", content=hook.body, headers=dict(hook.headers)).status_code == 204
    assert client.get(page).json()["state"] == "delivered"


@pytest.mark.filterwarnings("ignore:Using `httpx` with `starlette.testclient`")
def test_the_service_checks_an_uncertain_sending_instead_of_repeating_it(service, client):
    service.transport = service.transport_for_provider("b2brouter", environment="simulator", scenario="timeout_after")
    number = client.post("/invoices", json=ORDER).json()["number"]
    assert client.get(f"/invoices/{number}").json()["todo"] == "check"
    after = client.post(f"/invoices/{number}/check").json()
    assert (after["todo"], after["state"]) == ("", "sent")
    assert service.RECORDS[number].provider_id


@pytest.mark.filterwarnings("ignore:Using `httpx` with `starlette.testclient`")
def test_the_service_refuses_what_it_cannot_use(client):
    assert client.post("/invoices", json={**ORDER, "customer": ""}).status_code == 422
    assert client.post("/invoices", json={**ORDER, "items": []}).status_code == 422
    assert "warnings" in client.post("/invoices", json={**ORDER, "vat_number": "123"}).json()
    assert client.get("/invoices/2026-99").status_code == 404
    assert client.post("/webhooks/invoices", content=b"x" * 5_000_001).status_code == 413
