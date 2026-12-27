"""La Invoice Response di Peppol, contro https://docs.peppol.eu/poacc/upgrade-3/profiles/63-invoiceresponse
(§6) e le regole di …/rules/T111/, lette il 2026-12-26: come si scrive e come la rilegge il simulatore.
"""
from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from einvoice import DocumentType
from einvoice.errors import NotSupported, ValidationError
from einvoice.simulator.arrivals import SimulatedArrival
from einvoice.simulator.services._invoice_response import read_response
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters._answers import BUYER_WORDS, NetworkAnswer, answer_read
from einvoice.transport.adapters._invoice_response import check_answer, written_answer
from wire_tools import sale

UBL = "urn:oasis:names:specification:ubl:schema:xsd:"
NOW = datetime(2016, 10, 26, 12, 0, tzinfo=UTC)

#: La fattura a cui risponde l'esempio della guida, coi soli elementi che servono.
INVOICE = f"""<Invoice xmlns="{UBL}Invoice-2" xmlns:cac="{UBL}CommonAggregateComponents-2"
    xmlns:cbc="{UBL}CommonBasicComponents-2">
  <cbc:ID>inv021</cbc:ID>
  <cbc:IssueDate>2017-11-30</cbc:IssueDate>
  <cbc:InvoiceTypeCode>380</cbc:InvoiceTypeCode>
  <cac:AccountingSupplierParty><cac:Party>
    <cbc:EndpointID schemeID="0196">6841569459</cbc:EndpointID>
    <cac:PartyName><cbc:Name>Insegna di chi vende</cbc:Name></cac:PartyName>
    <cac:PartyLegalEntity><cbc:RegistrationName>Seller company</cbc:RegistrationName></cac:PartyLegalEntity>
  </cac:Party></cac:AccountingSupplierParty>
  <cac:AccountingCustomerParty><cac:Party>
    <cbc:EndpointID schemeID="0196">6963495890</cbc:EndpointID>
    <cac:PartyLegalEntity><cbc:RegistrationName>Buyer organization</cbc:RegistrationName></cac:PartyLegalEntity>
  </cac:Party></cac:AccountingCustomerParty>
</Invoice>"""

#: I pezzi del §6 della guida, messi insieme: restano fuori quelli facoltativi.
PUBLISHED = """<?xml version='1.0' encoding='UTF-8'?>
<ApplicationResponse xmlns="{ubl}ApplicationResponse-2" xmlns:cac="{ubl}CommonAggregateComponents-2" xmlns:cbc="{ubl}CommonBasicComponents-2">
  <cbc:CustomizationID>urn:fdc:peppol.eu:poacc:trns:invoice_response:3</cbc:CustomizationID>
  <cbc:ProfileID>urn:fdc:peppol.eu:poacc:bis:invoice_response:3</cbc:ProfileID>
  <cbc:ID>{key}</cbc:ID>
  <cbc:IssueDate>2016-10-26</cbc:IssueDate>
  <cac:SenderParty>
    <cbc:EndpointID schemeID="0196">6963495890</cbc:EndpointID>
    <cac:PartyLegalEntity>
      <cbc:RegistrationName>Buyer organization</cbc:RegistrationName>
    </cac:PartyLegalEntity>
  </cac:SenderParty>
  <cac:ReceiverParty>
    <cbc:EndpointID schemeID="0196">6841569459</cbc:EndpointID>
    <cac:PartyLegalEntity>
      <cbc:RegistrationName>Seller company</cbc:RegistrationName>
    </cac:PartyLegalEntity>
  </cac:ReceiverParty>
  <cac:DocumentResponse>
    <cac:Response>
      <cbc:ResponseCode>RE</cbc:ResponseCode>
      <cbc:EffectiveDate>2016-10-25</cbc:EffectiveDate>
      <cac:Status>
        <cbc:StatusReasonCode listID="OPStatusReason">LEG</cbc:StatusReasonCode>
        <cbc:StatusReason>VAT Reference not found</cbc:StatusReason>
      </cac:Status>
    </cac:Response>
    <cac:DocumentReference>
      <cbc:ID>inv021</cbc:ID>
      <cbc:IssueDate>2017-11-30</cbc:IssueDate>
      <cbc:DocumentTypeCode>380</cbc:DocumentTypeCode>
    </cac:DocumentReference>
  </cac:DocumentResponse>
</ApplicationResponse>
"""


