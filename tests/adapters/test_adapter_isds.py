"""ISDS, le caselle dati ceche: la ricerca della casella e l'invio, contro i manuali del sistema.

Letti il 2026-12-26 in https://datovka.gov.cz/info/cs/80.html (regolamento del 26/6/2026): «WS pro manipulaci s datovými
zprávami» 3.8.1 (§1.3 le forme, §1.9 i limiti, §2.1 ``CreateMessage`` col suo esempio), «WS pro vyhledávání datových
schránek» (§2.2 ``ISDSSearch3``), «WS související s přístupem do ISDS» (§1.2 e §1.3 le pagine d'errore), gli XSD. Il
seguito di un invio è in ``test_adapter_isds_after.py``.
"""
from __future__ import annotations

import asyncio
import base64
from datetime import UTC, date, datetime
from typing import Any
from xml.etree import ElementTree as ET

import httpx
import pytest

from einvoice import Address, Attachment, DocumentType, Invoice, LineItem, Party, get_renderer
from einvoice.errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
    ValidationError,
)
from einvoice.formats.base import RenderedDocument
from einvoice.transport import transport_for_provider
from wire_tools import ScriptedWire, lost

LIVE, TEST = "https://ws1.datovka.gov.cz", "https://ws1.datovka-test.gov.cz"
NAMESPACE = "http://isds.czechpoint.cz/v20"
IS = f"{{{NAMESPACE}}}"
NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"
NOON = datetime(2026, 12, 26, 11, 0, tzinfo=UTC)
CREDENTIALS = {"username": "abcd12", "password": "Heslo 1"}
PDF = b"%PDF-1.7\n%%EOF\n"
#: Le due caselle degli esempi del manuale che hanno il carattere di controllo giusto.
BOX, OTHER = "kv62bqf", "aydaadk"
SELLER = Party(name="Dodavatel s.r.o.", vat_number="CZ12345679", registration_number="12345679", country_code="CZ",
               address=Address("Dlouhá 1", "11000", "Praha", country="CZ"))
BUYER = Party(name="Obec Vzorová", registration_number="00006947", country_code="CZ",
              address=Address("Krátká 8", "12000", "Praha", country="CZ"))


class _Wire(ScriptedWire):
    """Un filo con l'orologio fermo."""

    @staticmethod
    def now() -> datetime:
        return NOON


def run(work: Any) -> Any:
    return asyncio.run(work)


def bill(renderer: str = "ubl", **changes: Any) -> Any:
    """Una fattura a un comune e il suo file: gli argomenti di ``transmit``."""
    invoice = Invoice(**{"number": "2026/0007", "date": date(2026, 12, 26), "seller": SELLER, "buyer": BUYER,
                         "currency": "CZK", "payment_terms_note": "14 dnů", "lines": [LineItem("Práce", 1, 1000, 21)],
                         **changes})
    return get_renderer(renderer).render(invoice), invoice


def boxes(*replies: Any, environment: str | None = "sandbox", **given: Any) -> Any:
    return transport_for_provider("isds", wire=_Wire(*replies), environment=environment, **{**CREDENTIALS, **given})


def seen(transport: Any) -> list[httpx.Request]:
    return transport._gate.inner.seen


def asked(transport: Any, which: int = -1) -> ET.Element:
    """L'operazione dentro la busta di una chiamata."""
    operation, = ET.fromstring(seen(transport)[which].content).find("{http://schemas.xmlsoap.org/soap/envelope/}Body")
    return operation


def fields(element: ET.Element) -> list[tuple[str, str | None]]:
    """Gli elementi in ordine; ``None`` è un ``xsi:nil``."""
    return [(one.tag.removeprefix(IS), None if one.get(NIL) == "true" else one.text) for one in element]


def soap(inside: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, headers={"Content-Type": "text/xml;charset=UTF-8"}, content=(
        '<?xml version="1.0" encoding="UTF-8"?><SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/">'
        f"<SOAP-ENV:Body>{inside}</SOAP-ENV:Body></SOAP-ENV:Envelope>").encode())


