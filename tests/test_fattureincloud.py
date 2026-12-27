"""Fatture in Cloud: i dati partono, il file lo scrive lui, e si controlla.

La forma delle risposte viene da
https://github.com/fattureincloud/openapi-fattureincloud, letta il 2026-12-26.
"""
from __future__ import annotations

import asyncio
import dataclasses
from datetime import date, datetime
from decimal import Decimal

import httpx
import pytest

from einvoice import Invoice, LineItem, Party
from einvoice.enums import (
    DocumentType,
    PaymentMeans,
    TransmissionFormat,
    VatExigibility,
    VatNature,
    WithholdingType,
)
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    SandboxUnavailable,
    ValidationError,
)
from einvoice.formats import get_renderer
from einvoice.models import (
    Address,
    Attachment,
    BankAccount,
    DocumentReference,
    Payment,
    SocialSecurityFund,
    TransportDetails,
    WithholdingTax,
)
from einvoice.transport import TransportConfig, get_transport, transport_for_provider
from einvoice.transport._fic_document import DOCUMENT_TYPES, differences, dropped, issued_document, split_number
from wire_tools import ScriptedWire, lost, ok

VAT_TYPES = ok({"data": [
    {"id": 7, "value": 22, "description": "Scissione dei pagamenti", "e_invoice": True, "ei_type": 0},
    {"id": 0, "value": 22, "description": "", "e_invoice": True, "ei_type": 0},
    {"id": 3, "value": 10, "description": "", "e_invoice": True},
    {"id": 40, "value": 0, "description": "Vecchia", "e_invoice": True, "ei_type": "2.2", "is_disabled": True},
    {"id": 41, "value": 0, "description": "Non soggetta", "e_invoice": True, "ei_type": "2.2"},
    {"id": 50, "value": 0, "description": "Esente art. 10 n. 18", "e_invoice": True, "ei_type": "4"},
    {"id": 51, "value": 0, "description": "Esente art. 10 n. 20", "e_invoice": True, "ei_type": "N4"},
]})


def _invoice(**changes) -> Invoice:
    invoice = Invoice(
        number="107/FPA", date=date(2026, 12, 26),
        seller=Party(name="Trattoria Prova Srl", vat_number="01234567897",
                     address=Address("Via Roma 1", "20100", "Milano", "MI")),
        buyer=Party(name="Cliente Srl", vat_number="IT 09876543217", sdi_code="ABCDEF1",
                    address=Address("Via Po 2", "10100", "Torino", "TO")),
        lines=[LineItem("Cena", Decimal("2"), Decimal("1234567.12345678"), Decimal("22"), unit_of_measure="PZ")],
        payments=[Payment(PaymentMeans.BANK_TRANSFER, account=BankAccount("IT60X0542811101000000123456"))])
    return dataclasses.replace(invoice, **changes)


def _xml(invoice: Invoice) -> httpx.Response:
    return httpx.Response(200, content=get_renderer("fatturapa").render(invoice).content,
                          headers={"Content-Type": "text/xml"})


def _wire(invoice: Invoice, **routes) -> ScriptedWire:
    return ScriptedWire(routes={
        "GET /info/vat_types": VAT_TYPES,
        "POST /c/7/issued_documents": ok({"data": {"id": 42}}),
        "GET /42/e_invoice/xml": _xml(invoice),
        "POST /42/e_invoice/send": ok({"data": {"name": "CARICATO"}}), **routes})


def _transport(wire: ScriptedWire, **extra):
    return get_transport("fattureincloud", TransportConfig(
        name="fattureincloud", api_key="segreto", company_id="7", environment="production", wire=wire, extra=extra))


def _send(invoice: Invoice, wire: ScriptedWire, **extra):
    return asyncio.run(_transport(wire, **extra).transmit(get_renderer("fatturapa").render(invoice), invoice))


# ── ciò che parte ───────────────────────────────────────────────────────────


