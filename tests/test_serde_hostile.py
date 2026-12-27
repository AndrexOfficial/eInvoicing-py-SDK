"""Il JSON che arriva da fuori: un campo del tipo sbagliato è un errore con il suo
percorso, mai un'eccezione qualunque né un valore inventato.

Il giro completo sta in ``test_serde.py``. Qui si prende un esempio ricco di ogni
documento e si sostituisce ogni suo valore, uno alla volta, con valori di un
altro tipo.
"""
from __future__ import annotations

import copy
import json
from collections.abc import Iterator
from contextlib import suppress
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from einvoice import (
    Address,
    Deposit,
    DepositKind,
    DocumentReference,
    LineItem,
    PosPaymentMethod,
    Quote,
    ReceiptPayment,
    TransportDetails,
    Voucher,
    VoucherKind,
    deposit_from_dict,
    deposit_to_dict,
    document_from_dict,
    document_from_json,
    document_to_dict,
    invoice_from_dict,
    invoice_from_json,
    invoice_to_dict,
    invoice_to_json,
    receipt_from_dict,
    receipt_to_dict,
    voucher_from_dict,
    voucher_to_dict,
)
from einvoice.documents import DeliveryLine, DeliveryNote
from einvoice.errors import EInvoiceError, ValidationError
from einvoice.formats import get_renderer
from einvoice.models import AllowanceCharge, ArticleCode, Carrier, ManagementData
from einvoice.receipt import CommercialDocument
from test_serde import MINIMAL, _rich_invoice

WRONG = [None, 5, -1.5, True, "abc", "", [1], [None], ["x"], {"a": 1}, float("nan"), float("inf"),
         10 ** 30, 10 ** 5000, "9" * 200, "\ud800\x0b\x00", "2026-06-05"]


def _invoice() -> dict:
    invoice = _rich_invoice()
    invoice.transport = TransportDetails(
        packages=3, gross_weight=Decimal("12.5"), start=datetime(2026, 6, 5, 9, 30),
        carrier=Carrier("Corriere SRL", "01234567897", address=Address("Via Po 3", "10100", "Torino")),
        delivery_address=Address("Via Po 4", "10100", "Torino", "TO"))
    invoice.lines[0].article_codes = [ArticleCode("EAN", "8001234567890")]
    invoice.lines[0].management_data = [ManagementData("INTENTO", "x", Decimal("1"), date(2026, 1, 2))]
    return invoice_to_dict(invoice)


def _quote() -> dict:
    rich = _rich_invoice()
    return document_to_dict(Quote(number="P1", date=date(2026, 6, 1), seller=rich.seller,
                                  buyer=rich.buyer, lines=rich.lines, valid_until=date(2026, 7, 1)))


def _delivery_note() -> dict:
    rich = _rich_invoice()
    return document_to_dict(DeliveryNote(
        number="D1", date=date(2026, 6, 1), seller=rich.seller, buyer=rich.buyer,
        lines=[DeliveryLine("Vite", Decimal("10"), unit_price=Decimal("1"), vat_rate=Decimal("22"),
                            discounts=[AllowanceCharge(Decimal("1"))])],
        references=[DocumentReference("order", "O1", date(2026, 5, 1))]))


def _receipt() -> dict:
    sale = CommercialDocument(
        number="1", date=date(2026, 6, 1), merchant="Bar", merchant_details=["Via Roma 1"],
        lines=[LineItem.from_gross("Caffè", 2, "1.10", 10)], footer=["Grazie"],
        payments=[ReceiptPayment(PosPaymentMethod.MEAL_VOUCHER, Decimal("2.20"), count=1)],
        tips=[ReceiptPayment(PosPaymentMethod.CARD, Decimal("1"))])
    return receipt_to_dict(sale.return_document(number="2", date=date(2026, 6, 2)))


def _voucher() -> dict:
    return voucher_to_dict(Voucher(code="A1", kind=VoucherKind.MULTI_PURPOSE, face_value=Decimal("50"),
                                   issued_on=date(2026, 6, 1), expires_on=date(2027, 6, 1)))


def _deposit() -> dict:
    return deposit_to_dict(Deposit(number="C1", date=date(2026, 6, 1), amount=Decimal("100"),
                                   kind=DepositKind.CONFIRMATORY, method=PosPaymentMethod.CARD,
                                   merchant="Hotel", merchant_details=["Via Roma 1"]))


READERS = {
    "invoice": (_invoice, invoice_from_dict), "quote": (_quote, document_from_dict),
    "delivery_note": (_delivery_note, document_from_dict), "receipt": (_receipt, receipt_from_dict),
    "voucher": (_voucher, voucher_from_dict), "deposit": (_deposit, deposit_from_dict),
}


def _paths(node, prefix=()) -> Iterator[tuple]:
    children = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()
    for key, child in children:
        yield (*prefix, key)
        yield from _paths(child, (*prefix, key))


def _replaced(data: dict, path: tuple, value) -> dict:
    data = copy.deepcopy(data)
    node = data
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    return data


