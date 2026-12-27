"""Le risposte a una fattura francese, scritte come negli esempi ufficiali, e il giro intero col simulatore.

``message`` (in ``test_adapter_esker_after.py``) ha gli elementi degli esempi di
https://github.com/fnfempe/France_RFE, sotto ``FNFE_RFE_INVOICE/Z.example/TEST/CDAR``; i motivi ammessi e gli importi
sono quelli delle regole ``BR-FR-CDV-Schematron-CDAR.sch``. Letti il 2026-12-26. Come le chiede Esker:
https://doc.esker.com/eskerondemand/cv_ly/en/manager/Content/Common_EN/Processes/PDP/RefuseInvoice.html.
"""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from test_adapter_esker import FLOWS, LIVE, UBL, _esker, changed, flow, invoice, run, said, taken
from test_adapter_esker_after import BUYER, PORTAL, SELLER, _all, _arrived, file, message

from contract_tools import parts
from einvoice import Address, EInvoiceWarning, Party, get_renderer
from einvoice.errors import DocumentRejected, OutcomeUnknown, ProviderError, ProviderUnreachable, ValidationError
from einvoice.mock import MockClock
from einvoice.simulator import simulated_wire
from einvoice.transport import transport_for_provider
from wire_tools import ok, sale

#: L'istante delle prove, e quello in cui il flusso è arrivato, sull'orologio di Parigi.
AT, ARRIVED = "20250702110000", "20250701151000"
SELF_BILLED = changed(UBL, ("<cbc:InvoiceTypeCode>380<", "<cbc:InvoiceTypeCode>389<"))


def _elements(content: bytes) -> Iterator[tuple[str, dict[str, str], str]]:
    """Gli elementi di un messaggio con un testo. Il suo nome e il suo identificativo li sceglie chi lo scrive."""
    def walk(node: ET.Element, path: str) -> Iterator[tuple[str, dict[str, str], str]]:
        here = f"{path}/{node.tag.rpartition('}')[2]}"
        if not len(node):
            yield here, dict(node.attrib), (node.text or "").strip()
        for child in node:
            yield from walk(child, here)

    own = ("/ExchangedDocument/ID", "/ExchangedDocument/Name")
    return (one for one in walk(ET.fromstring(content), "") if not one[0].endswith(own))


def _detail(reason: str = "", label: str = "", note: str = "", kind: str = "", amount: str = "", day: str = "",
            rate: str = "") -> str:
    """Motivo, nota e importo, nell'ordine degli esempi 206, 207, 211 e 212."""
    told = f"<ram:ReasonCode>{reason}</ram:ReasonCode><ram:Reason>{label}</ram:Reason>" if reason else ""
    told += "<ram:SequenceNumeric>1</ram:SequenceNumeric>"
    told += f"<ram:IncludedNote><ram:Content>{note}</ram:Content></ram:IncludedNote>" if note else ""
    return f"<ram:SpecifiedDocumentStatus>{told}{_amount(kind, amount, day, rate) if kind else ''}</ram:SpecifiedDocumentStatus>"


def _amount(kind: str, amount: str, day: str = "", rate: str = "") -> str:
    when = (f'<ram:ValueDateTime><udt:DateTimeString format="102">{day}</udt:DateTimeString></ram:ValueDateTime>'
            if day else "")
    return (f"<ram:SpecifiedDocumentCharacteristic><ram:TypeCode>{kind}</ram:TypeCode><ram:ValueChangedIndicator>"
            "<udt:IndicatorString>false</udt:IndicatorString></ram:ValueChangedIndicator>"
            f'<ram:ValueAmount currencyID="EUR">{amount}</ram:ValueAmount>{when}'
            f"{f'<ram:ValuePercent>{rate}</ram:ValuePercent>' if rate else ''}</ram:SpecifiedDocumentCharacteristic>")


def _answered(word: str, *, about: dict[str, Any] | None = None, content: str | bytes = UBL, **given: Any) -> bytes:
    """Il messaggio partito per una risposta."""
    key = "in-1"
    transport, wire = _esker(ok(about or _arrived(key)), file(content), taken(flowSyntax="CDAR"))
    run(transport.send_response(key, word, **given))
    assert wire.calls[1:] == [f"GET {FLOWS}/{key}", f"GET {FLOWS}/{key}", f"POST {FLOWS}"]
    told = parts(wire.seen[-1])
    info = json.loads(told["flowInfo"].content)
    assert (info["flowSyntax"], info["name"], told["file"].filename) == ("CDAR",) + (info["name"],) * 2
    return told["file"].content


