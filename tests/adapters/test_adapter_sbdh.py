"""La busta di Peppol, contro la specifica pubblica.

* «Peppol Business Message Envelope (SBDH)» 2.0.2, https://docs.peppol.eu/edelivery/
* «Policy for use of Identifiers» 4.4.0, stessa pagina
* BR-SBDH-1…4, https://docs.peppol.eu/poacc/billing/3.0/rules/sbdh-peppol/
* «Document types» 9.8, https://docs.peppol.eu/edelivery/codelists/

Lette il 2026-12-26.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from einvoice import DocumentType, get_renderer
from einvoice.countries import NLCIUS_CUSTOMIZATION, XRECHNUNG_CUSTOMIZATION
from einvoice.errors import ValidationError
from einvoice.parsing import parse_invoice
from einvoice.transport.adapters._sbdh import envelope_of, enveloped, is_invoice_type
from einvoice.transport.inbound import invoices_in
from wire_tools import sale

SBDH = "{http://www.unece.org/cefact/namespaces/StandardBusinessDocumentHeader}"
CBC = "{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}"
CAC = "{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}"
UUID = "118e3040-51d2-11e3-8f96-0800200c9a66"
AT = datetime(2026, 12, 26, 9, 30, tzinfo=UTC)
BILLING = "urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0"
SELF_BILLING = "urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:selfbilling:3.0"

#: L'esempio dell'appendice 3.2, senza il documento.
EXAMPLE = """<StandardBusinessDocument xmlns="http://www.unece.org/cefact/namespaces/StandardBusinessDocumentHeader">
  <StandardBusinessDocumentHeader>
    <HeaderVersion>1.0</HeaderVersion>
    <Sender><Identifier Authority="iso6523-actorid-upis">0088:7315458756324</Identifier></Sender>
    <Receiver><Identifier Authority="iso6523-actorid-upis">0088:4562458856624</Identifier></Receiver>
    <DocumentIdentification>
      <Standard>urn:oasis:names:specification:ubl:schema:xsd:Invoice-2</Standard>
      <TypeVersion>2.1</TypeVersion>
      <InstanceIdentifier>123123</InstanceIdentifier>
      <Type>Invoice</Type>
      <CreationDateAndTime>2019-02-01T15:42:10Z</CreationDateAndTime>
    </DocumentIdentification>
    <BusinessScope>
      <Scope>
        <Type>DOCUMENTID</Type>
        <InstanceIdentifier>urn:oasis:names:specification:ubl:schema:xsd:Invoice-2::Invoice##urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0::2.1</InstanceIdentifier>
        <Identifier>busdox-docid-qns</Identifier>
      </Scope>
      <Scope>
        <Type>PROCESSID</Type>
        <InstanceIdentifier>urn:fdc:peppol.eu:2017:poacc:billing:01:1.0</InstanceIdentifier>
        <Identifier>cenbii-procid-ubl</Identifier>
      </Scope>
      <Scope><Type>COUNTRY_C1</Type><InstanceIdentifier>BE</InstanceIdentifier></Scope>
      <Scope><Type>MLS_TYPE</Type><InstanceIdentifier>ALWAYS_SEND</InstanceIdentifier></Scope>
    </BusinessScope>
  </StandardBusinessDocumentHeader>
</StandardBusinessDocument>"""


def _invoice(**changes):
    """La fattura dell'esempio: gli stessi partecipanti e lo stesso paese."""
    _, invoice = sale(renderer="ubl")
    seller = replace(invoice.seller, country_code="BE", vat_number="BE0403170701",
                     address=replace(invoice.seller.postal_address, country="BE", province=None, postcode="1040"),
                     endpoint_scheme="0088", endpoint_id="7315458756324")
    buyer = replace(invoice.buyer, endpoint_scheme="0088", endpoint_id="4562458856624")
    return replace(invoice, seller=seller, buyer=buyer, **changes)


def _ubl(customization: str = BILLING, **changes) -> bytes:
    return get_renderer("ubl", customization=customization).render(_invoice(**changes)).content


def _lines(element: ET.Element, depth: int = 0) -> list[tuple[int, str, str, dict[str, str]]]:
    """Ogni elemento, nell'ordine in cui è scritto."""
    found = [(depth, element.tag, (element.text or "").strip(), dict(element.attrib))]
    for child in element:
        found += _lines(child, depth + 1)
    return found


def _header(content: bytes) -> ET.Element:
    header = ET.fromstring(content).find(f"{SBDH}StandardBusinessDocumentHeader")
    assert header is not None
    return header


def _told(content: bytes, path: str) -> str | None:
    return _header(content).findtext("/".join(f"{SBDH}{part}" for part in path.split("/")))


def _scope(content: bytes, kind: str) -> tuple[str | None, str | None]:
    scope, = [s for s in _header(content).iter(f"{SBDH}Scope") if s.findtext(f"{SBDH}Type") == kind]
    return scope.findtext(f"{SBDH}InstanceIdentifier"), scope.findtext(f"{SBDH}Identifier")


# ── come nella specifica ───────────────────────────────────────────────────


