"""Dati del cliente dentro ciò che si produce: caratteri che l'XML non ammette,
comandi della stampante in una descrizione, percorsi in un nome di file."""
from __future__ import annotations

import copy
import dataclasses
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from enum import Enum

import pytest

from einvoice import LineItem, sdi_filename
from einvoice.deposits import Deposit, deposit_lines, refund_deposit
from einvoice.errors import EInvoiceError, ValidationError
from einvoice.formats import get_renderer
from einvoice.formats.facturae import build_facturae_xml
from einvoice.formats.ksef import build_ksef_xml
from einvoice.models import AllowanceCharge, Attachment
from einvoice.pos import PosPaymentMethod
from einvoice.receipt import CommercialDocument, ReceiptPayment, print_receipt, receipt_lines
from einvoice.verifactu import build_submission, soap_envelope
from test_facturae import MATRIX as FACTURAE
from test_ksef_schema import CASES as KSEF
from test_serde import _rich_invoice
from test_verifactu import _record

#: Vietati da XML 1.0 (2.2): controlli, un surrogato da solo, U+FFFE.
FORBIDDEN = "\x0b\x00\x1b\ud800\ufffe"
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _texts(node, path=()) -> Iterator[tuple]:
    """Il percorso di ogni testo libero dentro un modello."""
    if isinstance(node, str) and not isinstance(node, Enum):
        yield path
    elif dataclasses.is_dataclass(node):
        for field in dataclasses.fields(node):
            yield from _texts(getattr(node, field.name), (*path, field.name))
    elif isinstance(node, (list, tuple)):
        for index, child in enumerate(node):
            yield from _texts(child, (*path, index))


def _dirty(model, path):
    """Una copia con i caratteri vietati nel testo a ``path``."""
    model = copy.deepcopy(model)
    node = model
    for step in path[:-1]:
        node = node[step] if isinstance(step, int) else getattr(node, step)
    last = path[-1]
    value = node[last] if isinstance(last, int) else getattr(node, last)
    if isinstance(node, list):
        node[last] = value[:2] + FORBIDDEN + value[2:]
    else:
        object.__setattr__(node, last, value[:2] + FORBIDDEN + value[2:])
    return model


def _check_every_text(models, render) -> int:
    written = 0
    for path in _texts(models):
        try:
            xml = render(*_dirty(models, path))
        except EInvoiceError:
            continue        # un codice controllato: rifiutarlo va bene
        ET.fromstring(xml)
        written += 1
    return written


@pytest.mark.parametrize("standard", ["fatturapa", "ubl", "cii"])
def test_no_text_makes_an_unreadable_file(standard):
    renderer = get_renderer(standard)
    assert _check_every_text((_rich_invoice(),), lambda i: renderer.render(i).content) > 20


def test_no_text_makes_an_unreadable_ksef_file():
    build, details = KSEF["vendita ordinaria"]
    assert _check_every_text((build(),), lambda i: build_ksef_xml(i, **details)) > 5


def test_no_text_makes_an_unreadable_facturae_file():
    assert _check_every_text(FACTURAE["face"](), build_facturae_xml) > 10


def test_no_text_makes_an_unreadable_verifactu_submission():
    """Un carattere di controllo nella descrizione usciva com'era: AEAT non
    leggeva il file e ``soap_envelope`` si fermava su un ``ParseError``."""
    for change in ({"description": f"Comida{FORBIDDEN} de empresa"},
                   {"issuer_name": f"Sol{FORBIDDEN} SL"}, {"number": f"A{FORBIDDEN}1"}):
        try:
            xml = build_submission([_record(**change)], taxpayer_name=f"Sol{FORBIDDEN} SL",
                                   taxpayer_nif="89890001K")
        except EInvoiceError:
            continue
        ET.fromstring(xml)
        ET.fromstring(soap_envelope(xml))


# ── la stampante ───────────────────────────────────────────────────────────


def _receipt(**changes) -> CommercialDocument:
    evil = "\x1bp\x00\x19\xfa"      # ESC p: apre il cassetto
    fields = {
        "number": f"1\r\n{evil}", "date": date(2026, 12, 26), "merchant": f"Bar\n{evil}",
        "merchant_details": [f"Via Roma 1{evil}"], "footer": [f"Grazie\x1dV\x00{evil}"],
        "customer_tax_id": f"RSSMRA80A01F205X{evil}", "rt_serial": f"99MEY{evil}",
        "lottery_code": f"ABCD{evil}", "currency": "EUR",
        "lines": [LineItem.from_gross(f"Caffè{evil}", 2, "1.10", 10)],
        "payments": [ReceiptPayment(PosPaymentMethod.CARD, Decimal("2.20"))]}
    return CommercialDocument(**{**fields, **changes})


