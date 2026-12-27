"""I messaggi d'errore e i rilievi non ripetono i dati delle persone.

Un'eccezione finisce nei log, in uno strumento che raccoglie gli errori, nella
schermata di un operatore: un codice fiscale o la descrizione di una prestazione
sanitaria copiati nel messaggio escono dal gestionale senza che nessuno lo abbia
deciso. Il messaggio dice il campo e la riga, che bastano a trovare il dato.
"""
from __future__ import annotations

import ast
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

import einvoice
from einvoice import (
    Address,
    Attachment,
    BankAccount,
    DeliveryLine,
    DeliveryNote,
    Invoice,
    LineItem,
    Party,
    Payment,
    PaymentMeans,
    ProductCategory,
    VatNature,
    get_renderer,
    invoice_from_json,
)
from einvoice.bills import SplitPart, split_bill
from einvoice.errors import EInvoiceError
from einvoice.formats.facturae import build_facturae_xml
from einvoice.integrations import integration_for
from einvoice.intent import IntentDeclaration, attach_intent
from einvoice.models import AllowanceCharge
from einvoice.pos import PosPaymentMethod
from einvoice.receipt import CommercialDocument, ReceiptPayment
from einvoice.verifactu import recipient_for
from einvoice.verifactu.qr import qr_url
from einvoice.verifactu.records import Counterparty, InvoiceId
from einvoice.vouchers import Voucher, VoucherKind, redeem_voucher

# ── la guardia sul sorgente ────────────────────────────────────────────────

SOURCE = Path(einvoice.__file__).parent

#: Attributi e nomi che portano un dato di una persona, o un segreto.
PRIVATE = frozenset({
    "description", "vat_number", "tax_code", "normalized_vat", "tax_company_id",
    "customer_tax_id", "issuer_nif", "nif", "cf", "email", "pec", "phone", "iban", "bic",
    "registration_number", "street", "postcode", "city", "first_name", "last_name",
    "display_name", "holder", "lottery_code", "exemption_reason", "causale", "text",
    "filename", "password", "api_key", "token", "secret",
})
_FINDINGS = {"Advisory", "SdiRuleHit", "warn", "warning", "error", "info", "debug",
             "exception", "critical"}
_LISTS = {"warnings", "problems", "findings", "issues", "blockers"}
_LABELS = {"where", "message", "detail"}
#: Il nome di un file che porta fuori dalla cartella si mostra, perché è il difetto; un
#: argomento della riga di comando torna a chi l'ha appena scritto.
_ALLOWED = {"transport/base.py": {"text"}, "simulator/cli.py": {"text"}}


def _name(node: ast.expr) -> str:
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")


def _messages(tree: ast.Module) -> Iterator[ast.AST]:
    """I pezzi di sorgente dove si scrive un messaggio per qualcuno."""
    for function in ast.walk(tree):
        collects = isinstance(function, ast.FunctionDef) and "advisor" in function.name
        for node in ast.walk(function) if collects else ():
            if isinstance(node, ast.Call) and _name(node.func) == "append":
                yield node
    for node in ast.walk(tree):
        found = isinstance(node, ast.Raise)
        if isinstance(node, ast.Call):
            on_a_list = (isinstance(node.func, ast.Attribute) and node.func.attr == "append"
                         and _name(node.func.value) in _LISTS)
            found = on_a_list or _name(node.func) in _FINDINGS
        elif isinstance(node, ast.Assign):
            found = any(_name(t) in _LABELS for t in node.targets)
        if found:
            yield node


def _leaks(path: Path) -> set[str]:
    out, module = set(), str(path.relative_to(SOURCE))
    for message in _messages(ast.parse(path.read_text(encoding="utf-8"))):
        for part in ast.walk(message):
            if not isinstance(part, ast.FormattedValue):
                continue
            shown = part.value
            if isinstance(shown, ast.Call) and _name(shown.func) == "len":
                continue
            names = {_name(n) for n in ast.walk(shown) if isinstance(n, ast.expr)}
            for name in names & PRIVATE - _ALLOWED.get(module, set()):
                out.add(f"{module}:{part.lineno}: {name}")
    return out