# ── ciò che parte ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(("word", "given", "code", "to", "detail"), [
    ("acknowledged", {}, "204", (SELLER,), ""), ("in_process", {}, "204", (SELLER,), ""),
    ("accepted", {}, "205", (SELLER,), ""),
    ("accepted", {"reason": "va bene", "note": "grazie"}, "205", (SELLER,), _detail(note="va bene. grazie")),
    ("partly_accepted", {"reason": "QTE_ERR", "amount": Decimal("8000.00")}, "206", (SELLER,),
     _detail("QTE_ERR", "Quantité facturée incorrecte", kind="MAPTTC", amount="8000.00")),
    ("disputed", {"reason": "CALCUL_ERR", "note": "La TVA"}, "207", (SELLER,),
     _detail("CALCUL_ERR", "Erreur de calcul de la facture", "La TVA")),
    ("disputed", {"reason": "la bolla non torna"}, "207", (SELLER,), _detail("AUTRE", "Autre", "la bolla non torna")),
    ("under_query", {"reason": "JUSTIF_ABS"}, "208", (SELLER,),
     _detail("JUSTIF_ABS", "Justificatif absent ou insuffisant", "Justificatif absent ou insuffisant")),
    ("refused", {"reason": "DEST_ERR"}, "210", (SELLER, PORTAL),
     _detail("DEST_ERR", "Erreur de destinataire", "Erreur de destinataire")),
    ("paid", {}, "211", (SELLER,), _detail(kind="MPA", amount="12000.00", day="20250702")),
    ("paid", {"amount": Decimal("500"), "on": date(2025, 6, 30)}, "211", (SELLER,),
     _detail(kind="MPA", amount="500", day="20250630"))])
def test_what_the_buyer_says(word, given, code, to, detail):
    """La tabella degli stati: 204–208 e 210 li scrive chi riceve, 211 chi compra; del 210 si dice anche al portale
    pubblico. Il motivo sta con quelli di BR-FR-CDV-15, e chi rifiuta o sospende lo commenta (G7.25)."""
    sent = _answered(word, **given)
    assert list(_elements(sent)) == list(_elements(
        message(code, *to, issuer=BUYER, at=AT, received=ARRIVED, detail=detail)))


def test_what_the_seller_says():
    """«212 … VENDEUR»: la fattura è quella mandata, e l'incasso si divide per aliquota (BR-FR-CDV-14)."""
    sent = _answered("collected", about=flow("in-1"), on=date(2025, 7, 1))
    assert list(_elements(sent)) == list(_elements(message(
        "212", BUYER, PORTAL, issuer=SELLER, at=AT, received=ARRIVED,
        detail=_detail(kind="MEN", amount="12000.00", day="20250701", rate="20.00"))))


_TWO_RATES = changed(UBL, ("</cac:TaxSubtotal></cac:TaxTotal>", (
    '</cac:TaxSubtotal><cac:TaxSubtotal><cbc:TaxableAmount currencyID="EUR">100.00</cbc:TaxableAmount>'
    '<cbc:TaxAmount currencyID="EUR">5.50</cbc:TaxAmount><cac:TaxCategory><cbc:ID>S</cbc:ID><cbc:Percent>5.5</cbc:Percent>'
    "</cac:TaxCategory></cac:TaxSubtotal></cac:TaxTotal>")), (">12000.00</cbc:PayableAmount>", ">12105.50</cbc:PayableAmount>"))


def test_what_was_collected_at_each_rate():
    sent = _answered("collected", about=flow("in-1"), content=_TWO_RATES)
    told = [(path.rpartition("/")[2], text) for path, _attributes, text in _elements(sent)
            if "SpecifiedDocumentCharacteristic" in path]
    assert [text for name, text in told if name in ("ValueAmount", "ValuePercent")] == [
        "105.50", "5.50", "12000.00", "20.00"]


def test_an_invoice_already_paid_was_collected_in_full():
    """Il resto da pagare è zero: si dichiara il totale."""
    paid = changed(UBL, (">12000.00</cbc:PayableAmount>", ">0.00</cbc:PayableAmount>"))
    assert b">12000.00</ram:ValueAmount>" in _answered("collected", about=flow("in-1"), content=paid)


@pytest.mark.parametrize(("word", "about", "code", "issuer", "other"), [
    ("accepted", _arrived("in-1", flowType="CustomerInvoice"), "205", SELLER, BUYER),
    ("collected", _arrived("in-1", flowType="CustomerInvoice"), "212", SELLER, BUYER),
    ("paid", flow("in-1", flowType="SupplierInvoice"), "211", BUYER, SELLER)])
