"""File ricevuti che nessun fornitore onesto scriverebbe, e quelli scritti male.

Le entità e le DTD esterne stanno in ``test_security.py``. Qui: codifiche, limiti
di dimensione e di profondità, costi che crescevano col quadrato delle righe,
importi e date che venivano letti come zero o come l'anno 1.

Le prove sui costi hanno un tetto largo (secondi) contro difetti che prendevano
minuti: non misurano la velocità, impediscono che il difetto torni.
"""
from __future__ import annotations

import io
import re
import time
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal, localcontext

import pytest

from einvoice import (
    Address,
    Invoice,
    LineItem,
    Party,
    Payment,
    PaymentMeans,
    _xml,
    build_fattura_xml,
    compare_declared_totals,
    parse_invoice,
    parse_invoices,
)
from einvoice.errors import EInvoiceError, ValidationError
from einvoice.formats import get_renderer
from einvoice.formats.facturae import build_facturae_xml
from einvoice.formats.ksef import build_ksef_xml
from einvoice.money import D, q2
from einvoice.notifications import parse_sdi_receipt
from einvoice.signer import extract_p7m, unwrap_signed_file
from test_facturae import MATRIX as FACTURAE
from test_ksef_schema import CASES as KSEF


def _party(name: str, vat: str) -> Party:
    return Party(name=name, vat_number=vat, country_code="IT", sdi_code="ABCDEFG",
                 address=Address("Via Roma 1", "10100", "Torino", "TO"))


def _invoice(lines: int = 1, **changes) -> Invoice:
    fields = {
        "number": "2026/7", "date": date(2026, 12, 26),
        "seller": _party("Società Però SRL", "12345670017"),
        "buyer": _party("Bianchi SRL", "00743110157"),
        "lines": [LineItem(f"Articolo {i}", Decimal("1"), Decimal("10"), Decimal("22"))
                  for i in range(lines)]}
    return Invoice(**{**fields, **changes})


FATTURA = build_fattura_xml(_invoice()).decode()
LINE = re.search(r"\s*<DettaglioLinee>.*?</DettaglioLinee>", FATTURA, re.DOTALL).group()  # type: ignore[union-attr]
SUMMARY = re.search(r"\s*<DatiRiepilogo>.*?</DatiRiepilogo>", FATTURA, re.DOTALL).group()  # type: ignore[union-attr]

RECEIPT = (
    '<?xml version="1.0" encoding="{encoding}"?>'
    '<types:NotificaScarto xmlns:types="http://www.fatturapa.gov.it/sdi/messaggi/v1.0" versione="1.0">'
    "<IdentificativoSdI>111</IdentificativoSdI><NomeFile>IT01234567890_11111.xml</NomeFile>"
    "<DataOraRicezione>2026-12-26T12:00:00Z</DataOraRicezione>"
    "<ListaErrori>{errors}</ListaErrori></types:NotificaScarto>")


@contextmanager
def _within(seconds: float) -> Iterator[None]:
    start = time.process_time()
    yield
    assert time.process_time() - start < seconds


# ── le codifiche ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("encoding", ["ISO-8859-1", "windows-1252", "UTF-16", "UTF-8"])
def test_text_already_decoded_is_read_as_it_is(encoding):
    """Chi legge il file in modo testo ne passa le lettere, qualunque codifica
    dichiari la prima riga: «Società» diventava «SocietÃ »."""
    text = FATTURA.replace("UTF-8", encoding)
    assert parse_invoice(text).seller.name == "Società Però SRL"


def test_every_reader_takes_decoded_text():
    receipt = RECEIPT.format(encoding="ISO-8859-1", errors=(
        "<Errore><Codice>00100</Codice><Descrizione>Perché no</Descrizione></Errore>"))
    assert parse_sdi_receipt(receipt).errors[0].description == "Perché no"
    facturae = build_facturae_xml(*FACTURAE["face"]()).decode()
    assert parse_invoice(facturae.replace("UTF-8", "ISO-8859-1")) == parse_invoice(facturae)
    ksef = build_ksef_xml(KSEF["vendita ordinaria"][0]()).decode()
    assert parse_invoice(ksef.replace("UTF-8", "ISO-8859-2")) == parse_invoice(ksef)