def test_the_document_follows_the_documented_schema():
    wire = _wire(_invoice())
    result = _send(_invoice(), wire)
    assert wire.calls == ["GET /c/7/info/vat_types", "POST /c/7/issued_documents",
                          "GET /c/7/issued_documents/42/e_invoice/xml",
                          "POST /c/7/issued_documents/42/e_invoice/send"]
    data = wire.body(1)["data"]
    # ``number`` è un intero e il sezionale sta a parte; l'IVA va per ``id``.
    assert (data["number"], data["numeration"], data["type"]) == (107, "/FPA", "invoice")
    assert data["items_list"][0]["vat"] == {"id": 0, "value": 22}
    assert data["ei_data"] == {"payment_method": "MP05", "vat_kind": "I", "bank_beneficiary": None,
                               "bank_iban": "IT60X0542811101000000123456", "bank_name": None}
    assert data["entity"]["vat_number"] == "IT09876543217" and data["entity"]["country"] == "Italia"
    assert (result.status, result.provider_id, result.environment) == ("submitted", "42", "production")
    assert result.raw["xml"].startswith("<?xml"), "il documento fiscale è quello scritto da Fatture in Cloud"
    assert result.transmitted == result.raw["xml"].encode() and not result.resumable


def test_amounts_travel_as_exact_decimals_not_floats():
    """Con ``float`` 1234567.12345678 sarebbe partito 1234567.123456780007."""
    wire = _wire(_invoice())
    _send(_invoice(), wire)
    assert b'"net_price": 1234567.12345678' in wire.seen[1].content and b'"qty": 2' in wire.seen[1].content


@pytest.mark.parametrize("number, expected", [("107", (107, "")), ("107/FPA", (107, "/FPA")), ("12-B", (12, "-B"))])
def test_a_number_splits_into_an_integer_and_its_series(number, expected):
    assert split_number(number) == expected


@pytest.mark.parametrize("number", ["FT-1", "007", "0", "", "/A"])
def test_a_number_the_provider_would_change_is_refused(number):
    with pytest.raises(ValidationError, match="altro numero"):
        split_number(number)


_LINE = _invoice().lines[0]


def _tax(kind: WithholdingType, amount: str = "493826.85", rate: str = "20") -> WithholdingTax:
    return WithholdingTax(Decimal(amount), Decimal(rate), kind)


def _fund(kind: str, amount: str = "4.00") -> SocialSecurityFund:
    return SocialSecurityFund(kind, Decimal(4), Decimal(amount), Decimal("100.00"), Decimal(22))


@pytest.mark.parametrize("name, advice, change", [
    ("tipo documento TD17", "nel pannello di Fatture in Cloud, alla voce Autofatture",
     {"document_type": DocumentType.SELF_INVOICE_FOREIGN_SERVICES}),
    ("tipo documento TD07", "in forma ordinaria", {"document_type": DocumentType.SIMPLIFIED_INVOICE}),
    ("valuta USD", "gli importi vanno in euro", {"currency": "USD"}),
    ("ritenuta", "non l'Enasarco", {"withholdings": [_tax(WithholdingType.ENASARCO)]}),
    ("ritenuta", "una ritenuta d'acconto",
     {"withholdings": [_tax(WithholdingType.NATURAL_PERSON), _tax(WithholdingType.LEGAL_PERSON)]}),
    ("ritenuta", "un'altra ritenuta",
     {"withholdings": [_tax(WithholdingType.ENPAM), _tax(WithholdingType.INPS)]}),
    ("ritenuta", "passano", {"withholdings": [_tax(WithholdingType.NATURAL_PERSON, "1.00", "0")]}),
    ("cassa previdenziale", "due casse", {"funds": [_fund("TC01"), _fund("TC04"), _fund("TC06")]}),
    ("cassa previdenziale", "una rivalsa INPS", {"funds": [_fund("TC22"), _fund("TC22")]}),
    ("cassa previdenziale", "l'importo che dà la sua percentuale", {"funds": [_fund("TC01", "5.00")]}),
    ("allegati", "si uniscono in un PDF", {"attachments": [Attachment("a.pdf", b"%PDF"), Attachment("b.pdf", b"%PDF")]}),
    ("allegati", "il file deve essere un PDF", {"attachments": [Attachment("a.txt", b"testo")]}),
    ("allegati", "può arrivare a 3,7 MB", {"attachments": [Attachment("a.pdf", bytes(3_750_001))]}),
    ("dati di trasporto", "non hanno un campo", {"transport": TransportDetails(gross_weight=Decimal("12.5"))}),
    ("dati di trasporto", "ora di partenza", {"transport": TransportDetails(start=datetime(2026, 12, 26, 8, 30))}),
    ("documenti collegati", "la sua data", {"references": [DocumentReference("ddt", "1")]}),
    ("documenti collegati", "vanno citati nella causale",
     {"references": [DocumentReference("commercial_document", "0001-0002", date(2026, 12, 1))]}),
    ("pagamenti con modalità diverse", "una sola modalità di pagamento",
     {"payments": [Payment(PaymentMeans.CASH), Payment(PaymentMeans.CARD)]}),
])
def test_what_would_be_lost_is_refused_by_name(name, advice, change):
    """Fatture in Cloud emetterebbe una fattura diversa, senza un errore. Chi legge deve sapere che cosa fare."""
    invoice = _invoice(**change)
    assert dropped(invoice) == [name]
    with pytest.raises(ValidationError, match="la fattura emessa sarebbe un'altra") as caught:
        issued_document(invoice, {"22": 0}, "Italia")
    assert f"{name[0].upper()}{name[1:]}: " in str(caught.value) and advice in str(caught.value)
    assert "un intermediario che riceve il file già pronto" in str(caught.value)