def test_the_envelope_is_the_one_of_the_example():
    at = datetime(2019, 2, 1, 15, 42, 10, tzinfo=UTC)
    written = enveloped(_ubl(), instance_id="123123", at=at, mls_type="ALWAYS_SEND")
    root = ET.fromstring(written)
    assert [child.tag for child in root] == [
        f"{SBDH}StandardBusinessDocumentHeader", "{urn:oasis:names:specification:ubl:schema:xsd:Invoice-2}Invoice"]
    root.remove(root[1])
    assert _lines(root) == _lines(ET.fromstring(EXAMPLE))


def test_no_confirmation_is_asked_unless_the_caller_wants_it():
    written = enveloped(_ubl(), instance_id=UUID, at=AT)
    assert [s.findtext(f"{SBDH}Type") for s in _header(written).iter(f"{SBDH}Scope")] == [
        "DOCUMENTID", "PROCESSID", "COUNTRY_C1"]


def test_the_time_is_written_with_its_zone():
    rome = AT.astimezone(timezone(timedelta(hours=1)))
    assert _told(enveloped(_ubl(), instance_id=UUID, at=rome),
                 "DocumentIdentification/CreationDateAndTime") == "2026-12-26T09:30:00Z"


def test_a_credit_note_is_another_document():
    rendered, _ = sale(renderer="ubl", kind=DocumentType.CREDIT_NOTE)
    written = enveloped(rendered.content, instance_id=UUID, at=AT)
    assert _told(written, "DocumentIdentification/Type") == "CreditNote"
    assert _told(written, "DocumentIdentification/Standard") == (
        "urn:oasis:names:specification:ubl:schema:xsd:CreditNote-2")
    assert _scope(written, "DOCUMENTID") == (
        "urn:oasis:names:specification:ubl:schema:xsd:CreditNote-2::CreditNote##"
        "urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0::2.1", "busdox-docid-qns")


@pytest.mark.parametrize(("customization", "scheme"), [
    (BILLING, "busdox-docid-qns"), (XRECHNUNG_CUSTOMIZATION, "busdox-docid-qns"),
    (NLCIUS_CUSTOMIZATION, "busdox-docid-qns"), ("urn:peppol:pint:billing-1@eu-1", "peppol-doctype-wildcard"),
    ("urn:peppol:pint:billing-1@jp-1", "peppol-doctype-wildcard")])
def test_the_type_carries_the_rules_the_document_follows(customization, scheme):
    """Lo schema è quello che l'elenco di Peppol dà a ogni tipo."""
    value, found = _scope(enveloped(_ubl(customization), instance_id=UUID, at=AT), "DOCUMENTID")
    assert value == f"urn:oasis:names:specification:ubl:schema:xsd:Invoice-2::Invoice##{customization}::2.1"
    assert found == scheme


@pytest.mark.parametrize(("customization", "sender", "receiver", "country"), [
    (BILLING, "0088:7315458756324", "0088:4562458856624", "BE"),
    (SELF_BILLING, "0088:4562458856624", "0088:7315458756324", "IT"),
    ("urn:peppol:pint:selfbilling-1@jp-1", "0088:4562458856624", "0088:7315458756324", "IT")])
def test_who_sends_is_who_issues_the_document(customization, sender, receiver, country):
    """BR-SBDH-1 e 2; in un'autofattura le parti si scambiano (BR-SBDH-3 e 4)."""
    written = enveloped(_ubl(customization), instance_id=UUID, at=AT)
    assert (_told(written, "Sender/Identifier"), _told(written, "Receiver/Identifier")) == (sender, receiver)
    assert _scope(written, "COUNTRY_C1") == (country, None)


def test_the_same_facts_without_the_envelope():
    envelope = envelope_of(_ubl())
    assert (envelope.sender, envelope.receiver) == ("0088:7315458756324", "0088:4562458856624")
    assert envelope.document_type == f"{envelope.standard}::Invoice##{BILLING}::2.1"
    assert envelope.process == "urn:fdc:peppol.eu:2017:poacc:billing:01:1.0"


# ── il documento resta quello ──────────────────────────────────────────────


def test_the_document_is_not_rewritten():
    content = _ubl(causale="Più sale & meno zucchero <subito> è €")
    written = enveloped(content, instance_id=UUID, at=AT)
    body = content[content.index(b"<Invoice"):].rstrip()
    assert body in written and written.count(b"<?xml") == 1
    (_, inside), = invoices_in(written, "ricevuta.xml")
    assert parse_invoice(inside).causale == "Più sale & meno zucchero <subito> è €"


@pytest.mark.parametrize("encoding", ["ISO-8859-1", "UTF-16", "utf-8", "UTF-8-SIG"])
def test_the_envelope_has_one_encoding(encoding):
    """§2.2: busta e documento hanno la stessa codifica."""
    text = _ubl(causale="Perché sì").decode("utf-8")
    declared = encoding.removesuffix("-SIG")
    head, _, rest = text.partition("?>")
    assert "encoding=" in head
    content = (f'<?xml version="1.0" encoding="{declared}"?>' + rest).encode(encoding)
    written = enveloped(content, instance_id=UUID, at=AT)
    assert "Perché sì" in written.decode("utf-8")
    assert ET.fromstring(written).find(f"*/{CBC}Note") is not None


