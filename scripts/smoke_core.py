#!/usr/bin/env python3
"""Prove the core works with **no optional dependencies installed**.

The package's headline claim is that generating a compliant e-invoice needs
nothing but the standard library. That is only true while it is tested, and it
is the kind of claim a single stray top-level ``import httpx`` breaks silently.

This script is what CI runs in an environment where ``httpx`` and
``cryptography`` are deliberately absent. It lives in the repository rather than
inline in the workflow because an inline copy drifts: the previous one used VAT
numbers that stopped validating when check-digit verification landed, and
nothing noticed until someone read the workflow. Here it is exercised by the
test suite too (``tests/test_smoke_script.py``), so it cannot rot unseen.

    python scripts/smoke_core.py
"""
from __future__ import annotations

import importlib.util
import sys
from datetime import date
from decimal import Decimal

#: Every optional dependency of every extra: the job that runs this script has
#: none of them, and the day one creeps into the core this is where it shows.
OPTIONAL = ("httpx", "cryptography", "lxml", "segno", "reportlab")


def assert_optional_deps_absent() -> None:
    present = [name for name in OPTIONAL if importlib.util.find_spec(name) is not None]
    if present:
        raise SystemExit(
            f"{', '.join(present)} must NOT be installed for this check — it "
            "exists to prove the core needs neither."
        )


def main() -> int:
    from einvoice import (
        Address,
        DocumentType,
        Invoice,
        LineItem,
        Party,
        ProductCategory,
        __version__,
        parse_invoice,
        rate_for,
        supported_countries,
    )
    from einvoice.formats import available_renderers, get_renderer

    # Real, checksum-valid identifiers. Made-up ones stopped working the day
    # check-digit validation landed, which is precisely how the old inline
    # version of this snippet broke.
    seller = Party(name="Studio Rossi", vat_number="07643520567",
                   address=Address("Via Roma 1", "20100", "Milano", "MI"))
    buyer = Party(name="ACME Srl", vat_number="09876543217", sdi_code="ABCDEFG",
                  address=Address("Via Verdi 9", "00100", "Roma", "RM"))
    invoice = Invoice(
        number="2026/0001", date=date(2026, 6, 5),
        seller=seller, buyer=buyer,
        lines=[LineItem.from_gross("Cena", 1, Decimal("122.00"), 22)],
    )
    invoice.validate()

    # Every renderer produces bytes, and every one of them reads back.
    for standard in ("fatturapa", "ubl", "cii"):
        rendered = get_renderer(standard).render(invoice)
        if not rendered.content.startswith(b"<?xml"):
            raise SystemExit(f"{standard}: not XML")
        restored = parse_invoice(rendered.content)
        if restored.total_document() != invoice.total_document():
            raise SystemExit(
                f"{standard}: round-trip total {restored.total_document()} "
                f"!= {invoice.total_document()}"
            )

    # A credit note has to land on the right root without any extra installed.
    credit = Invoice(
        number="NC-1", date=date(2026, 6, 6), seller=seller, buyer=buyer,
        document_type=DocumentType.CREDIT_NOTE,
        lines=[LineItem("Reso", Decimal("1"), Decimal("100"), Decimal("22"))],
    )
    if b"<CreditNote" not in get_renderer("ubl").render(credit).content:
        raise SystemExit("credit note did not use the UBL CreditNote root")

    # The mock environment — rules, workflow, receipts — is core too: a test
    # double that needed the network libraries would be useless exactly where
    # it is used, in a CI job that has none of them.
    from einvoice.mock import MockClock, MockEnvironment, MockRegister
    from einvoice.notifications import parse_sdi_receipt

    run = MockEnvironment(clock=MockClock(), step=None).simulate(invoice)
    if run.state.value != "delivered" or run.findings:
        raise SystemExit(f"mock: {run.state.value}, {[str(f) for f in run.findings]}")
    if parse_sdi_receipt(run.receipts[0].content).kind != "RC":
        raise SystemExit("mock: the delivery receipt does not read back")
    simplified = Invoice(
        number="FS-1", date=date(2026, 6, 6), seller=seller,
        buyer=Party(tax_code="RSSMRA80A01H501U"),
        document_type=DocumentType.SIMPLIFIED_INVOICE,
        lines=[LineItem.from_gross("Pranzo", 1, Decimal("33.00"), 10)],
    )
    if parse_invoice(get_renderer("fatturapa").render(simplified).content).total_document() \
            != simplified.total_document():
        raise SystemExit("simplified invoice: round-trip total differs")
    register = MockRegister()
    register.sale([LineItem.from_gross("Caffè", 2, Decimal("1.20"), 10)])
    if register.close_day().takings.total != Decimal("2.40"):
        raise SystemExit("mock register: the day does not add up")

    # The reference data loads without any optional dependency either.
    if rate_for("IT", ProductCategory.BOOKS) != Decimal("4"):
        raise SystemExit("rate table did not load")

    # The national formats of 0.12.0 are core too: FA(3) and Facturae are
    # written and read with the standard library alone.
    from einvoice import Address as Addr

    polish = Invoice(
        number="FV/1/2026", date=date(2026, 12, 8), currency="PLN",
        seller=Party(name="Restauracja sp. z o.o.", vat_number="5260001246", country_code="PL",
                     address=Addr("ul. Marszałkowska 1", "00-001", "Warszawa", country="PL")),
        buyer=Party(name="Klient S.A.", vat_number="7680002466", country_code="PL",
                    address=Addr("ul. Długa 5", "30-001", "Kraków", country="PL")),
        lines=[LineItem("Obiad", 2, Decimal("45.00"), 8)])
    spanish = Invoice(
        number="157", date=date(2026, 11, 30),
        seller=Party(name="Restaurante El Sol S.L.", vat_number="B12345674", country_code="ES",
                     address=Addr("Calle Mayor 1", "28013", "Madrid", "Madrid", "ES")),
        buyer=Party(name="Ayuntamiento de Ejemplo", vat_number="P2800000J", country_code="ES",
                    address=Addr("Plaza Mayor 1", "28005", "Madrid", "Madrid", "ES")),
        lines=[LineItem("Menú del día", 10, Decimal("12.50"), 10)])
    for standard, document in (("ksef", polish), ("facturae", spanish)):
        content = get_renderer(standard).render(document).content
        if parse_invoice(content).total_document() != document.total_document():
            raise SystemExit(f"{standard}: round-trip total differs")

    # A received file that declares entities is refused before it is expanded.
    from einvoice.errors import ValidationError

    hostile = b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY e "x">]><r>&e;</r>'
    try:
        parse_invoice(hostile)
    except ValidationError:
        pass
    else:
        raise SystemExit("a document with entities was read")

    # The money of the ledger and of the payment plan needs nothing either.
    from einvoice.payments import installment_plan
    from einvoice.vat_ledger import VatPeriod, build_ledger, settle

    if settle(build_ledger(issued=[invoice]), VatPeriod.month(2026, 6)).vp4 != invoice.tax_total():
        raise SystemExit("vat ledger: the output VAT of the month is not the invoice's")
    plan = installment_plan(invoice, [date(2026, 7, 5), date(2026, 8, 5), date(2026, 9, 5)])
    if sum((p.amount for p in plan), Decimal("0")) != invoice.total_document():
        raise SystemExit("payment plan: the instalments do not add up")

    print(
        f"core OK on einvoice {__version__} without {' or '.join(OPTIONAL)}: "
        f"{len(available_renderers())} renderers, "
        f"{len(supported_countries())} countries, render+parse round-trip clean"
    )
    return 0


if __name__ == "__main__":
    assert_optional_deps_absent()
    sys.exit(main())