def test_a_description_does_not_drive_the_printer():
    """Un articolo chiamato ``ESC p`` apriva il cassetto a ogni stampa."""
    for line in receipt_lines(_receipt()):
        assert not _CONTROL.search(line), line
        assert len(line) <= 42

    class Printer:
        sent = ""

        def text(self, value: str) -> None:
            self.sent += value

        def cut(self) -> None: ...

    printer = Printer()
    print_receipt(_receipt(), printer)
    assert not _CONTROL.search(printer.sent.replace("\n", ""))
    assert "Caffè" in printer.sent


def test_the_receipt_of_a_deposit_does_not_drive_the_printer():
    evil = "\x1bp\x00\x19\xfa"
    deposit = Deposit(f"C1{evil}", date(2026, 12, 26), Decimal("50"), "confirmatory",
                      payer=f"Cliente{evil}", refers_to=f"Tavolo 4{evil}", merchant=f"Bar{evil}",
                      merchant_details=[f"Via Roma 1{evil}"])
    refund = refund_deposit(deposit, number=f"R1{evil}", date=date(2026, 12, 27))
    for record in (deposit, refund):
        printed = deposit_lines(record)
        assert not [line for line in printed if _CONTROL.search(line)]
        assert any("50,00" in line for line in printed)


# ── i nomi di file ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(("country", "code"), [
    ("../../IT", "01234567897"), ("IT", "x/../../y"), ("IT", "..\\y"), ("IT", ""), ("IT", None),
    ("I", "01234567897"), ("ITA", "01234567897"), ("IT", "0" * 29), ("IT", "0123 4567"),
])
def test_an_sdi_name_is_not_a_path(country, code):
    for error in (ValidationError, ValueError):
        with pytest.raises(error):
            sdi_filename(country, code, 1)


@pytest.mark.parametrize(("received", "safe"), [
    ("../../etc/cron.d/x", "x"), ("C:\\Users\\a\\fattura.pdf", "fattura.pdf"),
    ("/etc/passwd", "passwd"), ("fattura.pdf", "fattura.pdf"), ("Società 2026.pdf", "Società 2026.pdf"),
    ("a\x00b\r\n.pdf", "ab.pdf"), ("..", "allegato"), ("", "allegato"), ("...", "allegato"),
    (".htaccess", "htaccess"), ("nota.pdf. ", "nota.pdf"), ("a:b|c?.pdf", "a_b_c_.pdf"),
    ("CON", "_CON"), ("nul.txt", "_nul.txt"), ("x" * 400 + ".pdf", "x" * 196 + ".pdf"),
])
def test_an_attachment_has_a_name_that_can_be_saved(received, safe):
    """``filename`` resta quello scritto nella fattura: chi salva usa ``safe_filename``."""
    attachment = Attachment(received, b"")
    assert attachment.filename == received
    assert attachment.safe_filename == safe


# ── lo sconto sullo scontrino ──────────────────────────────────────────────


def _discounted(**changes) -> CommercialDocument:
    line = LineItem.from_gross("Caffè", 10, "1.22", 22)
    line.discounts = [AllowanceCharge(Decimal("2.00"), percent=Decimal("20"))]
    return CommercialDocument(number="1", date=date(2026, 12, 26), lines=[line], **changes)


def test_a_line_discount_lowers_the_receipt():
    """Lo scontrino faceva pagare 12,20 ciò che la fattura metteva a 9,76, e i
    corrispettivi del giorno portavano l'IVA sul prezzo pieno."""
    receipt = _discounted()
    assert receipt.total() == Decimal("9.76") == receipt.as_invoice_lines().total_document()
    [summary] = receipt.vat_summary()
    assert (summary.taxable, summary.tax) == (Decimal("8.00"), Decimal("1.76"))


def test_the_printed_rows_add_up_to_the_total():
    rows = receipt_lines(_discounted(), 32)
    first = next(i for i, row in enumerate(rows) if row.startswith("Caffè"))
    assert rows[first:first + 3] == [
        "Caffè                      12,20", "  10 x 1,22", "  Sconto 20%               -2,44"]
    assert any(row.endswith("9,76 EUR") for row in rows)


def test_a_surcharge_and_two_discounts_are_printed_too():
    receipt = _discounted()
    receipt.lines[0].discounts = [AllowanceCharge(Decimal("1.00"), is_charge=True, reason="Servizio")]
    assert receipt.total() == Decimal("13.42")
    assert "  Maggiorazione             1,22" in receipt_lines(receipt, 32)
    receipt.lines[0].discounts = [AllowanceCharge(Decimal("5.00"), percent=Decimal("50")),
                                  AllowanceCharge(Decimal("0.50"), percent=Decimal("10"))]
    assert receipt.total() == Decimal("5.49")
    assert "  Sconto 50+10%            -6,71" in receipt_lines(receipt, 32)


def test_a_returned_part_carries_its_share_of_the_discount():
    back = _discounted().return_document(number="2", date=date(2026, 12, 27), lines={0: 5})
    assert back.total() == Decimal("4.88")