def test_what_comes_before_the_document_stays_out():
    """Una dichiarazione di tipo o un foglio di stile, dentro la busta, non sono ammessi."""
    head, _, rest = _ubl().decode("utf-8").partition("?>")
    content = f'{head}?>\n<?xml-stylesheet href="a.xsl"?>\n<!DOCTYPE Invoice>\n<!-- prova -->{rest}'.encode()
    written = enveloped(content, instance_id=UUID, at=AT)
    assert b"<!DOCTYPE" not in written and b"stylesheet" not in written
    assert ET.fromstring(written).find(f"*/{CBC}ID") is not None


# ── ciò che non si può consegnare ──────────────────────────────────────────


def _without(path: str) -> bytes:
    """La fattura senza un elemento."""
    root = ET.fromstring(_ubl())
    parent, _, last = path.rpartition("/")
    holder = root.find(parent) if parent else root
    child = holder.find(last)
    holder.remove(child)
    return ET.tostring(root)


@pytest.mark.parametrize(("path", "says"), [
    (f"{CAC}AccountingCustomerParty/{CAC}Party/{CBC}EndpointID", "recapito elettronico del cliente"),
    (f"{CAC}AccountingSupplierParty/{CAC}Party/{CBC}EndpointID", "recapito elettronico del venditore"),
    (f"{CBC}ProfileID", "ProfileID"), (f"{CBC}CustomizationID", "CustomizationID"),
    (f"{CAC}AccountingSupplierParty/{CAC}Party/{CAC}PostalAddress/{CAC}Country", "paese del venditore")])
def test_a_document_without_an_address_does_not_leave(path, says):
    with pytest.raises(ValidationError, match=says):
        enveloped(_without(path), instance_id=UUID, at=AT)


@pytest.mark.parametrize(("scheme", "identifier"), [
    ("EM", "fatture@cliente.example"), ("0088", "73 15"), ("9930", "DE/136695976"), ("088", "7315458756324"),
    ("0088", "7" * 131)])
def test_an_address_that_is_not_of_the_network(scheme, identifier):
    """POLICY 1: XRechnung ammette anche un indirizzo di posta, ma la rete non ci arriva."""
    invoice = _invoice()
    invoice.buyer.endpoint_scheme, invoice.buyer.endpoint_id = scheme, identifier
    content = get_renderer("ubl").render(invoice).content
    with pytest.raises(ValidationError, match="non è un partecipante") as caught:
        enveloped(content, instance_id=UUID, at=AT)
    assert identifier not in str(caught.value)


def test_only_an_invoice_in_ubl():
    with pytest.raises(ValidationError, match="UBL"):
        enveloped(sale()[0].content, instance_id=UUID, at=AT)
    with pytest.raises(ValidationError, match="XML non valido"):
        enveloped(b"%PDF-1.7", instance_id=UUID, at=AT)


def test_a_document_already_in_its_envelope_stays_as_it_is():
    mine = enveloped(_ubl(), instance_id=UUID, at=AT)
    assert enveloped(mine, instance_id="un'altra", at=AT + timedelta(days=1)) == mine


@pytest.mark.parametrize("document_type, invoice", [
    # «Document types» 9.8: fatture in ogni sintassi, anche in quelle che il pacchetto non legge.
    ("urn:oasis:names:specification:ubl:schema:xsd:Invoice-2::Invoice##urn:cen.eu:en16931:2017#compliant"
     "#urn:fdc:peppol.eu:2017:poacc:billing:3.0::2.1", True),
    ("urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100::CrossIndustryInvoice##urn:cen.eu:en16931:2017"
     "#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0::D16B", True),
    ("urn:peppol:doctype:pdf+xml##urn:cen.eu:en16931:2017#conformant#urn:peppol:france:billing:Factur-X:1.0::D22B",
     True),
    ("urn:peppol:doctype:edifact:INVOIC##eb2b::0", True), ("urn:peppol:doctype:x12:810##eb2b::0", True),
    ("urn:peppol:doctype:bilateral##eb2b:invoice::0", True),
    # Il resto della rete: ordini, risposte, conferme.
    ("urn:peppol:doctype:edifact:ORDERS##eb2b::0", False), ("urn:peppol:doctype:pdf+xml##eb2b:order-x:1.0::0", False),
    ("urn:oasis:names:specification:ubl:schema:xsd:ApplicationResponse-2::ApplicationResponse##"
     "urn:fdc:peppol.eu:poacc:trns:invoice_response:3::2.1", False),
    ("urn:oasis:names:specification:ubl:schema:xsd:Order-2::Order##urn:fdc:peppol.eu:poacc:trns:order:3::2.1", False),
    ("", False)])
def test_which_documents_of_the_network_are_invoices(document_type, invoice):
    assert is_invoice_type(document_type) is invoice