def test_every_field_of_the_model_is_decided():
    """Un campo nuovo della fattura o della riga deve essere mandato o dichiarato
    innocuo: scritto qui, non dimenticato."""
    sent = {"number", "date", "seller", "buyer", "lines", "document_type", "currency", "causale", "payments",
            "recipient_code", "recipient_pec", "split_payment", "exigibility", "references", "allowances_charges",
            "withholdings", "attachments", "stamp_duty", "funds", "transport", "art73", "rounding"}
    # Il formato lo decide il codice destinatario; la commessa parte con l'ordine a cui appartiene; gli altri non
    # entrano nella FatturaPA.
    harmless = {"transmission_format", "buyer_reference", "payment_terms_note", "variation", "variation_event_date"}
    assert {f.name for f in dataclasses.fields(Invoice)} == sent | harmless
    line_sent = {"description", "quantity", "unit_price", "vat_rate", "unit_of_measure", "nature", "article_code",
                 "exemption_reason", "discounts", "article_code_type", "period_start", "period_end", "management_data",
                 "article_codes"}
    assert {f.name for f in dataclasses.fields(LineItem)} == line_sent | {"category"}


def test_a_payment_method_is_required():
    with pytest.raises(ValidationError, match="modalità di pagamento"):
        issued_document(_invoice(payments=[]), {"22": 0}, "Italia")


def test_a_credit_note_names_the_invoice_it_corrects():
    note = _invoice(document_type=DocumentType.CREDIT_NOTE,
                    references=[DocumentReference("invoice", "99/FPA", date(2026, 12, 1))])
    data = issued_document(note, {"22": 0}, "Italia")["data"]
    assert data["type"] == DOCUMENT_TYPES[DocumentType.CREDIT_NOTE] == "credit_note"
    assert (data["ei_data"]["invoice_number"], data["ei_data"]["invoice_date"]) == ("99/FPA", "2026-12-01")


def test_split_payment_asks_only_the_net_amount():
    invoice = _invoice(exigibility=VatExigibility.SPLIT_PAYMENT)
    data = issued_document(invoice, {"22": 0}, "Italia")["data"]
    assert data["use_split_payment"] is True and data["ei_data"]["vat_kind"] == "S"
    assert data["payments_list"][0]["amount"] == invoice.taxable_total()


# ── l'aliquota ──────────────────────────────────────────────────────────────


def _exempt(nature: VatNature, reason: str | None = None) -> Invoice:
    return _invoice(lines=[dataclasses.replace(_LINE, vat_rate=Decimal("0"), nature=nature, exemption_reason=reason)])


def test_an_exempt_line_uses_the_only_rate_with_its_nature():
    invoice = _exempt(VatNature.NOT_SUBJECT, "Non soggetta")
    wire = _wire(invoice)
    _send(invoice, wire)
    assert wire.body(1)["data"]["items_list"][0]["vat"]["id"] == 41, "quella disattivata non conta"