@pytest.mark.parametrize("path", sorted(SOURCE.rglob("*.py")),
                         ids=lambda p: str(p.relative_to(SOURCE)))
def test_no_message_is_built_with_the_data_of_a_person(path: Path):
    assert not _leaks(path)


# ── la prova con i dati veri ───────────────────────────────────────────────

#: Ogni campo porta un valore che si riconosce ovunque ricompaia.
CANARIES = ("Zanoni", "Perpetua", "Vicolo Segreto", "Borgo Celato", "perpetua@", "riservata.example",
            "ZNNPPT", "3331234567", "biopsia", "04172", "59015", "BOFIIE", "91004", "0987654")

SELLER = Party(
    name="Studio Zanoni", country_code="IT", vat_number="12345678903",
    address=Address("Vicolo Segreto 4", "91004", "Borgo Celato", "MI"),
    email="studio@riservata.example", phone="3331234567", registration_number="MI-0987654")
BUYER = Party(
    first_name="Perpetua", last_name="Zanoni", country_code="IT", tax_code="ZNNPPT80A41F205B",
    address=Address("Vicolo Segreto 9", "91004", "Borgo Celato", "MI"),
    email="perpetua@riservata.example", phone="3331234567")
LINE = LineItem("Esame della biopsia", Decimal("1"), Decimal("100"), vat_rate=Decimal("22"))


def _invoice(seller: Party = SELLER, buyer: Party = BUYER, line: LineItem = LINE,
             **fields) -> Invoice:
    return Invoice(number="7", date=fields.pop("date", date(2026, 12, 20)), seller=seller,
                   buyer=buyer, lines=[line], **fields)


def _bad_account(**fields) -> list[Payment]:
    account = BankAccount(iban="IE12BOFI90001104172", bic="BOFIIE2D", holder="Perpetua Zanoni")
    return [Payment(PaymentMeans.BANK_TRANSFER, Decimal("122"),
                    account=replace(account, **fields))]


def _party(country: str, vat: str, **fields) -> Party:
    return replace(SELLER, country_code=country, vat_number=vat, registration_number=None,
                   address=Address("Vicolo Segreto 4", "91004", "Borgo Celato", "MI", country),
                   **fields)


def _render(standard: str, invoice: Invoice) -> bytes:
    return get_renderer(standard).render(invoice)


_POLISH = _party("PL", "5260250274")
POLISH_LINE = replace(LINE, vat_rate=Decimal("23"))
_SPANISH = _party("ES", "A28015865")
_SWISS = _party("CH", "CHE109322551")
TODAY = date(2026, 12, 20)
VOUCHER = Voucher(code="ZNNPPT-0987654", kind=VoucherKind.MULTI_PURPOSE,
                  face_value=Decimal("50"), issued_on=TODAY)


def _receipt() -> CommercialDocument:
    return CommercialDocument(number="1", date=TODAY, lines=[LINE],
                              payments=[ReceiptPayment(PosPaymentMethod.CASH, Decimal("122"))])