@pytest.mark.parametrize("name", READERS)
def test_a_value_of_the_wrong_type_is_a_validation_error(name):
    build, read = READERS[name]
    good = build()
    read(good)
    paths = list(_paths(good))
    assert len(paths) >= 6
    for path in paths:
        for value in WRONG:
            with suppress(ValidationError):
                read(_replaced(good, path, value))


def test_what_is_read_can_be_checked_and_rendered():
    """Un tipo sbagliato accettato all'ingresso esplodeva più tardi, dentro la resa."""
    good = _invoice()
    for path in _paths(good):
        for value in WRONG:
            try:
                invoice = invoice_from_dict(_replaced(good, path, value))
            except ValidationError:
                continue
            invoice.check()
            for standard in ("fatturapa", "ubl"):
                with suppress(EInvoiceError):
                    get_renderer(standard).render(invoice)


@pytest.mark.parametrize(("field", "value"), [
    ("number", None), ("number", {"a": 1}), ("number", True), ("causale", ["a"]),
])
def test_a_text_is_never_invented(field, value):
    """``number: null`` diventava la fattura numero «None»."""
    with pytest.raises(ValidationError, match=field):
        invoice_from_dict({**_invoice(), field: value})


@pytest.mark.parametrize("field", ["split_payment", "art73"])
def test_the_word_false_is_not_true(field):
    """``bool("false")`` è vero: una fattura diventava in scissione dei pagamenti."""
    for value in ("false", "true", "no", 2, []):
        with pytest.raises(ValidationError, match=field):
            invoice_from_dict({**MINIMAL, field: value})
    assert getattr(invoice_from_dict({**MINIMAL, field: 1}), field) is True
    assert getattr(invoice_from_dict({**MINIMAL, field: None}), field) is False


def test_a_number_may_stand_for_a_code():
    """CAP, codici articolo e numeri scritti senza virgolette restano leggibili."""
    data = _replaced(_invoice(), ("seller", "address", "postcode"), 10121)
    data = _replaced(data, ("lines", 0, "article_code"), 4711)
    invoice = invoice_from_dict({**data, "number": 17})
    assert (invoice.number, invoice.lines[0].article_code) == ("17", "4711")
    assert invoice.seller.address is not None and invoice.seller.address.postcode == "10121"


def test_an_absent_list_may_be_null_except_the_lines():
    assert invoice_from_dict({**MINIMAL, "payments": None}).payments == []
    with pytest.raises(ValidationError, match="lines"):
        invoice_from_dict({**MINIMAL, "lines": None})


def test_a_payment_account_that_is_not_an_object_is_not_dropped():
    """``"account": "IT60…"`` spariva senza dire niente, e con lui l'IBAN."""
    with pytest.raises(ValidationError, match=r"payments\[0\]\.account"):
        invoice_from_dict({**MINIMAL, "payments": [{"account": "IT60X0542811101000000123456"}]})


@pytest.mark.parametrize("content", ["%%%", "abc", 5, None, "aGk=\x00"])
def test_a_broken_attachment_is_refused(content):
    with pytest.raises(ValidationError, match=r"attachments\[0\]"):
        invoice_from_dict({**MINIMAL, "attachments": [{"filename": "a.pdf", "content_base64": content}]})


def test_base64_may_be_folded_in_lines():
    data = {**MINIMAL, "attachments": [{"filename": "a.txt", "content_base64": "aGVs\r\nbG8=\n"}]}
    assert invoice_from_dict(data).attachments[0].content == b"hello"


@pytest.mark.parametrize("raw", [
    b"\xff\xfe\x00", b'{"number": "\xe0"}', "[" * 200_000, '{"a":' * 200_000,
    '{"number": ' + "9" * 5000 + "}", '{"stamp_duty": NaN}', '{"stamp_duty": -Infinity}', "[]", "null", '"x"',
], ids=range(10))
def test_unreadable_json_is_a_validation_error(raw):
    """Usciva come ``UnicodeDecodeError``, ``RecursionError`` o ``ValueError``."""
    for read in (invoice_from_json, document_from_json):
        with pytest.raises(ValidationError):
            read(raw)


def test_a_non_finite_amount_does_not_pass_beside_the_lines():
    for field in ("stamp_duty", "rounding"):
        with pytest.raises(ValidationError, match=field):
            invoice_from_dict({**MINIMAL, field: "NaN"})
    with pytest.raises(ValidationError, match=r"payments\[0\]\.amount"):
        invoice_from_dict({**MINIMAL, "payments": [{"amount": "Infinity"}]})


def test_a_message_does_not_copy_a_long_value():
    with pytest.raises(ValidationError) as caught:
        invoice_from_dict({**MINIMAL, "date": "x" * 100_000})
    assert len(str(caught.value)) < 200


def test_an_instant_is_not_a_date():
    with pytest.raises(ValidationError, match="date"):
        invoice_from_dict({**MINIMAL, "date": datetime(2026, 6, 5, tzinfo=UTC)})


def test_the_round_trip_still_holds():
    assert invoice_to_json(invoice_from_json(json.dumps(_invoice()))) == json.dumps(
        _invoice(), indent=2, ensure_ascii=False)