def test_two_rates_with_the_same_nature_are_not_guessed():
    """Il riferimento normativo lo scrive l'aliquota scelta."""
    invoice = _exempt(VatNature.EXEMPT, "Esente")
    with pytest.raises(ProviderConfigError) as caught:
        _send(invoice, _wire(invoice))
    assert str(caught.value) == (
        "Su Fatture in Cloud ci sono 2 aliquote IVA con la natura N4: Esente art. 10 n. 18 (id 50); Esente art. 10 n. "
        "20 (id 51). Per scegliere, la riga della fattura deve riportare lo stesso riferimento normativo di una di "
        "queste. Chi gestisce il programma può anche indicarne una per tutte le righe N4.")
    named = _exempt(VatNature.EXEMPT, "Esente art. 10 n. 20")
    wire = _wire(named)
    _send(named, wire)
    assert wire.body(1)["data"]["items_list"][0]["vat"]["id"] == 51


def test_declared_rates_spare_the_question():
    invoice = _exempt(VatNature.EXEMPT, "Esente")
    wire = _wire(invoice)
    _send(invoice, wire, vat_ids={"N4": 50})
    assert wire.calls[0] == "POST /c/7/issued_documents"
    assert wire.body(0)["data"]["items_list"][0]["vat"]["id"] == 50


def test_a_missing_rate_says_how_to_give_it():
    invoice = _invoice(lines=[dataclasses.replace(_LINE, vat_rate=Decimal("5"))])
    with pytest.raises(ProviderConfigError, match=r"nessuna aliquota IVA al 5% .* alla voce Aliquote IVA\.$"):
        _send(invoice, _wire(invoice))


# ── il controllo del file ───────────────────────────────────────────────────


@pytest.mark.parametrize("what, other", [
    ("numero", {"number": "107"}),
    ("data", {"date": date(2026, 12, 25)}),
    ("totale", {"lines": [dataclasses.replace(_LINE, unit_price=Decimal("1"))]}),
    ("partita IVA del cedente", {"seller": dataclasses.replace(_invoice().seller, vat_number="01879020517")}),
    ("riepilogo IVA", {"lines": [dataclasses.replace(_LINE, vat_rate=Decimal("10"))]}),
    ("tipo documento", {"document_type": DocumentType.DEBIT_NOTE}),
])
def test_a_different_invoice_never_reaches_sdi(what, other):
    wire = _wire(_invoice(**other))
    result = _send(_invoice(), wire)
    assert result.status == "error" and what in result.message and "Non è stata mandata a SdI" in result.message
    assert result.provider_id == "42", "il documento esiste: il suo id non si perde"
    assert not any(c.endswith("/e_invoice/send") for c in wire.calls)
    assert result.resumable and result.transmitted is None, "si riprende dopo averlo corretto nel pannello"


def test_an_unreadable_file_is_a_difference():
    assert differences(_invoice(), "<html/>")[0].startswith("il file non si legge")


# ── gli errori dopo la creazione ────────────────────────────────────────────


def test_a_failed_hand_off_to_sdi_is_not_a_success():
    wire = _wire(_invoice(), **{"POST /42/e_invoice/send": httpx.Response(503, text="manutenzione")})
    result = _send(_invoice(), wire)
    assert result.status == "error" and result.provider_id == "42"
    assert "L'invio si riprende da lì, senza creare un altro documento" in result.message
    assert "inviato a SdI" not in result.message and result.raw["retry"] == "send_existing"
    assert result.resumable and result.transmitted is None, "a SdI non è arrivato niente"


@pytest.mark.parametrize("answer", [lost(), httpx.Response(500, text="errore interno")])
def test_a_lost_hand_off_is_unknown_and_asks_for_the_status_first(answer):
    result = _send(_invoice(), _wire(_invoice(), **{"POST /42/e_invoice/send": answer}))
    assert result.status == "unknown" and "Va controllato lo stato" in result.message
    assert "se la fattura non risulta inviata" in result.message and result.raw["retry"] == "send_existing"
    assert result.resumable and result.transmitted == result.raw["xml"].encode(), "il file può essere a SdI"


def test_a_creation_without_an_id_is_unknown():
    for answer in (ok({"data": {}}), httpx.Response(200, text="<html>manutenzione</html>")):
        with pytest.raises(OutcomeUnknown):
            _send(_invoice(), _wire(_invoice(), **{"POST /c/7/issued_documents": answer}))


