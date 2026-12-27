"""Pagero: le risposte a una fattura ricevuta, e l'incasso di una inviata.

Le pagine, lette il 2026-12-26: https://pagero.github.io/puf-invoice-response/ e
https://pagero.github.io/puf-code-lists/. Gli esempi sono in https://github.com/pagero/puf-invoice-response.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any
from xml.etree import ElementTree as ET

import httpx
import pytest
from test_adapter_pagero import API, COMPANY, DOCUMENT, FILE, INVOICE, PAGE, _asked, _raw, _told, hub, run, script

from einvoice import Invoice, LineItem, get_renderer
from einvoice.errors import NotSupported, ProviderError, ValidationError
from wire_tools import ok, sale

_CBC = "{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}"
_PUF = "{urn:pagero:ExtensionComponent:1.0}"


def _parts(request: httpx.Request) -> dict[str, bytes]:
    mark = request.headers["content-type"].partition("boundary=")[2].encode()
    found = {}
    for piece in request.content.split(b"--" + mark)[1:-1]:
        head, _, body = piece.partition(b"\r\n\r\n")
        found[head.split(b'name="')[1].split(b'"')[0].decode()] = body[:-2]
    return found


def _answer(told: dict[str, Any], response: str, *more: Any, environment: str = "production",
            **said: Any) -> tuple[dict[str, bytes], ET.Element]:
    listed = response == "collected"
    wire = script(ok({"items": [told]}) if listed else ok(told), *more, ok({"id": "f2"}, 201))
    run(hub(wire, environment=environment).send_response(FILE if listed else DOCUMENT, response, **said))
    assert _asked(wire) == ("POST", f"{API}/file/v2/files")
    parts = _parts(wire.seen[-1])
    return parts, ET.fromstring(parts["payload"])


def _texts(root: ET.Element, *names: str) -> list[str | None]:
    return [next((one.text for one in root.iter(name)), None) for name in names]


def test_a_response_is_a_document_like_the_others():
    parts, root = _answer(_told(), "refused", reason="REF", note="Manca il numero d'ordine")
    key = root.findtext(f"{_CBC}ID")
    assert {name: value for name, value in parts.items() if name != "payload"} == {
        "sendMode": b"Production", "documentType": b"ApplicationResponse", "senderReference": f"{key}.xml".encode(),
        "sendingCompanyId": COMPANY.encode()}
    assert _texts(root, f"{_CBC}CustomizationID", f"{_PUF}receiverDocumentUUID", f"{_CBC}ResponseCode",
                  f"{_CBC}StatusReasonCode", f"{_CBC}StatusReason") == [
        "urn:pagero.com:puf:invoice_response:1.0", DOCUMENT, "RE", "REF", "Manca il numero d'ordine"]
    names = [one.text for one in root.iter("{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}"
                                           "PartyLegalEntity") for one in one]
    assert names == ["Beta Srl", "Acme inc."]


@pytest.mark.parametrize("told", [PAGE, b"", b"{}"], ids=["page", "nothing", "empty"])
def test_a_response_that_left_has_its_file(told):
    """«File successfully created», col suo ``id``: un'altra risposta non dice che è partita."""
    with pytest.raises(ProviderError, match="non si sa se la risposta è arrivata"):
        run(hub(script(ok(_told()), _raw(told))).send_response(DOCUMENT, "refused", reason="REF"))


def test_a_test_response_stays_a_test():
    parts, _root = _answer(_told(), "accepted", environment="sandbox")
    assert parts["sendMode"] == b"Certification"


@pytest.mark.parametrize("response, code", [
    ("acknowledged", "AB"), ("in_process", "IP"), ("accepted", "AP"), ("paid", "PD")])
def test_the_peppol_codes(response, code):
    _parts_sent, root = _answer(_told(), response)
    assert _texts(root, f"{_CBC}ResponseCode") == [code]


@pytest.mark.parametrize("response, said, code", [
    ("acknowledged", {}, "IP"), ("under_query", {"reason": "JUSTIF_ABS", "note": "Manca la bolla"}, "ON_HOLD"),
    ("disputed", {"reason": "QTE_ERR"}, "UQ"), ("refused", {"reason": "TX_TVA_ERR", "note": "Aliquota"}, "RE"),
    ("partly_accepted", {"reason": "QTE_ERR", "amount": Decimal("80")}, "PARTIALLY_ACCEPTED"),
    ("paid", {"amount": Decimal("122")}, "PAYMENT_INITIATED")])
