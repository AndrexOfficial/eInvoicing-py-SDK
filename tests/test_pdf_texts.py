"""Le parole dei PDF, in tutte e due le impaginazioni: come si paga, e che documento è.

Fino alla 0.12.1 una RiBa usciva «Altro (MP12)», un piano a due rate non diceva
quanto scade quando, e ogni fattura si intitolava «FATTURA»: la differita, la
parcella, l'autofattura.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from einvoice import (
    Address,
    BankAccount,
    DocumentType,
    Party,
    Payment,
    PaymentMeans,
    PdfBranding,
    Quote,
    WithholdingTax,
    document_pdf,
)
from einvoice.i18n import LOCALES, translate
from einvoice.pdf import locales_without_font
from test_pdf_branding import BUYER, DAY, MM, SELLER, _invoice, _line, _pages

IBAN = "IT60X0542811101000000123456"
FEBRUARY, MARCH = date(2027, 2, 28), date(2027, 3, 31)

#: Come ogni ``ModalitaPagamento`` si legge in italiano: le parole delle specifiche
#: tecniche dell'Agenzia delle Entrate, abbreviate dove chi paga abbrevia.
MEANS = {
    "MP01": "Contanti", "MP02": "Assegno", "MP03": "Assegno circolare",
    "MP04": "Contanti presso tesoreria", "MP05": "Bonifico", "MP06": "Vaglia cambiario",
    "MP07": "Bollettino bancario", "MP08": "Carta", "MP09": "RID", "MP10": "RID utenze",
    "MP11": "RID veloce", "MP12": "RiBa", "MP13": "MAV", "MP14": "Quietanza erario",
    "MP15": "Giroconto su conti di contabilità speciale", "MP16": "Domiciliazione bancaria",
    "MP17": "Domiciliazione postale", "MP18": "Bollettino di c/c postale",
    "MP19": "SEPA Direct Debit", "MP20": "SEPA Direct Debit CORE", "MP21": "SEPA Direct Debit B2B",
    "MP22": "Trattenuta su somme già riscosse", "MP23": "PagoPA",
}


def _payment_rows(*payments: Payment, **changes: object) -> list[str]:
    branding = PdfBranding(localized_numbers=True)
    pages = _pages(document_pdf(_invoice(payments=list(payments), **changes), branding=branding))
    return [t.text for page in pages for t in page.texts if "(MP" in t.text]


# ── come si paga ───────────────────────────────────────────────────────────


def test_every_means_of_payment_has_its_name():
    assert set(MEANS) == {means.value for means in PaymentMeans}
    for means in PaymentMeans:
        assert _payment_rows(Payment(means)) == [f"Pagamento: {MEANS[means.value]} ({means.value})"]


@pytest.mark.parametrize("locale", sorted(LOCALES))
def test_no_means_of_payment_is_called_other_in_any_language(locale):
    names = {means: translate(f"payment_means.{means.value}", locale) for means in PaymentMeans}
    other = translate("pos_method.other", locale)
    assert all(name.strip() and name != other and not name.startswith("payment_means.")
               for name in names.values())
    # Due codici diversi non hanno lo stesso nome.
    assert len(set(names.values())) == len(names)


def test_every_instalment_says_when_and_how_much():
    rows = _payment_rows(Payment(PaymentMeans.RIBA, Decimal("97.60"), FEBRUARY),
                         Payment(PaymentMeans.RIBA, Decimal("97.60"), MARCH))
    assert rows == ["Pagamento: RiBa (MP12) · Scadenza 28/02/2027 · 97,60 EUR",
                    "Pagamento: RiBa (MP12) · Scadenza 31/03/2027 · 97,60 EUR"]


def test_a_payment_of_the_whole_total_does_not_repeat_it():
    """L'importo è due righe più su, alla voce TOTALE."""
    alone = ["Pagamento: Bonifico (MP05) · Scadenza 28/02/2027"]
    assert _payment_rows(Payment(PaymentMeans.BANK_TRANSFER, None, FEBRUARY)) == alone
    assert _payment_rows(Payment(PaymentMeans.BANK_TRANSFER, Decimal("195.20"), FEBRUARY)) == alone


def test_a_payment_of_a_part_says_which_part():
    assert _payment_rows(Payment(PaymentMeans.CASH, Decimal("50"))) == ["Pagamento: Contanti (MP01) · 50,00 EUR"]
    # Il totale è quello da pagare: 195,20 meno la ritenuta.
    held = WithholdingTax(Decimal("32"), Decimal("20"))
    assert _payment_rows(Payment(PaymentMeans.CASH, Decimal("163.20")), withholdings=[held]) == [
        "Pagamento: Contanti (MP01)"]


def test_a_transfer_carries_the_iban_and_the_bic():
    account = BankAccount("IT60 X054 2811 1010 0000 0123 456", bank_name="Banca Demo", bic="BPPIITRRXXX")
    row, = _payment_rows(Payment(PaymentMeans.BANK_TRANSFER, None, FEBRUARY, account))
    assert row == f"Pagamento: Bonifico (MP05) · Scadenza 28/02/2027 · IBAN {IBAN} · BIC BPPIITRRXXX"