#: Che cosa il messaggio deve nominare, e che cosa lo provoca.
CASES: dict[str, tuple[str, Callable[[], object]]] = {
    "partita IVA del cedente": ("P.IVA non valida", lambda: _invoice(
        replace(SELLER, vat_number="04172000000")).validate()),
    "CAP": ("CAP", lambda: _invoice(buyer=replace(
        BUYER, address=replace(BUYER.address, postcode="91004X"))).validate()),
    "riga senza natura": ("Riga 1", lambda: _invoice(
        line=replace(LINE, vat_rate=Decimal("0"))).validate()),
    "natura con aliquota": ("Riga 1", lambda: _invoice(
        line=replace(LINE, nature=VatNature.EXEMPT)).validate()),
    "aliquota decimale": ("Riga 1", lambda: _invoice(
        line=replace(LINE, vat_rate=Decimal("0.22"))).validate()),
    "PEC di SdI": ("PECDestinatario", lambda: _invoice(
        buyer=replace(BUYER, pec="perpetua@pec.fatturapa.it")).validate()),
    "codice fiscale": ("codice fiscale", lambda: _render("fatturapa", _invoice(
        buyer=replace(BUYER, tax_code="ZNNPPT80A")))),
    "provincia": ("provincia", lambda: _render("fatturapa", _invoice(
        buyer=replace(BUYER, address=replace(BUYER.address, province="Borgo Celato"))))),
    "REA": ("REA", lambda: _render("fatturapa", _invoice(
        replace(SELLER, registration_number="REA 0987654")))),
    "email": ("email", lambda: _render("fatturapa", _invoice(
        replace(SELLER, email="perpetua(at)riservata.example")))),
    "IBAN": ("IBAN", lambda: _render("fatturapa", _invoice(
        payments=_bad_account(iban="IE12")))),
    "BIC": ("BIC", lambda: _render("fatturapa", _invoice(
        payments=_bad_account(bic="BOFIIE")))),
    "sconto a quantità zero": ("Riga 1", lambda: _render("fatturapa", _invoice(line=replace(
        LINE, quantity=Decimal("0"), discounts=[AllowanceCharge(Decimal("1"))])))),
    "alfabeto": ("cirillico", lambda: _render("fatturapa", _invoice(
        buyer=replace(BUYER, first_name="Перпетуя", last_name="Дзанони")))),
    "natura fuori dall'Italia": ("Riga 1", lambda: _invoice(_SWISS, line=replace(
        LINE, vat_rate=Decimal("0"), nature=VatNature.EXEMPT)).validate()),
    "NIP del venditore": ("NIP", lambda: _render("ksef", _invoice(currency="PLN"))),
    "NIP dell'acquirente": ("NIP dell'acquirente", lambda: _render("ksef", _invoice(
        _POLISH, _party("PL", "PL04172"), POLISH_LINE, currency="PLN"))),
    "email polacca": ("email", lambda: _render("ksef", _invoice(
        replace(_POLISH, email="riservata.example"), line=POLISH_LINE, currency="PLN"))),
    "aliquota polacca": ("Riga 1", lambda: _render("ksef", _invoice(
        _POLISH, line=replace(LINE, vat_rate=Decimal("21")), currency="PLN"))),
    "natura polacca": ("Riga 1", lambda: _render("ksef", _invoice(
        _POLISH, line=replace(LINE, vat_rate=Decimal("0"), nature=VatNature.EXCLUDED),
        currency="PLN"))),
    "conto polacco": ("conto", lambda: _render("ksef", _invoice(
        _POLISH, line=POLISH_LINE, currency="PLN", payments=_bad_account(iban="IE12")))),
    "BIC polacco": ("BIC", lambda: _render("ksef", _invoice(
        _POLISH, line=POLISH_LINE, currency="PLN", payments=_bad_account(bic="BOFIIE")))),
    "CAP spagnolo": ("codice postale", lambda: build_facturae_xml(_invoice(replace(
        _SPANISH, address=replace(_SPANISH.address, postcode="9100"))))),
    "indirizzo lungo": ("indirizzo", lambda: build_facturae_xml(_invoice(replace(
        _SPANISH, address=replace(_SPANISH.address, street="Vicolo Segreto " * 9))))),
    "BIC spagnolo": ("BIC", lambda: build_facturae_xml(_invoice(
        _SPANISH, _SPANISH, payments=_bad_account(bic="BOFIIE")))),
    "allegato spagnolo": ("allegato 1", lambda: build_facturae_xml(_invoice(
        _SPANISH, _SPANISH, attachments=[
            Attachment(filename="biopsia Zanoni.zip", content=b"x", mime="application/zip")]))),
    "conto diviso": ("riga 1", lambda: split_bill(
        _receipt(), [SplitPart(items={0: 1}), SplitPart(items={0: 1})])),
    "reso": ("riga 1", lambda: _receipt().return_document(
        number="2", date=TODAY, lines={0: 2})),
    "integrazione": ("Riga 1", lambda: integration_for(
        _invoice(_party("DE", "DE136695976"), replace(SELLER, name="Perpetua")),
        "TD17", number="2", received_on=TODAY)),
    "dichiarazione d'intento": ("Riga 1", lambda: attach_intent(
        _invoice(), IntentDeclaration("08060120341234567-000001", TODAY), lines=[1])),
    "buono riscattato oltre il valore": ("Buono", lambda: redeem_voucher(VOUCHER, "60")),
    "buono riscattato prima": ("Buono", lambda: redeem_voucher(VOUCHER, on=date(2026, 1, 1))),
    "NIF": ("NIF", lambda: InvoiceId("ZNNPPT80A41", "1", TODAY)),
    "controparte spagnola": ("controparte", lambda: Counterparty("Perpetua Zanoni")),
    "destinatario spagnolo": ("destinatario", lambda: recipient_for(
        replace(_SPANISH, vat_number=None, name="Perpetua Zanoni"))),
    "QR spagnolo": ("NIF", lambda: qr_url("ZNNPPT80A41", "1", TODAY, "10")),
    "JSON, nome che non è un testo": ("seller.name", lambda: invoice_from_json(
        '{"number": "1", "date": "2026-12-20", "lines": [], '
        '"seller": {"name": {"first": "Perpetua", "last": "Zanoni"}}}')),
    "JSON, data che è un nome": ("date", lambda: invoice_from_json(
        '{"number": "1", "date": "Perpetua Zanoni", "lines": [], "seller": {}, "buyer": {}}')),
    "JSON, importo che è un nome": ("unit_price", lambda: invoice_from_json(
        '{"number": "1", "date": "2026-12-20", "seller": {"name": "x"}, "buyer": {"name": "x"}, '
        '"lines": [{"description": "x", "quantity": 1, "unit_price": "Perpetua Zanoni"}]}')),
}


