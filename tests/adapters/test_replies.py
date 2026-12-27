"""Un invio senza identificativo resta in dubbio, e una pagina web non è un file.

Questi fornitori promettono un identificativo per ogni documento che prendono. Un servizio fermo, o il filtro di una
rete, risponde 200 con niente o con un JSON suo: una fattura mai arrivata sembrerebbe inviata. La stessa prova su
ogni adattatore, attraverso il simulatore, è in ``simulator/test_sim_odd_answers.py``.
"""
from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from einvoice.errors import OutcomeUnknown, ProviderError
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters._replies import file_bytes
from einvoice.transport.base import TransportConfig
from einvoice.transport.registry import get_transport
from wire_tools import ScriptedWire, ok, sale

#: Il fornitore, e ciò che gli serve per mandare.
ACCESS: dict[str, dict[str, Any]] = {
    "apix": {"username": "chiave", "password": "segreto", "extra": {"software": "Prova", "software_version": "1"}},
    "b2brouter": {"api_key": "prod_1", "company_id": "211162"},
    "billit": {"api_key": "chiave", "company_id": "1005721"},
    "datev": {"api_key": "gettone", "company_id": "traffiqx-1",
              "extra": {"client_id": "app", "app_name": "Prova/1", "view_pdf": lambda invoice: b"%PDF-1.7 prova"}},
    "ecosio": {"username": "utente", "password": "parola", "extra": {"app_key": "chiave"}},
    "fattura_elettronica_api": {"username": "utente", "password": "parola"},
    "galaxygw": {"extra": {"client_id": "app", "client_secret": "segreto"}},
    "infocert": {"api_key": "gettone"},
    "invoicetronic": {"api_key": "ik_live_1"},
    "maventa": {"extra": {"client_id": "app", "client_secret": "segreto", "vendor_api_key": "prodotto"}},
    "openapi_it": {"api_key": "gettone"},
    "pagero": {"username": "utente", "password": "parola", "extra": {"client_id": "app", "client_secret": "segreto"}},
    "qvalia": {"api_key": "chiave", "company_id": "100000"},
    "storecove": {"api_key": "chiave", "company_id": "100000"},
    "tradeshift": {"api_key": "gettone", "extra": {"document_types": {"invoice": "ubl.invoice.2.1.de"}}},
}
#: Chi parla con lo SdI prende una FatturaPA, gli altri una UBL.
ITALIAN = ("fattura_elettronica_api", "infocert", "invoicetronic", "openapi_it")
PAGE = b"\n<!doctype html><html><body>Maintenance</body></html>"


def _wire(told: httpx.Response) -> ScriptedWire:
    token = ok({"access_token": "gettone", "expires_in": 3600})
    return ScriptedWire(told, routes={"POST /oauth-token": token, "POST /oauth2/token": token})


def _document(key: str) -> tuple[Any, Any]:
    return sale(renderer="fatturapa" if key in ITALIAN else "ubl")


@pytest.mark.parametrize("key", ACCESS)
@pytest.mark.parametrize("told", [httpx.Response(200), ok({}), ok({"status": "ok"})], ids=["nothing", "empty", "other"])
def test_a_sending_without_its_identifier_may_have_left(key, told):
    transport = transport_for_provider(key, environment="production", wire=_wire(told), **ACCESS[key])
    with pytest.raises(OutcomeUnknown, match="prima di ritrasmettere"):
        asyncio.run(transport.transmit(*_document(key)))


# Apix e DATEV non avevano un indirizzo: con la 0.12 non partiva niente.
@pytest.mark.parametrize("key", [key for key in ACCESS if key not in ("apix", "datev")])
def test_the_form_of_0_12_says_what_it_said(key):
    transport = get_transport("hub", TransportConfig(name=key, sandbox=False, wire=_wire(ok({})), **ACCESS[key]))
    result = asyncio.run(transport.transmit(*_document(key)))
    assert (result.status, result.provider_id) == ("submitted", None)


@pytest.mark.parametrize("called", ["contratto.pdf", "righe.csv", ""])
def test_a_page_in_place_of_a_file_is_an_error(called):
    with pytest.raises(ProviderError, match="pagina web"):
        file_bytes("pagero", {"_content": PAGE}, called)


@pytest.mark.parametrize("called, content", [
    ("condizioni.HTML", PAGE), ("disegno.svg", b'<svg xmlns="http://www.w3.org/2000/svg"/>'),
    ("righe.csv", b"riga;importo\n1;12,50\n"), ("foto.jpg", b"\xff\xd8\xff\xe0")])
def test_a_file_of_any_kind_stays_as_it_arrived(called, content):
    assert file_bytes("pagero", {"_content": content}, called) == content