def told(operation: str, inside: str = "", code: str = "0000", why: str = "Provedeno úspěšně.") -> httpx.Response:
    """Una risposta di ISDS, scritta come quelle del manuale. Un rifiuto porta solo lo stato."""
    kind = "db" if operation == "ISDSSearch3" else "dm"
    return soap(f'<q:{operation}Response xmlns:q="{NAMESPACE}" xmlns:xsi="{NIL[1:-4]}">{inside}<q:{kind}Status>'
                f"<q:{kind}StatusCode>{code}</q:{kind}StatusCode><q:{kind}StatusMessage>{why}</q:{kind}StatusMessage>"
                f"</q:{kind}Status></q:{operation}Response>")


def found(*boxes_found: tuple[str, str, str]) -> httpx.Response:
    """``ISDSSearch3Response``: casella, tipo, che cosa ci si può mandare."""
    listed = "".join(
        f"<q:dbResult><q:dbID>{box}</q:dbID><q:dbType>{kind}</q:dbType><q:dbName>Obec Vzorová</q:dbName>"
        '<q:dbAddress>Krátká 8, 12000 Praha, CZ</q:dbAddress><q:dbBiDate xsi:nil="true"/><q:dbICO>00006947</q:dbICO>'
        f'<q:dbIdOVM xsi:nil="true"/><q:dbSendOptions>{admits}</q:dbSendOptions></q:dbResult>'
        for box, kind, admits in boxes_found)
    count = len(boxes_found)
    return told("ISDSSearch3", f"<q:totalCount>{count}</q:totalCount><q:currentCount>{count}</q:currentCount>"
                f"<q:position>0</q:position><q:lastPage>true</q:lastPage><q:dbResults>{listed}</q:dbResults>",
                why="Operace proběhla úspěšně")


TOWN = found((BOX, "OVM", "DZ"))
TAKEN = told("CreateMessage", "<q:dmID>169100</q:dmID>")


# ── l'invio ────────────────────────────────────────────────────────────────


def test_a_message_has_the_form_of_the_manual():
    """§2.1: tutti i campi della busta nell'ordine dell'XSD, i vuoti come ``nil``, e la fattura come primo file."""
    transport = boxes(TOWN, TAKEN)
    rendered, invoice = bill()
    sent = run(transport.transmit(rendered, invoice))
    assert (sent.provider_id, sent.status, sent.environment, sent.filename) == (
        "169100", "submitted", "sandbox", rendered.filename)
    search, message = seen(transport)
    assert [str(one.url) for one in (search, message)] == [f"{TEST}/DS/df", f"{TEST}/DS/dz"]
    for one in (search, message):
        assert one.method == "POST" and one.headers["Content-Type"] == "text/xml; charset=utf-8"
        assert one.headers["SOAPAction"] == '""'
        assert one.headers["Authorization"] == "Basic " + base64.b64encode(b"abcd12:Heslo 1").decode()
    operation = asked(transport)
    assert operation.tag == f"{IS}CreateMessage"
    envelope, files = operation
    assert fields(envelope) == [
        ("dmSenderOrgUnit", None), ("dmSenderOrgUnitNum", None), ("dbIDRecipient", BOX), ("dmRecipientOrgUnit", None),
        ("dmRecipientOrgUnitNum", None), ("dmToHands", None), ("dmAnnotation", "Faktura 2026/0007"),
        ("dmRecipientRefNumber", None), ("dmSenderRefNumber", "2026/0007"), ("dmRecipientIdent", None),
        ("dmSenderIdent", None), ("dmLegalTitleLaw", None), ("dmLegalTitleYear", None), ("dmLegalTitleSect", None),
        ("dmLegalTitlePar", None), ("dmLegalTitlePoint", None), ("dmPersonalDelivery", "false"),
        ("dmAllowSubstDelivery", None)]
    only, = files
    assert only.attrib == {"dmMimeType": "application/xml", "dmFileMetaType": "main", "dmFileDescr": rendered.filename}
    assert only[0].tag == f"{IS}dmEncodedContent" and base64.b64decode(only[0].text) == rendered.content