def test_the_means_follow_the_language_and_keep_their_code():
    quote = Quote("P-1", DAY, SELLER, BUYER, [_line()], payments=[Payment(PaymentMeans.RIBA, None, FEBRUARY)])
    for locale, row in (("en", "Payment: RiBa (MP12) · Due date 28/02/2027"),
                        ("de", "Zahlungsart: RiBa (MP12) · Fälligkeitsdatum 28/02/2027")):
        page, = _pages(document_pdf(quote, locale=locale))
        assert row in [t.text for t in page.texts]


# ── che documento è ────────────────────────────────────────────────────────


GERMAN = Party(name="Teile Demo GmbH", vat_number="136695976", country_code="DE",
               address=Address("Hauptstrasse 1", "10115", "Berlin", country="DE"))
AMERICAN = Party(name="Parts Demo Inc.", vat_number="123456789", country_code="US",
                 address=Address("Main Street 1", "10001", "New York", country="US"))
#: ``TipoDocumento`` → titolo, e la riga sotto quando il titolo non dice tutto.
TITLES = {
    "TD01": ("FATTURA", None),
    "TD02": ("FATTURA D'ACCONTO", None),
    "TD03": ("FATTURA D'ACCONTO", None),
    "TD04": ("NOTA DI CREDITO", None),
    "TD05": ("NOTA DI DEBITO", None),
    "TD06": ("PARCELLA", None),
    "TD07": ("FATTURA SEMPLIFICATA", None),
    "TD08": ("NOTA DI CREDITO", None),
    "TD09": ("NOTA DI DEBITO", None),
    "TD16": ("INTEGRAZIONE DI FATTURA", "Reverse charge interno"),
    "TD17": ("INTEGRAZIONE DI FATTURA", "Acquisto di servizi dall'estero"),
    "TD18": ("INTEGRAZIONE DI FATTURA", "Acquisto intraunionale di beni"),
    "TD19": ("INTEGRAZIONE DI FATTURA", "Acquisto di beni da soggetti non residenti"),
    "TD20": ("AUTOFATTURA", "Regolarizzazione o integrazione di una fattura"),
    "TD21": ("AUTOFATTURA", "Splafonamento"),
    "TD22": ("ESTRAZIONE DA DEPOSITO IVA", None),
    "TD23": ("ESTRAZIONE DA DEPOSITO IVA", "Con versamento dell'IVA"),
    "TD24": ("FATTURA DIFFERITA", None),
    "TD25": ("FATTURA DIFFERITA", None),
    "TD26": ("FATTURA", "Cessione di beni ammortizzabili o passaggio interno"),
    "TD27": ("FATTURA", "Autoconsumo o cessione gratuita senza rivalsa"),
    "TD28": ("ACQUISTO DA SAN MARINO CON IVA", None),
    "TD29": ("COMUNICAZIONE", "Omessa o irregolare fatturazione"),
}


def _head(document: object, **options: object) -> list[str]:
    """Le righe sopra le parti."""
    page = _pages(document_pdf(document, **options))[0]
    parties = page.find("Cedente").y
    return [t.text for t in page.texts if t.y > parties]


@pytest.mark.parametrize("layout", ["classic", "modern"])
@pytest.mark.parametrize("kind", DocumentType)
def test_the_title_says_which_document_it_is(kind, layout):
    title, about = TITLES[kind.value]
    invoice = _invoice(document_type=kind, seller=GERMAN if kind.value in ("TD17", "TD18", "TD19") else SELLER)
    head = _head(invoice, branding=PdfBranding(layout=layout))
    assert head[0] == title
    assert about is None or any(about in row for row in head)
    written = {text for _, text in TITLES.values() if text and any(text in row for row in head)}
    assert written == ({about} if about else set())


@pytest.mark.parametrize("kind", ["TD17", "TD19"])
def test_a_supplier_outside_the_union_makes_it_a_self_invoice(kind):
    """Con un fornitore dell'Unione si integra la sua fattura; con uno di fuori la
    fattura la scrive per intero chi compra."""
    assert _head(_invoice(document_type=DocumentType(kind), seller=AMERICAN))[0] == "AUTOFATTURA"


def test_a_document_the_buyer_issues_speaks_the_language_of_the_buyer():
    """L'integrazione di un fornitore tedesco usciva intitolata «RECHNUNG»."""
    invoice = _invoice(document_type=DocumentType("TD18"), seller=GERMAN, buyer=SELLER)
    page, = _pages(document_pdf(invoice))
    assert page.has("Data: 11/01/2027") and page.has("10115 Berlin — DE")
    assert not page.has("24126 Bergamo (BG) — IT")
    german, = _pages(document_pdf(invoice, locale="de"))
    assert not german.has("INTEGRAZIONE DI FATTURA")


@pytest.mark.parametrize("locale", sorted(locales_without_font()))
def test_no_title_runs_into_the_number_of_the_document(locale):
    number = "FE-2027/000123-DIFFERITA"
    for kind in DocumentType:
        page, = _pages(document_pdf(_invoice(document_type=kind, number=number), locale=locale))
        top = [t for t in page.texts if t.y > 262 * MM]
        for one in top:
            for other in top:
                if one is not other and abs(one.y - other.y) < 1 and one.x <= other.x:
                    assert one.right < other.x, (locale, kind, one.text, other.text)