@pytest.fixture(name="hub")
def _hub() -> Any:
    return transport_for_provider("qvalia", environment="simulator")


def _written(response: str = "refused", invoice: str | bytes = INVOICE, **said: Any) -> Any:
    content = invoice.encode() if isinstance(invoice, str) else invoice
    return written_answer(content, response, **{"at": NOW, **said})


def _refusal(**said: Any) -> Any:
    return _written(**{"reason": "LEG", "note": "VAT Reference not found", "on": date(2016, 10, 25), **said})


# ── il messaggio ───────────────────────────────────────────────────────────


def test_the_message_is_the_one_of_the_guide():
    answer = _refusal()
    assert answer.content.decode().strip() == PUBLISHED.format(ubl=UBL, key=answer.key).strip()
    assert answer.to == "0196:6841569459"
    assert uuid.UUID(answer.key).version == 4


@pytest.mark.parametrize(("ours", "theirs"), [(ours, theirs) for theirs, ours in BUYER_WORDS.items()])
def test_every_answer_has_its_code_and_comes_back_the_same(ours, theirs):
    answer = _written(ours, reason="OTH" if ours in ("under_query", "partly_accepted", "refused") else "")
    read = answer_read(NetworkAnswer("una"), answer.content)
    assert (read.code, read.response, read.number, read.problem) == (theirs, ours, "inv021", "")


def test_without_a_reason_the_note_is_about_the_whole_answer():
    """§6.2: la nota sta nella radice, prima di chi risponde. Uno stato senza un codice non si può scrivere."""
    text = _written("accepted", note="Please refer to previous email exchange regarding this invoice.").content.decode()
    assert re.search(r"</cbc:IssueDate>\s*<cbc:Note>Please refer to previous email exchange regarding this invoice\."
                     r"</cbc:Note>\s*<cac:SenderParty>", text)
    assert "StatusReason" not in text and "cac:Status" not in text and "EffectiveDate" not in text


def test_what_the_seller_should_do_has_its_own_list():
    """§6.4: ``OPStatusReason`` dice perché, ``OPStatusAction`` che cosa ci si aspetta."""
    text = _written(reason="NIN", note="Issue new invoice").content.decode()
    assert '<cbc:StatusReasonCode listID="OPStatusAction">NIN</cbc:StatusReasonCode>' in text
    assert "<cbc:StatusReason>Issue new invoice</cbc:StatusReason>" in text


def test_a_note_stays_a_text():
    text = _written("accepted", note="Prezzo < 10 & sconto\x0b").content.decode()
    assert "Prezzo &lt; 10 &amp; sconto" in text and "\x0b" not in text


def test_the_day_is_the_one_of_greenwich():
    late = datetime(2026, 12, 27, 0, 30, tzinfo=timezone(timedelta(hours=1)))
    assert b"<cbc:IssueDate>2026-12-26</cbc:IssueDate>" in _refusal(at=late).content


# ── a che cosa si risponde ─────────────────────────────────────────────────


@pytest.mark.parametrize(("renderer", "kind", "code"), [
    ("peppol", DocumentType.INVOICE, "380"), ("peppol", DocumentType.CREDIT_NOTE, "381"),
    ("cii", DocumentType.INVOICE, "380"), ("cii", DocumentType.CREDIT_NOTE, "381")])
def test_an_invoice_in_either_syntax_gets_the_same_answer(renderer, kind, code):
    rendered, invoice = sale(renderer=renderer, kind=kind)
    answer = _refusal(invoice=rendered.content)
    text = answer.content.decode()
    assert re.search(rf"<cbc:ID>{invoice.number}</cbc:ID>\s*<cbc:IssueDate>2026-12-26</cbc:IssueDate>\s*"
                     rf"<cbc:DocumentTypeCode>{code}</cbc:DocumentTypeCode>", text)
    sender, receiver = text.split("<cac:ReceiverParty>")
    assert 'schemeID="0211">IT09876543217<' in sender and "ACME Srl" in sender
    assert 'schemeID="0211">IT01234567897<' in receiver and "Trattoria da Mario" in receiver
    assert answer.to == "0211:IT01234567897"
    other = "cii" if renderer == "peppol" else "peppol"
    assert _refusal(invoice=sale(renderer=other, kind=kind)[0].content).key == answer.key