def test_a_self_billed_invoice_turns_the_sides(word, about, code, issuer, other):
    """In un'autofattura chi riceve è chi vende: approva lui, e incassa. Chi compra l'ha mandata, e paga."""
    elements = {path: text for path, _attributes, text in _elements(_answered(word, about=about, content=SELF_BILLED))}
    header = "/CrossDomainAcknowledgementAndResponse/ExchangedDocument"
    assert (elements[f"{header}/IssuerTradeParty/GlobalID"], elements[f"{header}/IssuerTradeParty/RoleCode"]) == (
        issuer[1], issuer[3])
    assert elements[f"{header}/RecipientTradeParty/URIUniversalCommunication/URIID"] == other[4]
    assert next(text for path, text in elements.items() if path.endswith("ProcessConditionCode")) == code


# ── ciò che non parte ──────────────────────────────────────────────────────


@pytest.mark.parametrize(("word", "given", "said_"), [
    ("refused", {}, "DOUBLON"), ("refused", {"reason": "QTE_ERR"}, "vuole un motivo"),
    ("refused", {"reason": "non è nostra"}, "vuole un motivo"), ("under_query", {"reason": "AUTRE"}, "JUSTIF_ABS"),
    ("partly_accepted", {}, "QTE_ERR"), ("disputed", {"reason": "AUTRE"}, "spiegazione"),
    ("approvata", {}, "sconosciuta")])
def test_a_reason_that_does_not_go_with_the_answer(word, given, said_):
    """Ogni stato ha la sua lista chiusa (BR-FR-CDV-CL-09), e AUTRE c'è solo in due: non si sceglie per chi chiama."""
    transport, wire = _esker()
    with pytest.raises(ValueError, match=said_):
        run(transport.send_response("in-1", word, **given))
    assert wire.seen == []


@pytest.mark.parametrize(("word", "about"), [
    ("collected", _arrived()), ("paid", flow()), ("accepted", flow()), ("paid", _arrived(flowType="CustomerInvoice")),
    ("accepted", flow(flowType="SupplierInvoice")), ("accepted", _arrived(flowType="Undefined")),
    ("accepted", _arrived(flowType="SupplierInvoiceLC"))])
def test_an_answer_that_belongs_to_the_other_side(word, about):
    transport, wire = _esker(ok(about))
    with pytest.raises(ValidationError):
        run(transport.send_response("in-1", word))
    assert len(wire.seen) == 2


@pytest.mark.parametrize(("word", "pair", "said_"), [
    ("accepted", ('schemeID="0225">100000009_STATUTS<', 'schemeID="0225"><'), "l'indirizzo elettronico di chi vende"),
    ("accepted", ('schemeID="0002">200000008<', 'schemeID="0009">1<'), None),
    ("paid", ("<cbc:InvoiceTypeCode>380<", "<cbc:InvoiceTypeCode>381<"), "nota di credito")])
def test_what_the_invoice_does_not_say(word, pair, said_):
    """Il SIREN che manca si legge dall'indirizzo, che comincia con lui. Il resto non si inventa."""
    replies = [ok(_arrived()), file(changed(UBL, pair)), taken()]
    transport, wire = _esker(*replies)
    if said_ is None:
        run(transport.send_response("in-1", word))
        return
    with pytest.raises(ValidationError, match=said_):
        run(transport.send_response("in-1", word))
    assert len(wire.seen) == 3


@pytest.mark.parametrize(("content", "given", "said_"), [
    (changed(UBL, ("<cbc:Percent>20.00<", "<cbc:Percent>22.00<")), {}, "aliquota"),
    (changed(UBL, ("cac:TaxSubtotal>", "cac:Altro>")), {}, "nessuna aliquota"),
    (_TWO_RATES, {"amount": Decimal("50")}, "più aliquote")])
def test_money_that_cannot_be_told_rate_by_rate(content, given, said_):
    transport, wire = _esker(ok(flow("in-1")), file(content))
    with pytest.raises(ValidationError, match=said_):
        run(transport.send_response("in-1", "collected", **given))
    assert len(wire.seen) == 3


def test_a_payment_of_nothing():
    """Una fattura senza riepilogo e senza un resto da pagare: l'importo lo sa chi paga."""
    content = changed(UBL, ("cac:TaxSubtotal>", "cac:Altro>"), (">12000.00</cbc:PayableAmount>", ">0.00</cbc:PayableAmount>"))
    transport, wire = _esker(ok(_arrived()), file(content))
    with pytest.raises(ValidationError, match="amount"):
        run(transport.send_response("in-1", "paid"))
    assert len(wire.seen) == 3
    assert b">70.00</ram:ValueAmount>" in _answered("paid", content=content, amount=Decimal("70.00"))


