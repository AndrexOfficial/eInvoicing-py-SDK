"""Le consegne di un mese con il documento di trasporto, poi una fattura differita.

    python deferred_invoice.py

Raggruppa i DDT per cliente e per mese, e scrive una fattura TD24 per gruppo.
"""
from datetime import date
from decimal import Decimal
from pathlib import Path

from first_invoice import BUYER, SELLER

from einvoice import (
    DeliveryLine,
    DeliveryNote,
    TransportDetails,
    get_renderer,
    group_for_deferred,
)

PRICES = {"FIL-01": Decimal("12.50"), "PAS-07": Decimal("48.00")}


def delivery(number: str, day: date, *goods: tuple[str, str, int]) -> DeliveryNote:
    """Un DDT senza prezzi: la merce viaggia, il prezzo lo mette la fattura."""
    note = DeliveryNote(
        number=number, date=day, seller=SELLER, buyer=BUYER,
        lines=[DeliveryLine(description, quantity, unit_of_measure="PZ", article_code=code)
               for code, description, quantity in goods],
        transport=TransportDetails(packages=1, goods_appearance="scatola"))
    note.validate()
    return note


def price_of(line: DeliveryLine) -> tuple[Decimal, int]:
    """Prezzo e aliquota di una riga: nel tuo programma vengono dal listino."""
    return PRICES[line.article_code or ""], 22


def main() -> None:
    notes = [
        delivery("DDT-101", date(2026, 10, 5), ("FIL-01", "Filtro olio", 10)),
        delivery("DDT-109", date(2026, 10, 19), ("PAS-07", "Pastiglie freno", 4), ("FIL-01", "Filtro olio", 2)),
        delivery("DDT-114", date(2026, 11, 3), ("PAS-07", "Pastiglie freno", 2)),
    ]
    for position, group in enumerate(group_for_deferred(notes), start=1):
        # Il numero della fattura e il progressivo del file vengono da due contatori del tuo
        # database, assegnati dentro una transazione.
        invoice = group.to_invoice(number=f"2026/{100 + position}", date=group.period_end, pricing=price_of)
        invoice.validate()
        for finding in invoice.check():
            print(f"  da guardare: {finding}")
        document = get_renderer("fatturapa", progressivo_invio=500 + position).render(invoice)
        Path(document.filename).write_bytes(document.content)
        print(f"fattura {invoice.number} per {len(group.notes)} DDT, totale {invoice.total_document()}, "
              f"da emettere entro il {group.issue_by}: {document.filename}")


if __name__ == "__main__":
    main()