def _spoken(exc: BaseException | None) -> str:
    """Il messaggio e quelli delle eccezioni che un traceback mostra con lui."""
    parts = []
    while exc is not None:
        parts.append(str(exc))
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return "\n".join(parts)


@pytest.mark.parametrize("case", CASES)
def test_the_error_names_the_field_and_not_its_content(case):
    named, provoke = CASES[case]
    with pytest.raises((EInvoiceError, ValueError)) as caught:
        provoke()
    said = _spoken(caught.value)
    assert named in str(caught.value)
    assert not [c for c in (*CANARIES, "Перпетуя", "Дзанони") if c.lower() in said.lower()], said


def test_a_line_without_a_price_is_named_with_what_it_carries():
    """L'eccezione: chi deve scrivere il prezzo riconosce la merce, non il numero di riga."""
    note = DeliveryNote("7", TODAY, SELLER, BUYER, [
        DeliveryLine("Filtro olio", Decimal("1"), unit_price=Decimal("8"), vat_rate=Decimal("22")),
        DeliveryLine("Dischi freno", Decimal("2"))])
    with pytest.raises(EInvoiceError, match="DDT 7, riga 2: Dischi freno") as caught:
        note.to_invoice(number="2", date=TODAY)
    said = _spoken(caught.value)
    assert not [c for c in (*CANARIES, "Filtro olio") if c.lower() in said.lower()], said


def test_the_findings_name_the_line_and_not_what_it_sells():
    line = replace(
        LINE, vat_rate=Decimal("21"), category=ProductCategory.BOOKS,
        discounts=[AllowanceCharge(Decimal("1"), percent=Decimal("50"))])
    foreign = _party("DE", "04172")
    found = _invoice(buyer=foreign, line=line).check()
    assert {"country", "rate_category", "discount_percent"} <= {a.code for a in found}
    said = "\n".join(map(str, found))
    assert "Riga 1" in said
    assert not [c for c in CANARIES if c.lower() in said.lower()], said
