"""La prima fattura italiana: dal modello al file XML che SdI accetta.

    python first_invoice.py

Scrive ``IT01234567897_00001.xml`` nella cartella corrente. Niente viene trasmesso.
"""
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from einvoice import (
    Address,
    BankAccount,
    Invoice,
    LineItem,
    Party,
    Payment,
    PaymentMeans,
    ValidationError,
    get_renderer,
)

SELLER = Party(
    name="Officina Esempio S.r.l.", vat_number="01234567897", tax_regime="RF01",
    address=Address("Via Roma 1", "00184", "Roma", "RM"))
BUYER = Party(
    name="Cliente Esempio S.p.A.", vat_number="09876543217", sdi_code="ABCDEFG",
    address=Address("Corso Italia 2", "20122", "Milano", "MI"))


def build_invoice() -> Invoice:
    return Invoice(
        number="2026/1", date=date.today(), seller=SELLER, buyer=BUYER,
        lines=[
            LineItem("Tagliando completo", quantity=1, unit_price=Decimal("180.00"), vat_rate=22),
            LineItem("Olio motore 5W-30", quantity=Decimal("4.5"), unit_price=Decimal("9.80"), vat_rate=22,
                     unit_of_measure="LT", article_code="OL-530"),
        ],
        payments=[Payment(PaymentMeans.BANK_TRANSFER, due_date=date.today() + timedelta(days=30),
                          account=BankAccount("IT60X0542811101000000123456"))],
    )


def main() -> None:
    invoice = build_invoice()
    try:
        invoice.validate()              # si ferma su ciò che SdI scarterebbe
    except ValidationError as exc:
        raise SystemExit(f"fattura da correggere: {exc}") from exc
    for finding in invoice.check():     # avvisi: la fattura si può emettere lo stesso
        print(f"da guardare: {finding}")

    # Il progressivo sta nel nome del file, e SdI accetta un nome una volta sola: viene da un
    # contatore del tuo database, diverso per ogni file.
    document = get_renderer("fatturapa", progressivo_invio=1).render(invoice)
    Path(document.filename).write_bytes(document.content)
    print(f"{document.filename}: imponibile {invoice.taxable_total()}, IVA {invoice.tax_total()}, "
          f"totale {invoice.total_document()}")


if __name__ == "__main__":
    main()