def test_the_box_is_searched_by_the_ico():
    """«ISDSSearch3», §2.2: ``pageSize`` non più di 100, e gli elementi senza valore sono ``nil``."""
    transport = boxes(TOWN)
    listed = run(transport.find_boxes("6947"))
    assert fields(asked(transport)) == [("searchText", "00006947"), ("searchType", "ICO"), ("searchScope", None),
                                        ("page", "0"), ("pageSize", "100")]
    assert [(one["dbID"], one["dbType"], one["dbSendOptions"]) for one in listed] == [(BOX, "OVM", "DZ")]
    assert run(boxes(found()).find_boxes("00006947")) == []
    for wrong in ("", "123456789", "12 34 56a", "CZ12345679"):
        with pytest.raises(ValueError, match="otto cifre"):
            run(boxes().find_boxes(wrong))


@pytest.mark.parametrize("given, searched", [
    ({"registration_number": "00006947"}, "00006947"), ({"registration_number": "694 7"}, "00006947"),
    ({"registration_number": "00006947", "vat_number": "CZ699001182"}, "00006947"),
    ({"vat_number": "CZ12345679"}, "12345679"), ({"registration_number": "n/a", "vat_number": "12345679"}, "12345679")])
def test_where_the_ico_comes_from(given, searched):
    transport = boxes(TOWN, TAKEN)
    buyer = Party(name="Obec Vzorová", country_code="CZ", address=BUYER.address, **given)
    run(transport.transmit(*bill(buyer=buyer)))
    assert asked(transport, 0)[0].text == searched


@pytest.mark.parametrize("country, given", [
    ("CZ", {}), ("CZ", {"vat_number": "CZ699001182"}), ("SK", {"registration_number": "12345679"}),
    ("DE", {"vat_number": "DE123456789"})])
def test_without_an_ico_nothing_leaves(country, given):
    """Una partita IVA di nove o dieci cifre è il numero personale di chi compra: non è un IČO, e non si cerca."""
    transport = boxes()
    buyer = Party(name="Jan Vzor", country_code=country, address=Address("A 1", "12000", "B", country=country), **given)
    with pytest.raises(ValidationError, match="registration_number") as refused:
        run(transport.transmit(*bill(buyer=buyer)))
    assert seen(transport) == [] and "699001182" not in str(refused.value)


def test_a_subject_with_more_boxes():
    """Le caselle «na žádost» (``…_REQ``) sono uffici della stessa persona giuridica: vale la principale."""
    transport = boxes(found((OTHER, "OVM_REQ", "DZ"), (BOX, "OVM ", "DZ")), TAKEN)
    run(transport.transmit(*bill()))
    assert asked(transport)[0][2].text == BOX
    for unclear in (((OTHER, "OVM", "DZ"), (BOX, "OVM", "DZ")), ((OTHER, "PO_REQ", "ALL"), (BOX, "PO_REQ", "ALL"))):
        transport = boxes(found(*unclear))
        with pytest.raises(ValidationError, match="ha 2 caselle"):
            run(transport.transmit(*bill()))
        assert len(seen(transport)) == 1


@pytest.mark.parametrize("listed", [(), ((BOX, "OVM", "NONE"),), ((BOX, "PO", "DISABLED"),), ((BOX, "PO", ""),),
                                    ((OTHER, "PO_REQ", "NONE"), (BOX, "OVM_PO ", "NONE"))])
def test_a_box_that_does_not_receive(listed):
    transport = boxes(found(*listed))
    with pytest.raises(DocumentRejected, match="Non è partito niente") as refused:
        run(transport.transmit(*bill()))
    assert len(seen(transport)) == 1 and len(refused.value.raw["dbResults"]) == len(listed)


@pytest.mark.parametrize("admits", ["PDZ", "ALL"])
def test_between_private_parties_a_message_is_paid(admits):
    """https://datovka.gov.cz/info/cs/82.html: parte solo se chi manda ha detto di sì."""
    transport = boxes(found((BOX, "PO", admits)))
    with pytest.raises(ValidationError, match="paid_messages"):
        run(transport.transmit(*bill()))
    assert len(seen(transport)) == 1
    transport = boxes(found((BOX, "PO", admits)), TAKEN, extra={"paid_messages": True})
    assert run(transport.transmit(*bill())).provider_id == "169100"