def test_between_two_french_parties_the_codes_are_those_of_the_reform(response, said, code):
    """PUF-016, coi codici 204-211 della riforma."""
    _parts_sent, root = _answer(_told(countries=("FR", "FR")), response, **said)
    amount = f"{said['amount']:.2f}" if "amount" in said else None
    assert _texts(root, f"{_CBC}ResponseCode", f"{_PUF}ValueAmount") == [code, amount]


def test_a_collected_invoice_is_told_by_rate():
    """§ «PAYMENT_RECEIVED»: ``MEN`` per aliquota, IVA compresa. Il tipo di documento non è scritto: manca."""
    told = _told(countries=("FR", "FR"))
    parts, root = _answer(told, "collected", _raw(INVOICE), on=date(2026, 12, 20))
    assert "documentType" not in parts
    assert _texts(root, f"{_CBC}CustomizationID", f"{_PUF}senderDocumentUUID", f"{_CBC}ResponseCode",
                  f"{_PUF}TypeCode", f"{_PUF}ValueDate", f"{_PUF}ValuePercent", f"{_PUF}ValueAmount") == [
        "urn:pagero.com:puf:document_status:1.0", DOCUMENT, "PAYMENT_RECEIVED", "MEN", "2026-12-20", "22", "122.00"]


@pytest.mark.parametrize("response, reason, why", [
    ("refused", "", "vuole un motivo"), ("disputed", "", "vuole un motivo"), ("refused", "PERCHÉ NO", "è un codice"),
    ("forse", "", "sconosciuta")])
def test_a_response_without_its_reason_asks_nothing(response, reason, why):
    wire = script()
    with pytest.raises(ValueError, match=why):
        run(hub(wire).send_response(DOCUMENT, response, reason=reason))
    assert wire.seen == []


@pytest.mark.parametrize("countries, response, said, why", [
    (("SE", "IT"), "refused", {"reason": "TX_TVA_ERR"}, "codice di Peppol"),
    (("FR", "IT"), "refused", {"reason": "TX_TVA_ERR"}, "codice di Peppol"),
    (("FR", "FR"), "refused", {"reason": "REF", "note": "x"}, "codice della riforma"),
    (("FR", "FR"), "refused", {"reason": "TX_TVA_ERR"}, "spiegazione a parole"),
    (("FR", "FR"), "under_query", {"reason": "TX_TVA_ERR", "note": "x"}, "non va con")])
def test_the_reason_is_that_of_the_country_of_the_invoice(countries, response, said, why):
    wire = script(ok(_told(countries=countries)))
    with pytest.raises(ValidationError, match=why):
        run(hub(wire).send_response(DOCUMENT, response, **said))
    assert wire.calls == ["POST /oauth/v2/oauth-token", f"GET /document/v1/documents/{DOCUMENT}"]


@pytest.mark.parametrize("countries, response, why", [
    (("SE", "IT"), "disputed", "solo in Francia"), (("TR", "IT"), "accepted", "Turchia")])
def test_a_response_that_is_not_there(countries, response, why):
    with pytest.raises(NotSupported, match=why):
        run(hub(script(ok(_told(countries=countries)))).send_response(DOCUMENT, response, reason="REF"))


def test_a_partial_amount_with_two_rates_is_not_guessed():
    model = sale(renderer="ubl")[1]
    lines = [LineItem("a", Decimal(1), Decimal(100), Decimal(22)), LineItem("b", Decimal(1), Decimal(50), Decimal(10))]
    content = get_renderer("ubl").render(Invoice(number="1", date=model.date, seller=model.seller, buyer=model.buyer,
                                                 lines=lines)).content
    wire = script(ok({"items": [_told(countries=("FR", "FR"))]}), _raw(content))
    with pytest.raises(ValidationError, match="aliquot"):
        run(hub(wire).send_response(FILE, "collected", amount=Decimal("10")))