def test_a_party_without_a_registered_name_has_its_trade_name():
    invoice = INVOICE.replace("<cac:PartyLegalEntity><cbc:RegistrationName>Seller company</cbc:RegistrationName>"
                              "</cac:PartyLegalEntity>", "")
    assert "<cbc:RegistrationName>Insegna di chi vende</cbc:RegistrationName>" in _refusal(
        invoice=invoice).content.decode()


def test_an_invoice_without_a_date_is_still_answered():
    text = _refusal(invoice=INVOICE.replace("<cbc:IssueDate>2017-11-30</cbc:IssueDate>", "")).content.decode()
    assert text.count("<cbc:IssueDate>") == 1


@pytest.mark.parametrize(("gone", "missing"), [
    ("<cbc:ID>inv021</cbc:ID>", "il numero"),
    ("<cbc:InvoiceTypeCode>380</cbc:InvoiceTypeCode>", "il tipo di documento"),
    ('<cbc:EndpointID schemeID="0196">6841569459</cbc:EndpointID>', "l'indirizzo elettronico di chi vende"),
    ('<cbc:EndpointID schemeID="0196">6963495890</cbc:EndpointID>', "l'indirizzo elettronico di chi compra"),
    ("<cac:PartyLegalEntity><cbc:RegistrationName>Buyer organization</cbc:RegistrationName></cac:PartyLegalEntity>",
     "il nome di chi compra")])
def test_what_is_missing_is_said_without_the_data_of_the_invoice(gone, missing):
    assert INVOICE.count(gone) == 1
    with pytest.raises(ValidationError) as failed:
        _refusal(invoice=INVOICE.replace(gone, ""))
    assert str(failed.value) == f"Per rispondere con Peppol alla fattura ricevuta manca {missing}."


def test_an_address_without_its_scheme_is_not_an_address():
    with pytest.raises(ValidationError, match="l'indirizzo elettronico di chi vende"):
        _refusal(invoice=INVOICE.replace(' schemeID="0196">6841569459', ">6841569459"))


@pytest.mark.parametrize(("content", "said"), [
    (b"%PDF-1.7", "non.*un XML leggibile"), (b"", "non.*un XML leggibile"),
    (sale()[0].content, "in un altro formato"),
    (f'<Order xmlns="{UBL}Order-2"/>'.encode(), "in un altro formato")])
def test_only_an_invoice_in_ubl_or_cii_gets_an_answer(content, said):
    with pytest.raises(ValidationError, match=said):
        _refusal(invoice=content)


# ── la stessa risposta, un'altra risposta ──────────────────────────────────


def test_the_same_answer_on_the_same_day_is_the_same_file():
    assert _refusal() == _refusal(at=NOW + timedelta(hours=11, minutes=59))


@pytest.mark.parametrize("changed", [
    {"at": NOW + timedelta(hours=12)}, {"reason": "REF"}, {"note": "Altro"}, {"on": None}, {"response": "under_query"},
    {"invoice": INVOICE.replace("inv021", "inv022")}, {"invoice": INVOICE.replace("6841569459", "6841569460")},
    {"invoice": INVOICE.replace("6963495890", "6963495891")}, {"invoice": INVOICE.replace("2017-11-30", "2017-12-01")},
], ids=["another-day", "reason", "note", "since", "word", "number", "seller", "buyer", "date"])
def test_another_answer_has_another_number(changed):
    assert _refusal(**changed).key != _refusal().key


# ── ciò che si sa prima di scaricare la fattura ────────────────────────────


@pytest.mark.parametrize("response", ["disputed", "collected"])
def test_two_answers_are_not_in_the_list_of_peppol(hub, response):
    with pytest.raises(NotSupported, match="non c'è fra le risposte che manda"):
        check_answer(hub, response, "REF", "")


