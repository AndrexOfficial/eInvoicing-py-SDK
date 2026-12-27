"""Più thread insieme, e altre librerie nello stesso processo.

Un backend rende documenti in un pool di thread, accanto a librerie che usano
lo stesso ``xml.etree`` e lo stesso ReportLab. Qui si controlla che:

* la stessa fattura dia gli stessi byte in qualunque thread. Fino alla 0.12.1
  una fattura UBL e una nota di credito rese insieme si toglievano il prefisso a
  vicenda: metà dei file usciva con ``ns0:Invoice`` o con un ``KeyError``;
* rendere un documento non cambi la mappa globale dei prefissi, che è di tutto
  il processo: un foglio di calcolo scritto dopo una fattura cambiava prefissi;
* due aziende con un font dallo stesso nome di file abbiano ognuna il suo.
"""
from __future__ import annotations

import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

import einvoice
from einvoice import Address, DocumentReference, DocumentType, Invoice, LineItem, Party
from einvoice.formats import get_renderer
from einvoice.formats.facturae import build_facturae_xml
from einvoice.formats.ksef import KsefDetails, build_ksef_xml
from einvoice.verifactu import build_submission, soap_envelope
from test_facturae import MATRIX as FACTURAE
from test_ksef_schema import CASES as KSEF
from test_verifactu import _record

DAY = date(2026, 12, 26)
WHEN = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)


def _party(name: str, vat: str) -> Party:
    return Party(name=name, vat_number=vat, country_code="IT", sdi_code="ABCDEFG",
                 address=Address("Via Roma 1", "10100", "Torino", "TO"))


def _invoice(kind: DocumentType = DocumentType.INVOICE, lines: int = 3) -> Invoice:
    corrected = [DocumentReference(kind="invoice", doc_id="2026/1", date=date(2026, 12, 1))]
    return Invoice(
        number="2026/7", date=DAY, document_type=kind,
        seller=_party("Rossi SRL", "12345670017"), buyer=_party("Bianchi SRL", "00743110157"),
        references=corrected if kind is DocumentType.CREDIT_NOTE else [],
        lines=[LineItem(f"Articolo {i}", Decimal("2"), Decimal("10.50"), Decimal("22"))
               for i in range(lines)])


def _simplified() -> bytes:
    invoice = _invoice(lines=1)
    invoice.document_type = DocumentType.SIMPLIFIED_INVOICE
    return get_renderer("fatturapa").render(invoice).content


def _facturae() -> bytes:
    return build_facturae_xml(*FACTURAE["face"]())


def _ksef() -> bytes:
    build, details = KSEF["vendita ordinaria"]
    return build_ksef_xml(build(), details=KsefDetails(created_at=WHEN, **details))


def _verifactu() -> bytes:
    return build_submission([_record()], taxpayer_name="Restaurante El Sol SL",
                            taxpayer_nif="89890001K")


#: Ogni scrittore di XML del pacchetto, UBL con le sue due radici.
WRITERS: dict[str, Callable[[], bytes]] = {
    "ubl": lambda: get_renderer("ubl").render(_invoice()).content,
    "ubl credit note": lambda: get_renderer("ubl").render(
        _invoice(DocumentType.CREDIT_NOTE)).content,
    "cii": lambda: get_renderer("cii").render(_invoice(DocumentType.CREDIT_NOTE)).content,
    "fatturapa": lambda: get_renderer("fatturapa").render(_invoice()).content,
    "simplified": _simplified,
    "facturae": _facturae,
    "ksef": _ksef,
    "verifactu": _verifactu,
    "soap": lambda: soap_envelope(_verifactu()),
}


@contextmanager
def _frequent_switches() -> Iterator[None]:
    """Thread che si alternano di continuo: la gara che in produzione capita
    una volta al giorno qui capita a ogni documento."""
    before = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        yield
    finally:
        sys.setswitchinterval(before)