@pytest.mark.parametrize("odd", [{}, {"data": []}, {"data": 5}, {"data": [1]}])
def test_an_account_list_that_is_not_one_does_not_accuse_the_invoice(odd):
    """Le aliquote si leggono una volta: una risposta storta presa per buona
    fermava ogni invio seguente dello stesso trasporto."""
    answers = [ok(odd), VAT_TYPES]
    transport = _transport(_wire(_invoice(), **{"GET /info/vat_types": lambda _: answers.pop(0)}))
    sending = get_renderer("fatturapa").render(_invoice()), _invoice()
    with pytest.raises(ProviderError, match="non porta le aliquote"):
        asyncio.run(transport.transmit(*sending))
    assert asyncio.run(transport.transmit(*sending)).provider_id == "42"


def test_a_country_list_that_is_not_one_does_not_accuse_the_invoice():
    abroad = dataclasses.replace(_invoice().buyer, vat_number="DE136695976", country_code="DE", sdi_code="XXXXXXX",
                                 address=Address("Hauptstr. 1", "10115", "Berlin", None, "DE"))
    wire = _wire(_invoice(), **{"GET /info/detailed_countries": ok({})})
    with pytest.raises(ProviderError, match="non porta i paesi") as caught:
        _send(_invoice(buyer=abroad), wire)
    assert not isinstance(caught.value, ProviderConfigError)


def test_the_reason_of_a_refusal_is_the_providers_own():
    refused = ok({"error": {"message": "Il totale dei pagamenti non corrisponde al totale da pagare.",
                            "validation_result": None}}, 422)
    with pytest.raises(DocumentRejected, match="Il totale dei pagamenti non corrisponde"):
        _send(_invoice(), _wire(_invoice(), **{"POST /c/7/issued_documents": refused}))
    with pytest.raises(CredentialsRejected) as caught:
        _send(_invoice(), _wire(_invoice(), **{"GET /info/vat_types": ok({"error": {"message": "no"}}, 401)}))
    assert "segreto" not in str(caught.value)


# ── lo stato e la ricerca ───────────────────────────────────────────────────

#: ``ei_status`` in ``models/schemas/IssuedDocument.yaml``.
_WORDS = {"attempt": "pending", "missing": "error", "not_sent": "pending", "sent": "pending", "pending": "pending",
          "processing": "pending", "error": "error", "discarded": "rejected", "not_delivered": "not_delivered",
          "accepted": "accepted", "rejected": "rejected", "no_response": "accepted",
          "manual_accepted": "accepted", "manual_rejected": "rejected"}


@pytest.mark.parametrize("word, status", _WORDS.items())
def test_every_documented_status_is_read(word, status):
    wire = ScriptedWire(routes={"GET /issued_documents/42": ok({"data": {"id": 42, "ei_status": word}}),
                                "GET /e_invoice/error_reason": ok({"data": {"code": "00404", "reason": "doppia"}})})
    found = asyncio.run(_transport(wire).fetch_status("42"))
    assert (found.status, found.sdi_status) == (status, word)
    # Senza ``fieldset=detailed`` la risposta non porta ``ei_status``.
    assert wire.seen[0].url.params["fieldset"] == "detailed"
    if word == "discarded":
        assert found.message == "00404 doppia"
    assert found.resumable is (word in ("not_sent", "error")), "solo ciò che non è partito si riprende"


def test_an_id_cannot_walk_the_path():
    wire = ScriptedWire(ok({"data": {"ei_status": "sent"}}))
    asyncio.run(_transport(wire).fetch_status("../../8/issued_documents/1"))
    assert wire.seen[0].url.raw_path.startswith(b"/c/7/issued_documents/..%2F..%2F8%2Fissued")


# ── la prova ────────────────────────────────────────────────────────────────


def _in_test(wire: ScriptedWire, **options):
    return get_transport("fattureincloud", TransportConfig(**{
        "name": "fattureincloud", "api_key": "segreto", "company_id": "7", "environment": "sandbox",
        "confirm_test_credentials": True, "wire": wire, **options}))


