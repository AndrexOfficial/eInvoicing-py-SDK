#!/usr/bin/env python3
"""Quanto costa scrivere, leggere e stampare un documento, piccolo e grande.

    python scripts/benchmark.py                          # 3 e 5.000 righe
    python scripts/benchmark.py --lines 100 --repeat 10

Il tempo è il migliore di ``--repeat`` giri, dopo un giro a vuoto. La memoria è il
picco delle allocazioni di Python durante l'operazione, misurato a parte perché
misurarla rallenta. ``docs/PERFORMANCE.md`` riporta una misura e la macchina che l'ha
fatta. Senza ``reportlab`` le righe dei PDF non ci sono.
"""
from __future__ import annotations

import argparse
import importlib.util
import platform
import subprocess
import sys
import time
import tracemalloc
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal

from einvoice import (
    Address,
    Collection,
    DeliveryLine,
    DeliveryNote,
    Invoice,
    LineItem,
    OpenItem,
    Party,
    __version__,
    build_ledger,
    deferred_invoice,
    get_renderer,
    group_for_deferred,
    invoice_from_json,
    invoice_to_json,
    parse_invoice,
    percent_discounts,
    reconcile,
    settle_year,
)

DAY = date(2026, 12, 1)
SMALL = 3

#: Paese, valuta, aliquote e i due soggetti: ogni formato ha le sue regole sui codici.
ITALY = ("IT", "EUR", (22, 10, 4),
         Party(name="Ricambi Prova Srl", vat_number="07643520567", tax_regime="RF01",
               address=Address("Via Roma 1", "10121", "Torino", "TO")),
         Party(name="Officina Cliente Srl", vat_number="09876543217", sdi_code="ABCDEFG",
               address=Address("Via Po 2", "10124", "Torino", "TO")))
POLAND = ("PL", "PLN", (23, 8, 5),
          Party(name="Czesci sp. z o.o.", vat_number="5260001246", country_code="PL",
                address=Address("ul. Prosta 1", "00-001", "Warszawa", country="PL")),
          Party(name="Klient S.A.", vat_number="7680002466", country_code="PL",
                address=Address("ul. Dluga 5", "30-001", "Krakow", country="PL")))
SPAIN = ("ES", "EUR", (21, 10, 4),
         Party(name="Recambios Prueba S.L.", vat_number="B12345674", country_code="ES",
               address=Address("Calle Mayor 1", "28013", "Madrid", "Madrid", "ES")),
         Party(name="Taller Cliente S.L.", vat_number="P2800000J", country_code="ES",
               address=Address("Plaza Mayor 1", "28005", "Madrid", "Madrid", "ES")))
MARKET = {"fatturapa": ITALY, "ubl": ITALY, "cii": ITALY, "ksef": POLAND, "facturae": SPAIN}


def invoice_of(lines: int, market: tuple = ITALY, number: str = "2026/1") -> Invoice:
    """Una fattura di ricambi: codice, quantità, uno sconto ogni quattro righe."""
    _, currency, rates, seller, buyer = market
    items = []
    for n in range(lines):
        price, quantity = Decimal(500 + n % 9000) / 100, Decimal(1 + n % 7)
        items.append(LineItem(
            f"Filtro olio serie {n % 400}", quantity, price, Decimal(rates[n % len(rates)]),
            unit_of_measure="PZ", article_code=f"FO-{n:06d}",
            discounts=percent_discounts(price, quantity, 10) if n % 4 == 0 else []))
    return Invoice(number=number, date=DAY, seller=seller, buyer=buyer, currency=currency,
                   lines=items)


def delivery_notes(lines: int) -> list[DeliveryNote]:
    """DDT da dieci righe l'uno, tutti dello stesso cliente e dello stesso mese."""
    seller, buyer = ITALY[3], ITALY[4]
    return [DeliveryNote(f"DDT-{start // 10 + 1}", DAY, seller, buyer, [
        DeliveryLine(f"Pastiglie {n}", Decimal("2"), unit_price=Decimal("19.90"),
                     vat_rate=Decimal("22"), article_code=f"PF-{n:06d}")
        for n in range(start, min(start + 10, lines))]) for start in range(0, lines, 10)]


Operation = tuple[str, Callable[[], object]]


