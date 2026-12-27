"""Il Sistema di Interscambio simulato: i controlli e le ricevute.

Due garanzie, entrambe verificabili da fuori:

* ogni controllo dell'Appendice 1 che il mock rifà scatta sul file che lo
  viola, col suo codice — e **non** scatta sui file che il pacchetto scrive,
  che è l'uso del verificatore come oracolo del renderer;
* ogni ricevuta che il mock produce rispetta lo schema ufficiale dei messaggi,
  e il lettore di ricevute del pacchetto la rilegge per ciò che è.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from lxml import etree

from einvoice import (
    Address,
    AllowanceCharge,
    DocumentReference,
    DocumentType,
    Invoice,
    LineItem,
    NotificationType,
    Party,
    SocialSecurityFund,
    TransmissionFormat,
    VatNature,
    build_fattura_xml,
    parse_sdi_receipt,
)
from einvoice.mock import (
    MOCK_NOTE,
    SdiRegistry,
    build_receipt,
    check_sdi_file,
    receipt_filename,
    sdi_identifier,
)
from einvoice.mock.model import Finding
from test_fatturapa import _full

SCHEMAS = Path(__file__).parent / "schemas" / "fatturapa"
RECEIVED = date(2026, 12, 4)
FILENAME = "IT07643520567_00001.xml"


def _invoice(**overrides) -> Invoice:
    fields = {
        "number": "12/2026", "date": date(2026, 12, 1),
        "seller": Party(name="Trattoria Da Mario Srl", vat_number="07643520567",
                        address=Address("Via Roma 1", "20100", "Milano", "MI")),
        "buyer": Party(name="Cliente Spa", vat_number="09876543217", sdi_code="ABCDEFG",
                       address=Address("Via Verdi 9", "00100", "Roma", "RM")),
        "lines": [LineItem("Cena aziendale", Decimal("2"), Decimal("50"), Decimal("10")),
                  LineItem("Vino", Decimal("1"), Decimal("30"), Decimal("22"))],
    }
    fields.update(overrides)
    return Invoice(**fields)


def _codes(xml: bytes, **kwargs) -> list[str]:
    kwargs.setdefault("received_on", RECEIVED)
    return [f.code for f in check_sdi_file(xml, **kwargs).findings]


def _mutate(xml: bytes, change: Callable[[ET.Element], None]) -> bytes:
    root = ET.fromstring(xml)
    change(root)
    return ET.tostring(root, encoding="UTF-8", xml_declaration=True)


def _path(root: ET.Element, path: str) -> ET.Element:
    found = root.find(path)
    assert found is not None, path
    return found


DOC = "FatturaElettronicaBody/DatiGenerali/DatiGeneraliDocumento"
LINE = "FatturaElettronicaBody/DatiBeniServizi/DettaglioLinee"
SUMMARY = "FatturaElettronicaBody/DatiBeniServizi/DatiRiepilogo"
HEADER = "FatturaElettronicaHeader"


# ── i file che il pacchetto scrive passano ────────────────────────────────


def test_a_plain_invoice_passes_every_control():
    result = check_sdi_file(build_fattura_xml(_invoice()), filename=FILENAME,
                            received_on=RECEIVED)
    assert result.findings == []
    assert result.accepted and result.format == "FPR12" and not result.simplified
    assert result.documents == [("TD01", date(2026, 12, 1), "12/2026")]
    assert result.has_delivery_channel


def test_the_fully_loaded_invoice_passes_every_control():
    """Ritenuta, cassa, bollo, sconto di riga e di documento, arrotondamento,
    due aliquote, allegato: tutto ciò che il renderer sa scrivere, insieme."""
    assert _codes(build_fattura_xml(_full())) == []


@pytest.mark.parametrize("amount", ["1.50", "10", "37.25"])
def test_a_document_discount_does_not_trip_the_taxable_amount_control(amount):
    """Il difetto che il verificatore ha trovato: lo sconto di documento stava
    nel blocco 2.1.1.8, che la formula del controllo 00422 non conta. Sopra un
    euro di sconto, ogni fattura era uno scarto."""
    invoice = _invoice(allowances_charges=[AllowanceCharge(Decimal(amount),
                                                           vat_rate=Decimal("10"))])
    xml = build_fattura_xml(invoice)
    assert _codes(xml) == []
    # E il difetto si riproduce rimettendo il file nella forma di prima.
    def as_before(root: ET.Element) -> None:
        beni = _path(root, "FatturaElettronicaBody/DatiBeniServizi")
        doc = _path(root, DOC)
        for line in beni.findall("DettaglioLinee"):
            if line.findtext("TipoCessionePrestazione") == "SC":
                beni.remove(line)
                block = ET.Element("ScontoMaggiorazione")
                ET.SubElement(block, "Tipo").text = "SC"
                ET.SubElement(block, "Importo").text = line.findtext("PrezzoTotale").lstrip("-")
                doc.insert(list(doc).index(doc.find("ImportoTotaleDocumento")), block)
    expected = ["00422"] if Decimal(amount) > 1 else []
    assert _codes(_mutate(xml, as_before)) == expected


def test_a_simplified_invoice_passes_and_is_recognised():
    invoice = _invoice(document_type=DocumentType.SIMPLIFIED_INVOICE,
                       buyer=Party(tax_code="RSSMRA80A01H501U"))
    result = check_sdi_file(build_fattura_xml(invoice), filename=FILENAME, received_on=RECEIVED)
    assert result.findings == []
    assert result.simplified and result.format == "FSM10"
    # Un consumatore senza PEC: nessun canale, la fattura va nell'area riservata.
    assert not result.has_delivery_channel


def test_every_document_type_the_package_renders_passes():
    foreign = Party(name="Supplier GmbH", vat_number="DE136695976", country_code="DE",
                    address=Address("Hauptstr. 1", "10115", "Berlin", country="DE"))
    me = Party(name="Trattoria Da Mario Srl", vat_number="07643520567",
               address=Address("Via Roma 1", "20100", "Milano", "MI"))
    for doc_type in DocumentType:
        if doc_type.is_simplified:
            continue
        code = doc_type.value
        refs = [DocumentReference("invoice", "7/2026", date(2026, 11, 1))] \
            if doc_type.corrects_an_earlier_document else []
        kwargs: dict = {"document_type": doc_type, "references": refs}
        if code in ("TD17", "TD18", "TD19", "TD28"):
            kwargs.update(seller=foreign, buyer=Party(
                name=me.name, vat_number=me.vat_number, sdi_code="ABCDEFG", address=me.address))
        elif code in ("TD21", "TD27"):
            kwargs.update(buyer=Party(name=me.name, vat_number=me.vat_number,
                                      sdi_code="ABCDEFG", address=me.address))
        assert _codes(build_fattura_xml(_invoice(**kwargs))) == [], code


# ── ogni controllo scatta sul file che lo viola ───────────────────────────


def _set(path: str, value: str) -> Callable[[ET.Element], None]:
    return lambda root: setattr(_path(root, path), "text", value)


def _remove(parent: str, child: str) -> Callable[[ET.Element], None]:
    def change(root: ET.Element) -> None:
        owner = _path(root, parent)
        owner.remove(_path(owner, child))
    return change


def _append(parent: str, tag: str, text: str, *, before: str | None = None):
    def change(root: ET.Element) -> None:
        owner = _path(root, parent)
        node = ET.Element(tag)
        node.text = text
        if before is None:
            owner.append(node)
        else:
            owner.insert(list(owner).index(_path(owner, before)), node)
    return change


def _zero_rated() -> Invoice:
    return _invoice(lines=[LineItem("Esente", Decimal("1"), Decimal("100"), Decimal("0"),
                                    nature=VatNature.EXEMPT)])


VIOLATIONS: list[tuple[str, Callable[[], Invoice], Callable[[ET.Element], None]]] = [
    ("00400", _zero_rated, _remove(LINE, "Natura")),
    ("00401", _invoice, _append(LINE, "Natura", "N4")),
    ("00411", _invoice, _append(LINE, "Ritenuta", "SI")),
    ("00417", _invoice, _remove(f"{HEADER}/CessionarioCommittente/DatiAnagrafici", "IdFiscaleIVA")),
    ("00420", lambda: _invoice(lines=[LineItem("RC", Decimal("1"), Decimal("100"), Decimal("0"),
                                               nature=VatNature("N6.9"))]),
     _set(f"{SUMMARY}/EsigibilitaIVA", "S")),
    ("00421", _invoice, _set(f"{SUMMARY}/Imposta", "99.00")),
    ("00422", _invoice, lambda root: (
        setattr(_path(root, f"{SUMMARY}/ImponibileImporto"), "text", "50.00"),
        setattr(_path(root, f"{SUMMARY}/Imposta"), "text", "5.00"))[0]),
    ("00423", _invoice, _set(f"{LINE}/PrezzoTotale", "99.00")),
    ("00424", _invoice, lambda root: (
        setattr(_path(root, f"{LINE}/AliquotaIVA"), "text", "0.10"),
        setattr(_path(root, f"{SUMMARY}/AliquotaIVA"), "text", "0.10"))[0]),
    ("00425", _invoice, _set(f"{DOC}/Numero", "FT-A")),
    ("00428", _invoice, lambda root: root.set("versione", "FPA12")),
    ("00429", _zero_rated, _remove(SUMMARY, "Natura")),
    ("00430", _invoice, _append(SUMMARY, "Natura", "N4", before="ImponibileImporto")),
    ("00445", _zero_rated, lambda root: (
        setattr(_path(root, f"{LINE}/Natura"), "text", "N2"),
        setattr(_path(root, f"{SUMMARY}/Natura"), "text", "N2"))[0]),
    ("00471", _invoice, _set(f"{HEADER}/CessionarioCommittente/DatiAnagrafici/IdFiscaleIVA/IdCodice",
                             "07643520567")),
    ("00472", _invoice, _set(f"{DOC}/TipoDocumento", "TD21")),
    ("00473", _invoice, _set(f"{DOC}/TipoDocumento", "TD17")),
    ("00300", _invoice, _set(f"{HEADER}/DatiTrasmissione/IdTrasmittente/IdCodice", "07643520568")),
    ("00301", _invoice, _set(f"{HEADER}/CedentePrestatore/DatiAnagrafici/IdFiscaleIVA/IdCodice",
                             "07643520568")),
    ("00305", _invoice, _set(
        f"{HEADER}/CessionarioCommittente/DatiAnagrafici/IdFiscaleIVA/IdCodice", "09876543218")),
    ("00311", _invoice, _set(f"{HEADER}/DatiTrasmissione/CodiceDestinatario", "abc")),
    ("00313", _invoice, _set(f"{HEADER}/DatiTrasmissione/CodiceDestinatario", "XXXXXXX")),
    ("00427", _invoice, _set(f"{HEADER}/DatiTrasmissione/CodiceDestinatario", "UFABCD")),
]


@pytest.mark.parametrize(("code", "make", "change"), VIOLATIONS, ids=[v[0] for v in VIOLATIONS])
def test_each_control_fires_on_the_file_that_breaks_it(code, make, change):
    xml = build_fattura_xml(make())
    assert _codes(xml) == [], "il file di partenza deve essere pulito"
    assert code in _codes(_mutate(xml, change))


def test_a_missing_summary_is_reported_under_both_its_codes():
    xml = build_fattura_xml(_invoice())
    def drop_second(root: ET.Element) -> None:
        beni = _path(root, "FatturaElettronicaBody/DatiBeniServizi")
        beni.remove(beni.findall("DatiRiepilogo")[1])
    codes = _codes(_mutate(xml, drop_second))
    assert "00419" in codes and "00443" in codes


def test_dates_are_checked_against_reception_and_against_the_linked_invoice():
    xml = build_fattura_xml(_invoice())
    assert _codes(xml, received_on=date(2026, 11, 30)) == ["00403"]
    late = _invoice(document_type=DocumentType.CREDIT_NOTE,
                    references=[DocumentReference("invoice", "7/2026", date(2026, 11, 1))])
    moved = _mutate(build_fattura_xml(late), _set(
        "FatturaElettronicaBody/DatiGenerali/DatiFattureCollegate/Data", "2026-12-02"))
    assert "00418" in _codes(moved)


def test_fund_controls():
    fund = SocialSecurityFund(kind="TC22", rate=Decimal("4"), amount=Decimal("4"),
                              taxable=Decimal("100"), vat_rate=Decimal("22"))
    xml = build_fattura_xml(_invoice(funds=[fund]))
    assert _codes(xml) == []
    cassa = f"{DOC}/DatiCassaPrevidenziale"
    assert "00414" in _codes(_mutate(xml, _append(cassa, "Natura", "N4")))
    assert "00415" in _codes(_mutate(xml, _append(cassa, "Ritenuta", "SI", before="AliquotaIVA")))
    zero = _mutate(xml, _set(f"{cassa}/AliquotaIVA", "0.00"))
    assert "00413" in _codes(zero)


def test_buyer_identifiers_are_checked_for_what_can_be_known():
    consumer = _invoice(buyer=Party(name="Mario Rossi", tax_code="RSSMRA80A01H501U",
                                    address=Address("Via Verdi 9", "00100", "Roma", "RM")))
    xml = build_fattura_xml(consumer)
    assert _codes(xml) == []
    wrong = _mutate(xml, _set(
        f"{HEADER}/CessionarioCommittente/DatiAnagrafici/CodiceFiscale", "RSSMRA80A01H501X"))
    assert _codes(wrong) == ["00306"]


def test_the_registry_stands_in_for_what_only_the_tax_registry_knows():
    xml = build_fattura_xml(_invoice())
    registry = SdiRegistry(unknown_recipient_codes={"ABCDEFG"})
    assert _codes(xml, registry=registry) == ["00311"]
    registry = SdiRegistry(inactive_recipient_codes={"ABCDEFG"})
    assert _codes(xml, registry=registry) == ["00312"]
    registry = SdiRegistry(unknown_tax_ids={"09876543217"})
    assert _codes(xml, registry=registry) == ["00305"]
    registry = SdiRegistry(unknown_tax_ids={"07643520567"})
    assert "00301" in _codes(xml, registry=registry)


def test_file_level_controls():
    xml = build_fattura_xml(_invoice())
    assert _codes(xml, filename="fattura.xml") == ["00001"]
    assert _codes(xml, filename=FILENAME, max_size=100) == ["00003"]
    assert _codes(b"<FatturaElettronica><non chiuso>") == ["00200"]
    assert _codes(b"<Altro/>") == ["00200"]
    # The package no longer writes an SdI box as recipient (validate() refuses it
    # with 00330), so the file the mock has to catch is written by hand.
    pec = _invoice(buyer=Party(name="Cliente Spa", vat_number="09876543217",
                               pec="clienti@pec.cliente.it",
                               address=Address("Via Verdi 9", "00100", "Roma", "RM")))
    sdi_box = _mutate(build_fattura_xml(pec), _set(
        f"{HEADER}/DatiTrasmissione/PECDestinatario", "sdi01@pec.fatturapa.it"))
    assert _codes(sdi_box) == ["00330"]


def test_duplicates_need_memory_and_the_registry_is_it():
    xml = build_fattura_xml(_invoice())
    registry = SdiRegistry()
    assert _codes(xml, filename=FILENAME, registry=registry) == []
    # Lo stesso file: nome già usato e fattura già vista.
    assert _codes(xml, filename=FILENAME, registry=registry) == ["00002", "00404"]
    # Un altro nome, la stessa fattura.
    assert _codes(xml, filename="IT07643520567_00002.xml", registry=registry) == ["00404"]
    # La nota di credito con lo stesso numero è un altro documento.
    note = _invoice(document_type=DocumentType.CREDIT_NOTE,
                    references=[DocumentReference("invoice", "7/2026", date(2026, 11, 1))])
    assert _codes(build_fattura_xml(note), filename="IT07643520567_00003.xml",
                  registry=registry) == []


@pytest.mark.parametrize("broken", [b"non-xml", None])
def test_a_discarded_invoice_keeps_its_number_and_loses_its_file_name(broken):
    """Si rimanda «con lo stesso numero di fattura, ma rinominando il file» (FAQ di
    fatturapa.gov.it, «Errori frequenti», codice 00002, letta il 2026-12-26)."""
    xml = build_fattura_xml(_invoice())
    broken = broken or _mutate(xml, _set(f"{LINE}/PrezzoTotale", "99.00"))
    registry = SdiRegistry()
    assert _codes(broken, filename=FILENAME, registry=registry) in (["00423"], ["00200"])
    assert _codes(xml, filename=FILENAME, registry=registry) == ["00002"]
    assert _codes(xml, filename="IT07643520567_00002.xml", registry=registry) == []


def test_looking_at_a_file_does_not_use_up_its_name():
    xml = build_fattura_xml(_invoice())
    registry = SdiRegistry()
    for _ in range(2):
        looked = check_sdi_file(xml, filename=FILENAME, registry=registry, received_on=RECEIVED, record=False)
        assert looked.findings == []
    assert not registry.filenames and not registry.documents


def test_a_batch_with_the_same_number_twice():
    xml = build_fattura_xml(_invoice())
    def duplicate_body(root: ET.Element) -> None:
        body = _path(root, "FatturaElettronicaBody")
        root.append(ET.fromstring(ET.tostring(body)))
    assert _codes(_mutate(xml, duplicate_body)) == ["00409"]


def test_the_simplified_cap():
    invoice = _invoice(document_type=DocumentType.SIMPLIFIED_INVOICE,
                       buyer=Party(tax_code="RSSMRA80A01H501U"),
                       lines=[LineItem("Cena", Decimal("1"), Decimal("300"), Decimal("10"))])
    xml = build_fattura_xml(invoice)
    assert _codes(xml) == []
    over = _mutate(xml, _set("FatturaElettronicaBody/DatiBeniServizi/Importo", "400.01"))
    assert _codes(over) == ["00460"]
    forfettario = _mutate(over, _set(f"{HEADER}/CedentePrestatore/RegimeFiscale", "RF19"))
    assert _codes(forfettario) == []


def test_a_consumer_without_a_channel_and_a_foreign_buyer_have_no_delivery():
    consumer = _invoice(buyer=Party(name="Mario Rossi", tax_code="RSSMRA80A01H501U",
                                    address=Address("Via Verdi 9", "00100", "Roma", "RM")))
    assert not check_sdi_file(build_fattura_xml(consumer)).has_delivery_channel
    with_pec = _invoice(buyer=Party(name="Mario Rossi", tax_code="RSSMRA80A01H501U",
                                    pec="mario@pec.example.it",
                                    address=Address("Via Verdi 9", "00100", "Roma", "RM")))
    assert check_sdi_file(build_fattura_xml(with_pec)).has_delivery_channel
    pa = _invoice(transmission_format=TransmissionFormat.PA,
                  buyer=Party(name="Comune di Esempio", tax_code="09876543217", sdi_code="UFABCD",
                              address=Address("Piazza 1", "00100", "Roma", "RM")))
    result = check_sdi_file(build_fattura_xml(pa), received_on=RECEIVED)
    assert result.findings == [] and result.public_administration
    assert result.has_delivery_channel


def test_it_never_raises_on_what_is_not_an_invoice():
    for junk in (b"", b"\x30\x82binary", b"<a><b></a>", b"ciao"):
        result = check_sdi_file(junk)
        assert [f.code for f in result.findings] == ["00200"]
        assert not result.accepted


# ── le ricevute ───────────────────────────────────────────────────────────


def _messages_schema(name: str) -> etree.XMLSchema:
    source = (SCHEMAS / name).read_text(encoding="utf-8-sig")
    source = source.replace(
        "http://www.w3.org/TR/2002/REC-xmldsig-core-20020212/xmldsig-core-schema.xsd",
        (SCHEMAS / "xmldsig-core-schema.xsd").as_uri())
    parser = etree.XMLParser(load_dtd=False, no_network=True, resolve_entities=False)
    return etree.XMLSchema(etree.fromstring(source.encode("utf-8"), parser,
                                            base_url=SCHEMAS.as_uri() + "/"))


MESSAGES = {"b2b": _messages_schema("MessaggiFatturaTypes_v1.0.xsd"),
            "pa": _messages_schema("MessaggiTypes_v1.1.xsd")}
T0 = datetime(2026, 12, 4, 9, 30, tzinfo=UTC)
ERRORS = [Finding("00404", "Fattura duplicata", hint="Non ritrasmettere."),
          Finding("00423", "Prezzo totale di riga non calcolato secondo le regole")]

RECEIPTS = [
    ("b2b", "RC", NotificationType.DELIVERED, True),
    ("b2b", "NS", NotificationType.REJECTED, True),
    ("b2b", "MC", NotificationType.NOT_DELIVERED, True),
    ("b2b", "MT", NotificationType.RECEIPT, True),
    ("pa", "RC", NotificationType.DELIVERED, True),
    ("pa", "NS", NotificationType.REJECTED, True),
    ("pa", "MC", NotificationType.NOT_DELIVERED, True),
    ("pa", "NE", NotificationType.OUTCOME, True),
    ("pa", "NE", NotificationType.OUTCOME, False),
    ("pa", "DT", NotificationType.DEADLINE_PASSED, True),
    ("pa", "AT", NotificationType.NOT_DELIVERED, True),
    ("pa", "MT", NotificationType.RECEIPT, True),
]


@pytest.mark.parametrize(("flow", "kind", "expected", "positive"), RECEIPTS,
                         ids=[f"{r[0]}-{r[1]}{'' if r[3] else '-rifiuto'}" for r in RECEIPTS])
def test_every_receipt_follows_the_official_schema_and_reads_back(flow, kind, expected, positive):
    content = build_fattura_xml(_invoice())
    sdi_id = sdi_identifier(content, FILENAME)
    receipt = build_receipt(
        kind, flow=flow, sdi_id=sdi_id, invoice_filename=FILENAME, content=content,
        received_at=T0, event_at=T0 + timedelta(hours=2), recipient_code="ABCDEFG",
        recipient_name="Cliente Spa", findings=ERRORS, positive=positive,
        document=("12/2026", 2026))

    schema = MESSAGES[flow]
    if not schema.validate(etree.fromstring(receipt.content)):
        errors = "\n".join(f"  riga {e.line}: {e.message}" for e in schema.error_log)
        pytest.fail(f"Ricevuta {kind} ({flow}) non conforme allo schema:\n{errors}")

    assert receipt.name == f"IT07643520567_00001_{kind}_001.xml"
    assert receipt.kind == kind and receipt.mime == "application/xml"
    read = parse_sdi_receipt(receipt.content)
    assert read.kind == kind and read.type is expected
    assert read.sdi_id == sdi_id
    assert read.positive is positive
    if kind != "NE":
        assert read.filename == FILENAME
    if kind == "NS":
        assert [e.code for e in read.errors] == ["00404", "00423"]
        assert read.errors[0].description == "Fattura duplicata"
    else:
        assert read.errors == []
    if kind == "RC":
        # La consegna, non la ricezione: T1, non T0.
        assert read.at == T0 + timedelta(hours=2)
        assert read.received_at == T0
    if kind not in ("NS", "NE"):
        assert read.note is not None and MOCK_NOTE in (read.note, MOCK_NOTE)


def test_receipts_say_they_are_simulated_in_two_places():
    content = build_fattura_xml(_invoice())
    receipt = build_receipt("RC", flow="b2b", sdi_id=sdi_identifier(content, FILENAME),
                            invoice_filename=FILENAME, content=content, received_at=T0)
    text = receipt.text()
    assert MOCK_NOTE in text
    assert 'Id="MOCK-NON-VALIDA"' in text


def test_the_identifier_is_stable_and_recognisable():
    content = build_fattura_xml(_invoice())
    first = sdi_identifier(content, FILENAME)
    assert first == sdi_identifier(content, FILENAME)
    assert first != sdi_identifier(content, "IT07643520567_00002.xml")
    assert len(first) == 12 and first.isdigit() and first.startswith("9")


def test_receipt_file_names():
    assert receipt_filename("IT01234567890_00001.xml", "NS", 2) == "IT01234567890_00001_NS_002.xml"
    assert receipt_filename("IT01234567890_00001.xml.p7m", "RC") == \
        "IT01234567890_00001_RC_001.xml"


def test_a_receipt_of_the_wrong_flow_is_refused():
    content = build_fattura_xml(_invoice())
    with pytest.raises(ValueError, match="non prevista"):
        build_receipt("DT", flow="b2b", sdi_id="900000000001", invoice_filename=FILENAME,
                      content=content, received_at=T0)