def test_an_answer_that_was_not_taken():
    """Una risposta persa non è una fattura persa: si può ridire."""
    before = (ok(_arrived()), file(UBL))
    transport, wire = _esker(*before, said(400, "BAD_REQUEST", "The flow is invalid."))
    with pytest.raises(ProviderError, match="BAD_REQUEST: The flow is invalid") as told:
        run(transport.send_response("in-1", "accepted"))
    assert not isinstance(told.value, DocumentRejected) and len(wire.seen) == 4
    transport, wire = _esker(*before, lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("persa")))
    with pytest.raises(ProviderUnreachable):
        run(transport.send_response("in-1", "accepted"))
    assert wire.calls.count(f"POST {FLOWS}") == 1


# ── col simulatore ─────────────────────────────────────────────────────────

MONDAY = datetime(2025, 7, 7, 9, 0, tzinfo=UTC)


def _simulated(scenario: str = "auto") -> tuple[Any, Any]:
    """Ogni passo accade quando accadrebbe davvero."""
    wire = simulated_wire("esker", scenario=scenario, clock=MockClock(MONDAY), step="nominal")
    return transport_for_provider("esker", environment="simulator", wire=wire), wire


def test_the_whole_life_of_an_invoice():
    """Ogni passo si vede quando accade, e resta fra gli esiti e le prove. L'incasso (212) l'ha detto chi vende:
    non è fra i messaggi che gli arrivano."""
    transport, wire = _simulated("paid")
    sent = run(transport.transmit(*invoice()))
    seen = [run(transport.fetch_status(sent.provider_id)).sdi_status]
    for later in (timedelta(minutes=11), timedelta(minutes=11), timedelta(days=1), timedelta(days=3), timedelta(days=20),
                  timedelta(days=2)):
        wire.advance(later)
        seen.append(run(transport.fetch_status(sent.provider_id)).sdi_status)
    assert seen == ["200", "202", "203", "204", "205", "211", "211"]
    told = _all(transport.outcomes(since=MONDAY.date()))
    assert {(one.number, one.seller) for one in told} == {("F202500003", "100000009")}
    assert [one.code for one in told] == ["200", "201", "202", "203", "204", "205", "211"]
    assert [proof.at for proof in run(transport.fetch_evidence(sent.provider_id))] == [one.at for one in told]


@pytest.mark.parametrize(("scenario", "status"), [
    ("delivered", "delivered"), ("accepted", "accepted"), ("refused", "rejected"), ("rejected", "rejected"),
    ("stuck", "pending"), ("late_acceptance", "pending")])
def test_every_outcome_in_the_simulator(scenario, status):
    transport, wire = _simulated(scenario)
    sent = run(transport.transmit(*invoice()))
    wire.advance(timedelta(days=40))
    assert run(transport.fetch_status(sent.provider_id)).status == status


def test_a_second_copy_does_not_touch_the_first():
    """Lo stesso numero, venditore e anno: la seconda è respinta, la prima va avanti."""
    transport, wire = _simulated("accepted")
    first = run(transport.transmit(*invoice()))
    wire.advance(timedelta(hours=1))
    second = run(transport.transmit(*invoice(changed(UBL, ("2025-07-31", "2025-08-31")), "altra.xml")))
    copy = run(transport.fetch_status(second.provider_id))
    assert copy.status == "rejected" and "AlreadyExistingFlow" in copy.message
    wire.advance(timedelta(days=5))
    assert run(transport.fetch_status(first.provider_id)).status == "accepted"
    assert [one.duplicate for one in _all(transport.outcomes(since=MONDAY)) if one.code == "213"] == [True]


def test_a_lost_answer_is_found_again():
    transport, wire = _simulated("timeout_after")
    with pytest.raises(OutcomeUnknown) as told:
        run(transport.transmit(*invoice()))
    recovery = run(transport.recover(*invoice(), raw=told.value.raw))
    assert recovery.result.provider_id == wire.documents[0].key and len(wire.documents) == 1


def test_an_identifier_of_another_process():
    """Il file è rimasto là: qui ce n'è uno d'esempio, e lo stato si legge lo stesso."""
    transport, wire = _simulated("accepted")
    key = run(transport.transmit(*invoice())).provider_id
    other, later = _simulated("accepted")
    later.advance(timedelta(days=5))
    assert run(other.fetch_status(key)).status == run(other.fetch_status(key)).status != "unknown"
    assert wire.documents and not later.documents