def test_a_test_is_checked_by_the_provider_and_never_sent_to_sdi():
    """``options.dry_run``: «If set to true the e-invoice will not be sent to the SDI»
    (https://developers.fattureincloud.it/docs/guides/e-invoice-management/)."""
    invoice = _invoice()
    wire, live = _wire(invoice), _wire(invoice)
    result = asyncio.run(_in_test(wire).transmit(get_renderer("fatturapa").render(invoice), invoice))
    _send(invoice, live)

    assert wire.calls == live.calls, "le stesse chiamate della produzione"
    assert wire.body(-1) == {"data": {}, "options": {"dry_run": True}}
    assert live.body(-1) == {"data": {}} and wire.body(1) == live.body(1)
    assert (result.status, result.provider_id, result.environment) == ("submitted", "42", "sandbox")
    assert "non lo manda a SdI" in result.message


def test_a_test_company_may_have_a_vat_number_of_its_own():
    """Da vero il cedente si confronta; in prova l'azienda è un'altra per definizione, e la prova
    non finirebbe mai."""
    invoice = _invoice()
    other = dataclasses.replace(invoice.seller, vat_number="01879020517")
    result = asyncio.run(_in_test(_wire(_invoice(seller=other))).transmit(
        get_renderer("fatturapa").render(invoice), invoice))
    assert (result.status, result.environment) == ("submitted", "sandbox")


@pytest.mark.parametrize("written", ["production", "sandbox", None])
def test_what_somebody_writes_on_the_transport_does_not_change_a_test(written):
    invoice = _invoice()
    wire = _wire(invoice)
    transport = _in_test(wire)
    transport.environment = written
    result = asyncio.run(transport.transmit(get_renderer("fatturapa").render(invoice), invoice))

    assert wire.body(-1) == {"data": {}, "options": {"dry_run": True}}
    assert "non lo manda a SdI" in result.message and result.environment == "sandbox"


def test_a_test_waits_for_nothing():
    """Lo stato resta «non inviato»: consigliare di mandarlo sarebbe un giro a vuoto."""
    wire = ScriptedWire(ok({"data": {"ei_status": "not_sent"}}), ok({"data": {"ei_status": "not_sent"}}))
    waiting = asyncio.run(_in_test(wire).fetch_status("42"))
    assert "non lo manda a SdI" in waiting.message and not waiting.resumable
    assert "l'invio va ripreso" in asyncio.run(_transport(wire).fetch_status("42")).message


@pytest.mark.parametrize("build", [
    lambda wire: _in_test(wire, confirm_test_credentials=False),
    lambda wire: transport_for_provider("fattureincloud", api_key="segreto", company_id="7", wire=wire,
                                        environment="sandbox"),
])
def test_a_test_needs_a_company_declared_for_testing(build):
    """Il documento resta nell'account col suo numero: in quello vero è un buco nella numerazione."""
    wire = ScriptedWire()
    with pytest.raises(SandboxUnavailable, match=r"resta nell'account.*confirm_test_credentials=True"):
        build(wire)
    assert wire.seen == []


def test_a_send_without_the_flag_stops_before_leaving(monkeypatch):
    """Se l'adattatore lo dimentica, la richiesta non parte."""
    wire = _wire(_invoice())
    transport = _in_test(wire)
    monkeypatch.setattr(transport._gate, "marked", lambda url, sent: (url, sent))
    with pytest.raises(SandboxUnavailable, match="dry_run"):
        asyncio.run(transport.send_existing("42"))
    assert wire.seen == []


@pytest.mark.parametrize("body", [
    {"options": {"dry_run": "true"}}, {"options": {"dry_run": 1}}, {"options": {"dry_run": False}},
    {"options.dry_run": None}, {"dry_run": True}, {"options": True}, {}, None,
])
def test_only_the_documented_boolean_is_a_test(body):
    """La specifica vuole ``true``: un testo potrebbe non valere, e la fattura partirebbe."""
    wire = ScriptedWire(routes={"POST ": ok()})
    transport = _in_test(wire)

    async def post():
        async with transport.wire.http(timeout=1.0) as client:
            await client.post(f"{transport.base}/c/7/issued_documents/42/e_invoice/send", json=body)

    with pytest.raises(SandboxUnavailable, match="dry_run"):
        asyncio.run(post())
    assert wire.seen == []


