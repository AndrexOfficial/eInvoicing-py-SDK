"""Le fatture ricevute: leggerle, controllarne il totale, salvarne gli allegati, integrarle.

    python received_invoice.py [FILE.xml FILE.xml.p7m ...]

Legge FatturaPA (anche firmata), UBL, CII, KSeF e Facturae. Senza argomenti usa due fatture
costruite qui. Gli allegati finiscono nella cartella ``allegati``.
"""
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

from first_invoice import BUYER, SELLER, build_invoice

from einvoice import (
    Address,
    Attachment,
    Invoice,
    LineItem,
    Party,
    ValidationError,
    compare_declared_totals,
    get_renderer,
    integration_deadline,
    integration_for,
    parse_invoices,
    unwrap_signed_file,
)

ATTACHMENTS = Path("allegati")


def read(content: bytes) -> list[Invoice]:
    """Un file può portare più fatture: ``parse_invoices`` le restituisce tutte."""
    invoices = parse_invoices(content)
    for invoice in invoices:
        print(f"{invoice.seller.name}, n. {invoice.number} del {invoice.date}: {invoice.total_document()}")
        for attachment in invoice.attachments:
            # Il nome lo ha scelto chi scrive la fattura: su disco va quello ripulito.
            ATTACHMENTS.mkdir(exist_ok=True)
            (ATTACHMENTS / attachment.safe_filename).write_bytes(attachment.content)
            print(f"  allegato {attachment.safe_filename}, {len(attachment.content)} byte")
    totals = compare_declared_totals(content)
    if totals["difference"]:
        print(f"  il totale scritto differisce dalle righe di {totals['difference']}")
    return invoices


def integrate(received: Invoice) -> None:
    """Un servizio comprato da un fornitore dell'Unione: l'IVA la dichiara chi compra (TD17)."""
    document = integration_for(received, "TD17", number="INT-1", received_on=date.today(), vat_rate=22)
    document.validate()
    print(f"  integrazione {document.number}: IVA {document.tax_total()}, "
          f"da trasmettere entro il {integration_deadline(document)}")


def samples() -> list[tuple[str, bytes]]:
    domestic = build_invoice()
    domestic.attachments.append(Attachment("../foglio lavori.txt", b"Tagliando 60.000 km", "text/plain"))
    abroad = Invoice(
        number="2026-77", date=date.today(), buyer=BUYER,
        seller=Party(name="Software Beispiel GmbH", vat_number="136695976", country_code="DE",
                     address=Address("Hauptstrasse 1", "10115", "Berlin", "", "DE")),
        lines=[LineItem("Abbonamento annuale", 1, Decimal("500.00"), 0)])
    documents = [get_renderer("fatturapa").render(domestic), get_renderer("ubl").render(abroad)]
    return [(document.filename, document.content) for document in documents]


def main(paths: list[str]) -> None:
    for name, received in [(path, Path(path).read_bytes()) for path in paths] or samples():
        try:
            _, content = unwrap_signed_file(name, received)     # apre un .p7m, senza verificare chi ha firmato
            invoices = read(content)
        except ValidationError as exc:
            print(f"file da rimandare a chi lo ha scritto: {exc}")
            continue
        for invoice in invoices:
            if invoice.seller.country_code != SELLER.country_code:
                integrate(invoice)


if __name__ == "__main__":
    main(sys.argv[1:])