def _together(tasks: list[Callable[[], object]], rounds: int) -> list[str]:
    """Esegue ogni compito nel suo thread, partendo insieme; torna gli errori."""
    problems: list[str] = []
    start = threading.Barrier(len(tasks))

    def run(task: Callable[[], object]) -> None:
        start.wait()
        for _ in range(rounds):
            try:
                wrong = task()
            except Exception as exc:
                wrong = repr(exc)
            if wrong:
                problems.append(str(wrong))

    threads = [threading.Thread(target=run, args=(task,)) for task in tasks]
    with _frequent_switches():
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    return problems


def test_every_writer_gives_the_same_bytes_in_every_thread():
    expected = {name: write() for name, write in WRITERS.items()}

    def check(name: str) -> str:
        return "" if WRITERS[name]() == expected[name] else f"{name}: byte diversi"

    tasks = [lambda name=name: check(name) for name in WRITERS]
    assert _together(tasks, rounds=40) == []


def test_writing_a_document_leaves_the_prefixes_of_the_process_alone():
    before = dict(ET._namespace_map)
    for name, write in WRITERS.items():
        write()
        assert dict(ET._namespace_map) == before, name


def test_importing_the_package_registers_no_prefix():
    code = ("import xml.etree.ElementTree as ET; before = dict(ET._namespace_map); "
            "import einvoice, einvoice.formats, einvoice.verifactu, einvoice.parsing; "
            "assert dict(ET._namespace_map) == before, set(ET._namespace_map.items()) - set(before.items())")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False,
                          env={"PYTHONPATH": str(Path(einvoice.__file__).parents[1])})
    assert done.returncode == 0, done.stderr


def test_a_prefix_taken_by_another_library_does_not_change_our_files():
    """``p`` è anche il prefisso delle presentazioni, ``""`` quello di molti
    fogli di calcolo: chi li registra per sé non deve cambiare una fattura."""
    expected = {name: write() for name, write in WRITERS.items()}
    saved = dict(ET._namespace_map)
    try:
        for prefix in ("", "p", "ps", "cbc", "cac", "ram", "rsm", "udt", "qdt", "fe", "sum",
                       "sum1", "soapenv"):
            ET.register_namespace(prefix, f"urn:altra-libreria:{prefix or 'predefinito'}")
        assert {name: write() for name, write in WRITERS.items()} == expected
    finally:
        ET._namespace_map.clear()
        ET._namespace_map.update(saved)


# ── i font dei PDF ─────────────────────────────────────────────────────────


def _bundled_font(name: str) -> bytes:
    """Un TrueType che ReportLab porta con sé."""
    reportlab = pytest.importorskip("reportlab")
    return (Path(reportlab.__file__).parent / "fonts" / name).read_bytes()


def test_two_fonts_with_the_same_file_name_stay_apart(tmp_path):
    """Ogni azienda carica il suo ``font.ttf``: la seconda stampava con quello
    della prima."""
    from einvoice.pdf import PdfBranding, invoice_pdf

    for owner, source in (("a", "Vera.ttf"), ("b", "VeraIt.ttf")):
        (tmp_path / owner).mkdir()
        (tmp_path / owner / "font.ttf").write_bytes(_bundled_font(source))
    first, second = (invoice_pdf(_invoice(), branding=PdfBranding(
        font_path=tmp_path / owner / "font.ttf")) for owner in ("a", "b"))
    assert b"BitstreamVeraSans-Roman" in first
    assert b"BitstreamVeraSans-Oblique" in second


def test_pdfs_with_their_own_font_print_in_every_thread(tmp_path):
    from einvoice.pdf import PdfBranding, invoice_pdf

    paths = []
    for number in range(6):
        path = tmp_path / f"font-{number}.ttf"
        path.write_bytes(_bundled_font("Vera.ttf"))
        paths.append(path)

    def draw(path: Path) -> str:
        pdf = invoice_pdf(_invoice(), branding=PdfBranding(font_path=path))
        return "" if pdf.startswith(b"%PDF") and pdf.rstrip().endswith(b"%%EOF") else "PDF troncato"

    # Tre thread per font: la prima stampa registra il font mentre le altre lo cercano.
    tasks = [lambda path=path: draw(path) for path in paths for _ in range(3)]
    assert _together(tasks, rounds=3) == []