def test_the_boxes_of_the_caller_are_not_searched():
    transport = boxes(TAKEN, extra={"boxes": {"6947": f" {BOX.upper()} "}})
    run(transport.transmit(*bill()))
    assert len(seen(transport)) == 1 and asked(transport)[0][2].text == BOX


@pytest.mark.parametrize("given, why", [
    ([BOX], "dizionario"), ({"00006947": "kv62bqg"}, "voce 1"), ({"00006947": BOX, "x": BOX}, "voce 2"),
    ({"00006947": "kv62bq"}, "voce 1"), ({"00006947": "kv62bq1"}, "voce 1"), ({"00006947": None}, "voce 1")])
def test_a_wrong_box_is_told_at_once(given, why):
    """§1.3.4: sette caratteri, senza ``o``, ``l``, ``0`` e ``1``, e l'ultimo controlla gli altri."""
    with pytest.raises(ProviderConfigError, match=why) as refused:
        boxes(extra={"boxes": given})
    assert "kv62" not in str(refused.value)


def test_a_credit_note_and_its_attachments():
    """I PDF della fattura si vedono anche fuori dal file; un foglio di calcolo resta dentro."""
    transport = boxes(TOWN, TAKEN)
    rendered, invoice = bill(document_type=DocumentType.CREDIT_NOTE, number="  D\u200b-1\t2 ", attachments=[
        Attachment("výkaz.pdf", PDF, "application/pdf"), Attachment("../faktura", PDF), Attachment("data.xlsx", b"PK\x03\x04")])
    run(transport.transmit(rendered, invoice))
    envelope, files = asked(transport)
    assert (envelope[6].text, envelope[8].text) == ("Dobropis D-1 2", "D-1 2")
    assert [(one.get("dmFileMetaType"), one.get("dmMimeType"), one.get("dmFileDescr")) for one in files] == [
        ("main", "application/xml", rendered.filename), ("enclosure", "application/pdf", "výkaz.pdf"),
        ("enclosure", "application/pdf", "faktura.pdf")]
    assert base64.b64decode(files[2][0].text) == PDF


@pytest.mark.parametrize("name, content, shown, mime", [
    ("faktura", b"<Invoice/>", "faktura.xml", "application/xml"), ("a&\"b.XML", b"<Invoice/>", 'a&_b.XML', "application/xml"),
    ("faktura.xml", PDF, "faktura.xml.pdf", "application/pdf")])
def test_the_name_says_what_the_file_is(name, content, shown, mime):
    """§2.1.2: ISDS confronta estensione, tipo e contenuto, e non prende un file che si contraddice."""
    transport = boxes(TOWN, TAKEN)
    run(transport.transmit(RenderedDocument("ubl", content, "x/y", name), bill()[1]))
    only, = asked(transport)[1]
    assert (only.get("dmFileDescr"), only.get("dmMimeType")) == (shown, mime)


def test_a_file_that_is_neither_an_xml_nor_a_pdf():
    transport = boxes()
    with pytest.raises(ValidationError, match="né un PDF"):
        run(transport.transmit(RenderedDocument("ubl", b"0\x82\x01", "x/y", "faktura.xml"), bill()[1]))
    assert seen(transport) == []


# ── chi dice di no ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("code, why, kind", [
    ("1214", "Obsah souboru nebyl identifikován", DocumentRejected), ("1225", "Neplatný znak na vstupu", DocumentRejected),
    ("1201", "Schránka odesílatele je znepřístupněna", CredentialsRejected),
    ("1004", "Nemáte právo provést tuto akci", CredentialsRejected)])
def test_isds_does_not_take_the_message(code, why, kind):
    """§2.1.2 e §2.1.3: un messaggio rifiutato all'ingresso non è registrato da nessuna parte."""
    transport = boxes(TOWN, told("CreateMessage", code=code, why=why))
    with pytest.raises(kind, match=why) as refused:
        run(transport.transmit(*bill()))
    assert (refused.value.code, refused.value.raw["dmStatus"]["dmStatusCode"]) == (code, code)
    assert not isinstance(refused.value, OutcomeUnknown) and len(seen(transport)) == 2