def document_operations(lines: int) -> list[Operation]:
    """Le operazioni su un documento solo."""
    italian = invoice_of(lines)
    written = invoice_to_json(italian)
    out: list[Operation] = [("validate() e check()",
                             lambda: (italian.validate(), italian.check()))]
    for standard, market in MARKET.items():
        document = invoice_of(lines, market)
        content = get_renderer(standard).render(document).content
        out.append((f"scrivere {standard}",
                    lambda s=standard, d=document: get_renderer(s).render(d).content))
        out.append((f"leggere {standard}", lambda c=content: parse_invoice(c)))
    out.append(("scrivere JSON", lambda: invoice_to_json(italian)))
    out.append(("leggere JSON", lambda: invoice_from_json(written)))
    if importlib.util.find_spec("reportlab") is not None:
        from einvoice import PdfBranding, invoice_pdf

        out.append(("PDF, impaginazione classica", lambda: invoice_pdf(italian)))
        out.append(("PDF, impaginazione «modern»",
                    lambda: invoice_pdf(italian, branding=PdfBranding(layout="modern"))))
    notes = delivery_notes(lines)
    out.append(("DDT del mese in fattura differita", lambda: [
        deferred_invoice(group.notes, number="2026/2", date=date(2026, 12, 31))
        for group in group_for_deferred(notes)]))
    return out


def year_operations(count: int) -> list[Operation]:
    """I conti di un anno: qui ``count`` è il numero di fatture, non di righe."""
    first = date(2026, 1, 1)
    invoices = []
    for n in range(count):
        invoice = invoice_of(SMALL, number=f"2026/{n + 1}")
        invoice.date = first + timedelta(days=n * 364 // max(count, 1))
        invoices.append(invoice)
    items = [OpenItem(i.number, i.total_document(), due=i.date + timedelta(days=30),
                      issued=i.date) for i in invoices]
    paid = [Collection(first + timedelta(days=n % 365), item.amount,
                       declared=(item.document,) if n % 2 else ())
            for n, item in enumerate(items[::5])]
    return [
        ("registri IVA e dodici liquidazioni",
         lambda: settle_year(build_ledger(issued=invoices), 2026)),
        (f"abbinare {len(paid)} incassi" if count > SMALL else "abbinare gli incassi",
         lambda: reconcile(items, paid)),
    ]


def best_time(operation: Callable[[], object], repeat: int) -> float:
    operation()
    times = []
    for _ in range(repeat):
        start = time.perf_counter()
        operation()
        times.append(time.perf_counter() - start)
    return min(times)


def peak_memory(operation: Callable[[], object]) -> int:
    tracemalloc.start()
    try:
        operation()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def import_time() -> float:
    """``import einvoice`` in un processo nuovo, meno l'avvio dell'interprete."""
    def run(code: str) -> float:
        start = time.perf_counter()
        subprocess.run([sys.executable, "-c", code], check=True)
        return time.perf_counter() - start

    return min(run("import einvoice") for _ in range(5)) - min(run("pass") for _ in range(5))


def _ms(seconds: float) -> str:
    value = seconds * 1000
    return f"{value:.2f}" if value < 10 else f"{value:,.0f}".replace(",", ".")


def _rows(small: list[Operation], large: list[Operation], repeat: int) -> list[str]:
    rows = []
    for (name, first), (label, second) in zip(small, large, strict=True):
        rows.append(f"| {label or name} | {_ms(best_time(first, max(repeat, 20)))} "
                    f"| {_ms(best_time(second, repeat))} "
                    f"| {peak_memory(second) / 1_000_000:.1f} |")
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--lines", type=int, default=5000, help="righe del documento grande")
    parser.add_argument("--repeat", type=int, default=5, help="giri del documento grande")
    args = parser.parse_args(argv)
    if args.lines < 1 or args.repeat < 1:
        parser.error("--lines e --repeat partono da 1")
    shown = f"{args.lines:,}".replace(",", ".")
    print(f"einvoice {__version__}, Python {platform.python_version()}, "
          f"{platform.system()} {platform.machine()}, import {_ms(import_time())} ms\n")
    print(f"| Un documento | {SMALL} righe, ms | {shown} righe, ms | Memoria, MB |")
    print("|---|---:|---:|---:|")
    print("\n".join(_rows(document_operations(SMALL), document_operations(args.lines),
                          args.repeat)))
    print(f"\n| Un anno | {SMALL} fatture, ms | {shown} fatture, ms | Memoria, MB |")
    print("|---|---:|---:|---:|")
    print("\n".join(_rows(year_operations(SMALL), year_operations(args.lines), args.repeat)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