def _recover(documents: list[dict], xml: httpx.Response | None = None):
    wire = ScriptedWire(routes={"GET /42/e_invoice/xml": xml or _xml(_invoice()),
                                "GET /c/7/issued_documents": ok({"data": documents})})
    invoice = _invoice()
    found = asyncio.run(_transport(wire).recover(get_renderer("fatturapa").render(invoice), invoice))
    assert wire.seen[0].url.params["q"] == "number = 107 and date = '2026-12-26'"
    return found


def test_recover_finds_the_document_by_number_series_and_date():
    found = _recover([{"id": 1, "numeration": "/A", "ei_status": "sent"},
                      {"id": 42, "numeration": "/FPA", "ei_status": "processing"}])
    assert (found.state, found.result.provider_id, found.result.status) == ("received", "42", "submitted")
    assert found.result.transmitted == _xml(_invoice()).content and not found.result.resumable


def test_a_file_that_cannot_be_read_again_does_not_undo_the_sending():
    found = _recover([{"id": 42, "numeration": "/FPA", "ei_status": "sent"}], httpx.Response(503, text="manutenzione"))
    assert (found.state, found.result.status, found.result.transmitted) == ("received", "submitted", None)
    assert "si può scaricare dal pannello" in found.message


@pytest.mark.parametrize("word", ["not_sent", "error"])
def test_recover_tells_a_created_document_from_a_sent_one(word):
    found = _recover([{"id": 42, "numeration": "/FPA", "ei_status": word}])
    assert found.state == "received" and found.result.status == "error" and "non è partito per SdI" in found.message
    assert found.result.resumable and found.result.transmitted is None
    assert found.result.raw["retry"] == "send_existing"


# ── un secondo tentativo ────────────────────────────────────────────────────


def _resend(documents: list[dict], *, written: Invoice | None = None, source: str = "model"):
    """Un secondo invio, quando nell'account ci sono ``documents``."""
    invoice = _invoice(lines=[LineItem("Cena", Decimal("2"), Decimal("10.50"), Decimal("22"))])
    wire = _wire(written or invoice, **{"GET /c/7/issued_documents": ok({"data": documents})})
    rendered = get_renderer("fatturapa").render(invoice)
    transport, given = (_transport(wire), invoice) if source == "model" else (_file_transport(wire), _AlreadyWritten())
    return asyncio.run(transport.resend(rendered, given)), wire


@pytest.mark.parametrize("source", ["model", "file"])
@pytest.mark.parametrize("word", ["not_sent", "error"])
def test_a_second_try_sends_the_document_that_already_exists(word, source):
    """Un secondo ``transmit`` lascerebbe nell'account due fatture con lo stesso numero."""
    result, wire = _resend([{"id": 42, "numeration": "/FPA", "ei_status": word}], source=source)
    assert (result.status, result.provider_id) == ("submitted", "42")
    assert result.transmitted.startswith(b"<?xml") and not result.resumable
    assert not any(c.startswith("POST") and c.endswith("/issued_documents") for c in wire.calls)
    assert wire.calls[-1] == "POST /c/7/issued_documents/42/e_invoice/send"


@pytest.mark.parametrize("source", ["model", "file"])
def test_a_second_try_does_not_send_again_what_has_left(source):
    result, wire = _resend([{"id": 42, "numeration": "/FPA", "ei_status": "sent"}], source=source)
    assert (result.status, result.provider_id) == ("submitted", "42") and result.transmitted
    assert not any(c.startswith("POST") for c in wire.calls)


@pytest.mark.parametrize("source", ["model", "file"])
def test_a_second_try_creates_the_document_when_there_is_none(source):
    result, wire = _resend([], source=source)
    assert result.status == "submitted" and "POST /c/7/issued_documents" in wire.calls


def test_a_second_try_compares_the_file_again():
    """Corretto a metà nel pannello, resta fermo; ``send_existing`` da solo lo manderebbe."""
    result, wire = _resend([{"id": 42, "numeration": "/FPA", "ei_status": "not_sent"}], written=_invoice())
    assert result.status == "error" and result.resumable and "totale" in result.message
    assert not any(c.startswith("POST") for c in wire.calls)


def test_a_second_try_does_not_choose_between_two_documents():
    twice = [{"id": n, "numeration": "/FPA", "ei_status": "not_sent"} for n in (42, 43)]
    with pytest.raises(ProviderError, match="2 documenti"):
        _resend(twice)