def test_what_the_package_writes_today_is_told():
    """Il renderer UBL non scrive ciò che la Francia vuole: in produzione non parte, qui lo si dice."""
    transport, wire = _simulated()
    seller = Party(name="Atelier", vat_number="FR88100000009", country_code="FR",
                   address=Address("1 rue d'ici", "75018", "Paris", country="FR"))
    ours = replace(sale(renderer="ubl")[1], seller=seller)
    with pytest.warns(EInvoiceWarning, match="BR-FR-08"):
        run(transport.transmit(get_renderer("ubl").render(ours), ours))
    assert len(wire.documents) == 1


def test_what_arrives_is_read_and_answered():
    transport, wire = _simulated()
    (first, *_others) = _all(transport.received(since=date(2025, 7, 1)))
    run(transport.send_response(first.provider_id, "accepted"))
    run(transport.send_response(first.provider_id, "paid", amount=Decimal("10.00")))
    run(transport.send_response(first.provider_id, "refused", reason="CMD_ERR", note="PO 7"))
    (arrival,) = [one for one in wire.arrivals if one.key == first.provider_id]
    assert arrival.responses == [{"word": "205"}, {"word": "211", "amount": "10.00"},
                                 {"word": "210", "reason": "CMD_ERR", "note": "PO 7"}]
    with pytest.raises(ValidationError, match="chi vende"):
        run(transport.send_response(first.provider_id, "collected"))


def test_the_money_that_came_in():
    transport, wire = _simulated("accepted")
    sent = run(transport.transmit(*invoice()))
    run(transport.send_response(sent.provider_id, "collected"))
    assert wire.documents[0].notes["responses"] == [{"word": "212", "amount": "12000.00"}]


def _by_hand(wire: Any, method: str, path: str, **sent: Any) -> httpx.Response:
    """Una richiesta scritta senza il trasporto."""
    async def ask() -> httpx.Response:
        async with wire.http() as client:
            token = await client.post(f"{LIVE}/api/v1/token", data={
                "grant_type": "client_credentials", "client_id": "simulatore", "client_secret": "simulatore"})
            headers = {"Authorization": f"Bearer {token.json()['access_token']}"}
            return await client.request(method, f"{LIVE}{path}", headers=headers, **sent)

    return run(ask())


def _files(content: bytes, **info: Any) -> dict[str, Any]:
    about = {"name": "f.xml", "flowSyntax": "UBL", **info}
    return {"flowInfo": (None, json.dumps(about), "application/json"), "file": ("f.xml", content, "application/xml")}


@pytest.mark.parametrize(("content", "info", "word"), [
    (UBL.encode(), {"flowSyntax": "CII"}, "FlowTypeError"), (UBL.encode(), {"sha256": "0" * 64}, "ChecksumMismatch"),
    (UBL.encode(), {"trackingId": "x" * 65}, "trackingId"), (UBL.encode(), {"flowProfile": "Altro"}, "flowProfile"),
    (UBL.encode(), {"name": ""}, "flowInfo"), (b"<altro/>", {}, "FlowTypeError"),
    (message("205", SELLER, issuer=BUYER), {"flowSyntax": "CDAR"}, "InvoiceLCRuleError"),
    (message("203"), {"flowSyntax": "CDAR"}, "BR-FR-CDV"), (b"<altro/>", {"flowSyntax": "CDAR"}, "CDAR")])
def test_the_simulator_refuses_what_is_wrong(content, info, word):
    _transport, wire = _simulated()
    answer = _by_hand(wire, "POST", FLOWS, files=_files(content, **info))
    assert (answer.status_code, answer.json()["errorCode"]) == (400, "BAD_REQUEST")
    assert word in answer.json()["errorMessage"] and wire.documents == []


@pytest.mark.parametrize("body", [
    {"where": {}}, {}, {"where": {"altro": 1}}, {"limit": 101, "where": {"trackingId": "x"}},
    {"where": {"updatedAfter": "2025-07-01"}}])
def test_a_search_that_the_page_does_not_admit(body):
    """«At least one of the following properties is required», «The maximum allowed number is 100»."""
    _transport, wire = _simulated()
    answer = _by_hand(wire, "POST", f"{FLOWS}/search", json=body)
    assert (answer.status_code, answer.json()["errorCode"]) == (400, "BAD_REQUEST")
