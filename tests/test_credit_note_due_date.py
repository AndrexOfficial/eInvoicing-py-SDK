"""La scadenza di una nota di credito in UBL (BT-9).

Una ``CreditNote`` non ha ``cbc:DueDate``: la scadenza sta in ``cac:PaymentMeans/cbc:PaymentDueDate``
(https://docs.peppol.eu/poacc/billing/3.0/syntax/ubl-creditnote/cac-PaymentMeans/cbc-PaymentDueDate/, letta il
2026-12-26). Senza, e senza condizioni di pagamento, il documento non rispetta BR-CO-25.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from einvoice import DocumentType, Payment, get_renderer, parse_invoice
from einvoice._xml import read_root
from wire_tools import sale

DUE = date(2027, 1, 31)
CBC = "{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}"
CAC = "{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}"


@pytest.mark.parametrize("kind, where, means", [
    (DocumentType.INVOICE, f"{CBC}DueDate", ["PaymentMeansCode", "PaymentID"]),
    (DocumentType.CREDIT_NOTE, f"{CAC}PaymentMeans/{CBC}PaymentDueDate",
     ["PaymentMeansCode", "PaymentDueDate", "PaymentID"])])
def test_the_due_date_is_written_and_read(kind, where, means):
    """L'ordine è quello di ``PaymentMeansType`` nello schema di UBL."""
    invoice = replace(sale(renderer="ubl", kind=kind)[1], payments=[Payment(due_date=DUE)])
    content = get_renderer("ubl").render(invoice).content
    root = read_root(content)
    assert root.findtext(where) == DUE.isoformat()
    assert [child.tag.removeprefix(CBC) for child in root.find(f"{CAC}PaymentMeans")] == means
    assert parse_invoice(content).payments[0].due_date == DUE