@pytest.mark.parametrize("encoding", ["inventata-1", "zlib_codec", "UTF-7", "shift_jis"])
def test_an_encoding_nobody_can_read_is_a_validation_error(encoding):
    """``encoding="inventata-1"`` usciva come ``LookupError``."""
    with pytest.raises(ValidationError):
        parse_invoice(FATTURA.replace("UTF-8", encoding).encode())


def test_entities_are_refused_in_utf_16_too():
    """La ricerca di ``<!DOCTYPE`` nei byte non basta dove ogni lettera ne ha due."""
    entity = FATTURA.replace("UTF-8", "UTF-16").replace(
        "?>", '?><!DOCTYPE a [<!ENTITY e "x">]>', 1).encode("utf-16")
    with pytest.raises(ValidationError, match="entità"):
        parse_invoice(entity)


@pytest.mark.parametrize(("data", "hint"), [
    (b"%PDF-1.7 ...", "PDF"),
    (b"PK\x03\x04...", "ZIP"),
])
def test_what_is_not_xml_is_called_by_its_name(data, hint):
    with pytest.raises(ValidationError, match=hint):
        parse_invoice(data)


def _der(tag: int, content: bytes) -> bytes:
    size = len(content)
    length = bytes([size]) if size < 128 else (
        bytes([0x80 | (size.bit_length() + 7) // 8]) + size.to_bytes((size.bit_length() + 7) // 8, "big"))
    return bytes([tag]) + length + content


def _p7m(octets: bytes) -> bytes:
    """Un CAdES minimo intorno a ``octets``, già in DER."""
    signed_data, data = (bytes.fromhex(f"06092a864886f70d01070{n}") for n in (2, 1))
    return _der(0x30, signed_data + _der(0xA0, _der(0x30, _der(2, b"\x01") + _der(0x31, b"") + _der(
        0x30, data + _der(0xA0, octets)) + _der(0x31, b""))))


def test_a_signed_file_and_the_archive_inside_it_say_what_to_do():
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as pack:
        pack.writestr("fattura.xml", FATTURA)
    signed = _p7m(_der(4, archive.getvalue()))
    with pytest.raises(ValidationError, match="extract_p7m"):
        parse_invoice(signed)
    with pytest.raises(ValidationError, match="ZIP"):
        parse_invoice(extract_p7m(signed))


def test_a_signature_cut_into_millions_of_pieces_is_refused():
    """Ogni pezzo di tre byte diventava un oggetto: 6 MB di file, 300 di memoria."""
    pieces = _der(0x24, _der(4, b"x") * 600_000)
    with pytest.raises(ValueError, match="pezzi"):
        extract_p7m(_p7m(pieces))
    assert extract_p7m(_p7m(_der(0x24, _der(4, b"x" * 1000) * 50))) == b"x" * 50_000


# ── i limiti ───────────────────────────────────────────────────────────────


def test_a_document_of_empty_tags_is_refused_before_it_fills_the_memory():
    with _within(5), pytest.raises(ValidationError, match="marcatori"):
        parse_invoice(b"<FatturaElettronica>" + b'<a b=""/>' * 2_000_001 + b"</FatturaElettronica>")


def test_a_document_nested_without_end_is_refused():
    deep = b"<Invoice>" + b"<a>" * 200_000 + b"</a>" * 200_000 + b"</Invoice>"
    with _within(10), pytest.raises(ValidationError, match="annidati"):
        parse_invoice(deep)


def test_the_limits_leave_room_for_the_largest_invoice_of_the_schema():
    """9999 righe, l'ultimo numero che ``NumeroLinea`` può scrivere."""
    xml = build_fattura_xml(_invoice(9999))
    assert xml.count(b"<") < _xml.MAX_TAGS / 5
    assert len(parse_invoice(xml).lines) == 9999


@pytest.mark.parametrize("read", [parse_invoice, parse_invoices, compare_declared_totals])
def test_a_document_is_parsed_once(read, monkeypatch):
    """Riconoscerlo, leggerlo e ricontarlo lo leggevano da capo ogni volta."""
    calls = []
    original = _xml.parse_untrusted
    monkeypatch.setattr(_xml, "parse_untrusted", lambda data: calls.append(1) or original(data))
    for standard in ("fatturapa", "ubl", "cii"):
        calls.clear()
        read(get_renderer(standard).render(_invoice()).content)
        assert len(calls) == 1, standard


# ── i costi ────────────────────────────────────────────────────────────────


def test_errors_nested_in_a_receipt_do_not_stop_the_process():
    nested = "<Errore>" * 90 + "<Codice>1</Codice>" + "</Errore>" * 90
    with _within(10):
        receipt = parse_sdi_receipt(RECEIPT.format(encoding="UTF-8", errors=nested * 3000))
    assert len(receipt.errors) == 3000      # uno per blocco: il codice è figlio di un Errore solo


def test_summaries_and_discounts_do_not_multiply_by_the_lines():
    count = 12_000
    zero = LINE.replace("22.00</AliquotaIVA>", "0.00</AliquotaIVA><Natura>N4</Natura>")
    law = ("<DatiRiepilogo><AliquotaIVA>1.00</AliquotaIVA><Natura>N4</Natura><ImponibileImporto>1.00"
           "</ImponibileImporto><Imposta>0.00</Imposta><RiferimentoNormativo>art. 1"
           "</RiferimentoNormativo></DatiRiepilogo>")
    with _within(4):
        parse_invoice(FATTURA.replace(LINE, zero * count).replace(SUMMARY, law * count))


def test_many_payments_do_not_recompute_the_totals_each_time():
    invoice = _invoice(2000, payments=[
        Payment(PaymentMeans.BANK_TRANSFER, due_date=date(2027, 1, 31)) for _ in range(2000)])
    with _within(6):
        build_fattura_xml(invoice)


def test_a_word_of_a_hundred_thousand_letters_does_not_stop_the_pdf():
    pytest.importorskip("reportlab")
    from einvoice.pdf import PdfBranding, invoice_pdf

    invoice = _invoice(lines=1)
    invoice.lines[0].description = "x" * 100_000
    for layout in ("classic", "modern"):
        with _within(10):
            assert invoice_pdf(invoice, branding=PdfBranding(layout=layout)).startswith(b"%PDF")


# ── importi e date illeggibili ─────────────────────────────────────────────


@pytest.mark.parametrize("amount", ["1.234,56", "dieci", "NaN", "1E+999999999", "Infinity"])
def test_an_amount_that_is_not_a_number_is_not_zero(amount):
    broken = FATTURA.replace("<PrezzoUnitario>10.000000", f"<PrezzoUnitario>{amount}")
    assert broken != FATTURA
    with pytest.raises(ValidationError):
        parse_invoice(broken)


@pytest.mark.parametrize("value", ["1E+15", "-1E+30", "1E-999999", "1E+999999999", "0E-999999"])
def test_an_amount_out_of_scale_is_refused_where_it_enters(value):
    """Con quantità ``1E-999999`` il file UBL era lungo un milione di zeri; con
    ``1E+30`` usciva un ``InvalidOperation`` anche da ``check()``."""
    with pytest.raises(ValidationError, match="scala"):
        LineItem("x", Decimal(value), Decimal("1"), Decimal("22"))


def test_a_message_does_not_repeat_a_number_of_a_million_digits():
    with pytest.raises(ValidationError) as caught:
        D("9" * 1_000_000)
    assert len(str(caught.value)) < 200


def test_check_says_when_the_totals_cannot_be_computed():
    huge = _invoice(lines=1)
    huge.lines[0] = LineItem("x", Decimal("1E+14"), Decimal("1E+14"), Decimal("22"))
    assert [a.code for a in huge.check()] == ["amounts"]
    with pytest.raises(ValidationError):
        build_fattura_xml(huge)


def test_a_thread_with_few_digits_is_told_instead_of_losing_a_cent():
    line = LineItem("x", Decimal("3"), Decimal("12345.67"), Decimal("22"))
    assert line.total == Decimal("37037.01")
    with localcontext() as context:
        context.prec = 6
        with pytest.raises(EInvoiceError, match="contesto decimal"):
            _ = line.total
        with pytest.raises(EInvoiceError):
            q2("1.005")


@pytest.mark.parametrize("rate", ["-22", "100.01", "1000"])
def test_a_rate_no_country_has_is_refused(rate):
    invoice = _invoice()
    invoice.lines[0].vat_rate = Decimal(rate)
    with pytest.raises(ValidationError, match="Riga 1: aliquota"):
        invoice.validate()
    with pytest.raises(ValidationError):
        LineItem.from_gross("x", 1, 10, rate)


@pytest.mark.parametrize("standard", ["fatturapa", "ubl", "cii"])
@pytest.mark.parametrize("value", [datetime(2026, 12, 26, 10, 30),
                                   datetime(2026, 12, 26, 23, 30, tzinfo=UTC), "2026-12-26"])
def test_an_instant_is_not_the_date_of_an_invoice(standard, value):
    """``<Data>2026-12-26T10:30:00</Data>`` è uno scarto 00200."""
    for broken in (_invoice(date=value),
                   _invoice(payments=[Payment(PaymentMeans.CASH, due_date=value)])):
        with pytest.raises(ValidationError, match=r"datetime\.date"):
            get_renderer(standard).render(broken)


@pytest.mark.parametrize(("standard", "field"), [("ksef", "P_1"), ("facturae", "IssueDate")])
def test_a_document_without_its_date_is_not_of_the_year_one(standard, field):
    xml = (build_ksef_xml(KSEF["vendita ordinaria"][0]()) if standard == "ksef"
           else build_facturae_xml(*FACTURAE["face"]())).decode()
    without = re.sub(rf"\s*<{field}>[^<]*</{field}>", "", xml, count=1)
    assert without != xml
    with pytest.raises(ValidationError, match=field):
        parse_invoice(without)


# ── i pagamenti ────────────────────────────────────────────────────────────


def test_each_block_of_payments_keeps_its_condition():
    """Un acconto già versato (TP03) e le rate del saldo (TP01): il file ne
    scriveva uno solo, e la lettura dava a tutti la condizione del primo."""
    invoice = _invoice(payments=[
        Payment(PaymentMeans.CASH, Decimal("2.20"), condition="TP03"),
        Payment(PaymentMeans.BANK_TRANSFER, Decimal("5.00"), date(2027, 1, 31), condition="TP01"),
        Payment(PaymentMeans.BANK_TRANSFER, Decimal("5.00"), date(2027, 2, 28), condition="TP01")])
    xml = build_fattura_xml(invoice)
    assert xml.count(b"<DatiPagamento>") == 2
    assert [p.condition for p in parse_invoice(xml).payments] == ["TP03", "TP01", "TP01"]


@pytest.mark.parametrize("broken", [
    b"", b"0", b"\x30\x80", b"\x30\x05hello", b"non e' una busta", b"<xml/>", b"\x30\x03\x06\x01\x2a",
], ids=["vuoto", "un byte", "senza fine", "oid mancante", "testo", "xml", "altro oid"])
def test_a_broken_envelope_is_the_same_error_as_a_broken_file(broken):
    """Chi intercetta ``ValidationError`` per dire «file non valido» lasciava passare questo."""
    with pytest.raises(ValidationError, match=r"\.p7m") as caught:
        unwrap_signed_file("IT01234567897_00001.xml.p7m", broken)
    assert isinstance(caught.value, ValueError)  # quello che sollevava fino alla 0.12.1
