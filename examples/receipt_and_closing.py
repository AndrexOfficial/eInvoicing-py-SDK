"""Gli scontrini di una giornata e la chiusura.

    python receipt_and_closing.py

Stampa uno scontrino di cortesia e i totali del giorno per aliquota e per mezzo di pagamento.
Il documento commerciale valido lo emette il registratore telematico: qui ci sono i conti.
"""
from datetime import date
from decimal import Decimal

from first_invoice import BUYER, SELLER

from einvoice import (
    CommercialDocument,
    LineItem,
    PosPaymentMethod,
    ReceiptPayment,
    VatPeriod,
    build_ledger,
    check_receipt,
    daily_takings,
    invoice_from_receipt,
    receipt_lines,
    settle,
    takings_days,
)

TODAY = date.today()


def sale(number: str, method: PosPaymentMethod, *goods: tuple[str, int, str, int]) -> CommercialDocument:
    """Una vendita al banco. I prezzi sono quelli esposti, IVA compresa."""
    lines = [LineItem.from_gross(description, quantity, Decimal(price), rate)
             for description, quantity, price, rate in goods]
    receipt = CommercialDocument(number=number, date=TODAY, lines=lines, merchant=SELLER.name)
    receipt.payments.append(ReceiptPayment(method, receipt.total()))
    for finding in check_receipt(receipt):
        print(f"  da guardare: {finding}")
    return receipt


def main() -> None:
    receipts = [
        sale("0412-0001", PosPaymentMethod.CASH, ("Lampadina H7", 2, "9.90", 22)),
        sale("0412-0002", PosPaymentMethod.CARD, ("Olio motore 1 L", 4, "14.50", 22), ("Manuale", 1, "18.00", 4)),
        sale("0412-0003", PosPaymentMethod.CARD, ("Batteria 60 Ah", 1, "119.00", 22)),
    ]
    print("\n".join(receipt_lines(receipts[1])))

    # Il terzo cliente chiede la fattura: cita lo scontrino e non si conta due volte.
    invoice = invoice_from_receipt(receipts[2], seller=SELLER, buyer=BUYER, number="2026/2", date=TODAY)
    invoice.validate()

    closing = daily_takings(receipts)
    print(f"\nchiusura del {TODAY:%d/%m/%Y}: {closing.sales} scontrini, {closing.gross_sales}")
    for rate in closing.vat:
        print(f"  aliquota {rate.vat_rate}%: imponibile {rate.taxable}, imposta {rate.tax}")
    for method, amount in closing.payments.items():
        print(f"  {method}: {amount}")

    ledger = build_ledger(issued=[invoice], takings=takings_days(receipts, invoiced=[receipts[2]]))
    month = settle(ledger, VatPeriod.month(TODAY.year, TODAY.month))
    print(f"IVA del mese, fattura compresa: {month.vp14_debit}")
    if month.carried_debit:
        print("  fino a 100 euro non si versa: passa al mese dopo")


if __name__ == "__main__":
    main()