@pytest.mark.parametrize(("response", "reason", "note", "said"), [
    ("boh", "", "", "sconosciuta"),
    ("under_query", "", "", "vuole un motivo"), ("partly_accepted", "", "", "vuole un motivo"),
    ("refused", "", "Non va", "vuole un motivo"),
    ("refused", "Manca l'ordine", "", "codice di Peppol"),
    ("refused", "PPD", "Metà", "PPD va con"), ("paid", "PPD", "", "PPD va con")])
def test_a_rule_of_peppol_is_said_before_any_call(hub, response, reason, note, said):
    """PEPPOL-T111-R001, R004 e R005."""
    with pytest.raises(ValueError, match=said):
        check_answer(hub, response, reason, note)


@pytest.mark.parametrize(("response", "reason", "note"), [
    ("acknowledged", "", ""), ("in_process", "", "Domani"), ("accepted", "", ""), ("paid", "", ""),
    ("paid", "PPD", "Metà"), ("refused", "REF", ""), ("partly_accepted", "NOA", ""), ("under_query", "QTY", "Quanti?")])
def test_what_the_rules_allow_goes(hub, response, reason, note):
    check_answer(hub, response, reason, note)


# ── chi la riceve, nel simulatore ──────────────────────────────────────────


def _arrived(number: str = "inv021", seller: str = "Seller company") -> Any:
    return SimpleNamespace(invoice=SimpleNamespace(number=number, seller=SimpleNamespace(name=seller)))


@pytest.mark.parametrize(("response", "said", "told"), [
    ("accepted", {}, {"word": "AP"}),
    ("accepted", {"note": "Bene"}, {"word": "AP", "note": "Bene"}),
    ("refused", {"reason": "LEG", "note": "No", "on": date(2016, 10, 25)},
     {"word": "RE", "reason": "LEG", "note": "No", "date": "2016-10-25"}),
    ("paid", {"reason": "PPD", "note": "Metà"}, {"word": "PD", "reason": "PPD", "note": "Metà"})])
def test_the_simulator_reads_what_we_write(response, said, told):
    ours = _arrived()
    assert read_response(_written(response, **said).content, [_arrived("altra"), ours]) == (ours, told)


def test_a_real_arrival_is_found_by_its_number_and_its_seller():
    rendered, _invoice = sale(renderer="peppol")
    arrival = SimulatedArrival("una", rendered.content, "una.xml", NOW)
    assert read_response(_refusal(invoice=rendered.content).content, [arrival])[0] is arrival


def _changed(before: str, after: str, **said: Any) -> bytes:
    text = _refusal(**said).content.decode()
    assert text.count(before) == 1, before
    return text.replace(before, after).encode()


@pytest.mark.parametrize(("content", "said"), [
    (b"{}", "non è un XML"),
    (_changed(f'xmlns="{UBL}ApplicationResponse-2"', f'xmlns="{UBL}Invoice-2"'), "non è una ApplicationResponse"),
    (_changed("<cbc:IssueDate>2016-10-26</cbc:IssueDate>", ""), "IssueDate: manca"),
    (_changed("trns:invoice_response:3", "trns:mlr:3"), "CustomizationID: manca, o non è"),
    (_changed("</cac:DocumentResponse>", "</cac:DocumentResponse><cbc:Note>Tardi</cbc:Note>"), "nel loro ordine"),
    (_changed(' schemeID="0196">6963495890', ">6963495890"), "SenderParty: serve"),
    (_changed("<cbc:ResponseCode>RE<", "<cbc:ResponseCode>NO<"), "T111-B03001"),
    (_changed(">LEG<", ">XYZ<"), "T111-B03301"),
    (_changed('listID="OPStatusReason"', 'listID="OPStatusAction"'), "T111-B03301"),
    (_changed(">LEG<", "><"), "T111-R001"),
    (_changed(">LEG<", ">PPD<"), "R004 e R005"),
    (_changed("<cbc:DocumentTypeCode>380</cbc:DocumentTypeCode>", ""), "servono il numero e il tipo"),
    (_changed("<cbc:ID>inv021</cbc:ID>", "<cbc:ID>inv999</cbc:ID>"), "nessuna fattura arrivata"),
])
def test_the_simulator_refuses_what_breaks_a_rule(content, said):
    with pytest.raises(ValueError, match=said):
        read_response(content, [_arrived()])