@pytest.mark.parametrize("code, kind", [("3008", RateLimited), ("3009", RateLimited), ("1155", ProviderError)])
def test_a_search_that_isds_does_not_do(code, kind):
    """§1.9: troppe chiamate insieme. ``1155`` è l'errore d'esempio del manuale della ricerca."""
    transport = boxes(told("ISDSSearch3", code=code, why="Neplatný vstupní parametr searchScope OVM_NOTÁŘ"))
    with pytest.raises(kind) as refused:
        run(transport.transmit(*bill()))
    assert refused.value.code == code and type(refused.value) is kind and len(seen(transport)) == 1


PAGE = ('<html><body><h1>Authentication required!</h1><p>This server could not verify that you are authorized to access '
        'the URL "/DS/df".</p><p>{}</p><p>Error 401</p></body></html>')


@pytest.mark.parametrize("said, why", [
    ("You either supplied the wrong credentials (e.g., bad password)", "scaduta"),
    ("Prihlaseni blokovano do / Login blocked until: 13:04:39", "fino alle 13:04:39"),
    ("Bezpecnostni mechanismus ISDS neumoznil prihlaseni.", "l'indirizzo da cui si chiama")])
def test_who_calls_is_not_admitted(said, why):
    """Le tre pagine di «Chybové stránky» (accesso, §1.3)."""
    transport = boxes(httpx.Response(401, html=PAGE.format(said)))
    with pytest.raises(CredentialsRejected, match=why):
        run(transport.transmit(*bill()))
    assert len(seen(transport)) == 1


# ── una risposta che non arriva ────────────────────────────────────────────


@pytest.mark.parametrize("reply", [lost(), lost(httpx.ConnectError), httpx.Response(503)])
def test_a_search_is_asked_again(reply, no_waiting):
    """Cercare due volte non cambia niente, e il 503 è una sosta annunciata (accesso, §1.2)."""
    transport = boxes(reply, reply, TOWN, TAKEN)
    assert run(transport.transmit(*bill())).provider_id == "169100" and no_waiting == [0.5, 1.5]
    transport = boxes(reply, reply, reply)
    with pytest.raises(ProviderUnreachable):
        run(transport.transmit(*bill()))


@pytest.mark.parametrize("reply", [
    lost(), httpx.Response(504), httpx.Response(200, html="<html><body>Údržba</body></html>"), httpx.Response(200),
    told("CreateMessage"), told("CreateMessage", '<q:dmID xsi:nil="true"/>'),
    soap("<SOAP-ENV:Fault><faultcode>SOAP-ENV:Server</faultcode><faultstring>chyba</faultstring></SOAP-ENV:Fault>", 500)])
def test_a_message_that_may_have_left_is_not_sent_again(reply):
    transport = boxes(TOWN, reply)
    with pytest.raises(OutcomeUnknown) as unknown:
        run(transport.transmit(*bill()))
    assert len(seen(transport)) == 2
    assert unknown.value.raw["sent_at"] == NOON.isoformat() and unknown.value.raw["box"] == BOX


@pytest.mark.parametrize("status", [200, 500])
def test_a_call_written_badly_leaves_nothing(status):
    """Un ``Fault`` «Client» (SOAP 1.1, §4.4.1): la richiesta non è stata letta."""
    transport = boxes(TOWN, soap("<SOAP-ENV:Fault><faultcode>SOAP-ENV:Client</faultcode>"
                                 "<faultstring>Neplatný požadavek</faultstring></SOAP-ENV:Fault>", status))
    with pytest.raises(ProviderError, match="Neplatný požadavek") as refused:
        run(transport.transmit(*bill()))
    assert not isinstance(refused.value, OutcomeUnknown)


def test_a_message_when_isds_is_closed_has_not_left():
    transport = boxes(TOWN, httpx.Response(503))
    with pytest.raises(ProviderUnreachable):
        run(transport.transmit(*bill()))
    assert len(seen(transport)) == 2