def test_recover_without_a_match_allows_a_second_try():
    assert _recover([{"id": 1, "numeration": "/A"}]).safe_to_resend is True
    twice = [{"id": 1, "numeration": "/FPA"}, {"id": 2, "numeration": "/FPA"}]
    assert _recover(twice).state == "unknown" and not _recover(twice).safe_to_resend


# ── la FatturaPA già scritta ────────────────────────────────────────────────


class _AlreadyWritten:
    """Ciò che un prodotto passa quando ha solo il file: la fattura è lì dentro."""

    def validate(self) -> None:
        return None


def _file_transport(wire: ScriptedWire):
    return get_transport("fattureincloud_xml", TransportConfig(
        name="fattureincloud_xml", api_key="segreto", company_id="7", sandbox=False, wire=wire))


def _send_file(rendered, wire: ScriptedWire):
    return asyncio.run(_file_transport(wire).transmit(rendered, _AlreadyWritten()))


@pytest.mark.parametrize("changes", [
    {}, {"document_type": DocumentType.CREDIT_NOTE,
         "references": [DocumentReference("invoice", "99/FPA", date(2026, 12, 1))]},
    {"causale": "Cena del 24 dicembre"},
])
def test_the_file_says_what_the_invoice_says(changes):
    """Fino alla 0.12.1 questo canale chiamava ``e_invoice/upload``, che l'API non ha: ogni
    invio finiva in un 404. Ora il documento si crea con i dati scritti nel file."""
    # Nel file il prezzo unitario ha sei decimali.
    invoice = _invoice(lines=[LineItem("Cena", Decimal("2"), Decimal("1234567.123456"), Decimal("22"),
                                       unit_of_measure="PZ")], **changes)
    from_the_model, from_the_file = _wire(invoice), _wire(invoice)
    _send(invoice, from_the_model)
    rendered = get_renderer("fatturapa").render(invoice)
    result = _send_file(rendered, from_the_file)

    assert from_the_file.calls == from_the_model.calls
    assert from_the_file.body(1) == from_the_model.body(1)
    assert (result.status, result.provider_id, result.filename) == ("submitted", "42", rendered.filename)
    assert result.raw["xml"].startswith("<?xml") and "da conservare è quello scritto da Fatture in Cloud" in (
        result.message)


def test_an_invoice_to_a_public_body_goes_through_from_its_file():
    """Riletta dal file perdeva il formato della pubblica amministrazione, e il codice di sei
    caratteri non passava più i controlli."""
    body = Party(name="Comune di Prova", tax_code="80000000000", sdi_code="UFABCD",
                 address=Address("Piazza Uno 1", "00100", "Roma", "RM"))
    invoice = _invoice(buyer=body, transmission_format=TransmissionFormat.PA)
    wire = _wire(invoice)
    assert _send_file(get_renderer("fatturapa").render(invoice), wire).status == "submitted"
    assert wire.body(1)["data"]["entity"]["ei_code"] == "UFABCD"


@pytest.mark.parametrize("send", [
    _send, lambda invoice, wire: _send_file(get_renderer("fatturapa").render(invoice), wire)], ids=["model", "file"])
def test_what_the_api_does_not_carry_is_refused_before_leaving(send):
    wire = _wire(_invoice())
    with pytest.raises(ValidationError, match="Valuta USD: "):
        send(_invoice(currency="USD"), wire)
    assert wire.seen == []


def test_a_file_that_is_not_an_invoice_is_refused_before_leaving():
    wire = _wire(_invoice())
    rendered = dataclasses.replace(get_renderer("fatturapa").render(_invoice()), content=b"<html/>")
    with pytest.raises(ValidationError):
        _send_file(rendered, wire)
    assert wire.seen == []


def test_a_sending_is_found_again_from_the_file():
    wire = ScriptedWire(routes={"GET /e_invoice/xml": _xml(_invoice()), "GET /issued_documents": ok(
        {"data": [{"id": 42, "numeration": "/FPA", "ei_status": "sent"}]})})
    found = asyncio.run(_file_transport(wire).recover(get_renderer("fatturapa").render(_invoice()), _AlreadyWritten()))
    assert (found.state, found.result.provider_id) == ("received", "42")
    assert wire.seen[0].url.params["q"] == "number = 107 and date = '2026-12-26'"
