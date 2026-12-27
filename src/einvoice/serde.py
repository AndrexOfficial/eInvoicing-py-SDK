"""JSON ⇄ :class:`~einvoice.models.Invoice`.

The model is the integration boundary: a host platform maps its own tables onto
it. That mapping is much easier to build, review and regression-test when an
invoice can be written down — as a fixture, a queue payload, an audit record, or
the input to the CLI — so this module defines one portable JSON shape for it.

Design rules:

* **Field names match the dataclasses.** Nothing to look up; ``Invoice.number``
  is ``"number"``.
* **Money is a JSON string**, never a float. ``0.1 + 0.2`` is exactly the class
  of error a fiscal document must not contain, and floats round-trip lossily.
  Numbers are still accepted on input (via ``Decimal(str(...))``) so
  hand-written fixtures stay convenient.
* **Enums travel as their code** — ``"TD01"``, ``"MP05"``, ``"N2.2"`` — which is
  what the standards themselves use.
* **Omitted optional fields keep their dataclass default**, so the smallest
  valid invoice is genuinely small.

``to_dict`` → ``from_dict`` is lossless for everything the renderers read;
``Attachment.content`` is base64-encoded on the way out.
"""
from __future__ import annotations

import base64
import json
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from ._fields import Fields, load_json
from ._messages import shown_code
from .documents import DeliveryLine, DeliveryNote, ProForma, Quote, document_kind
from .enums import (
    DocumentKind,
    DocumentType,
    Freight,
    PaymentMeans,
    TransmissionFormat,
    TransportBy,
    TransportReason,
    VatExigibility,
    VatNature,
    WithholdingType,
)
from .errors import ValidationError
from .models import (
    Address,
    AllowanceCharge,
    ArticleCode,
    Attachment,
    BankAccount,
    Carrier,
    DocumentReference,
    Invoice,
    LineItem,
    ManagementData,
    Party,
    Payment,
    SocialSecurityFund,
    TransportDetails,
    WithholdingTax,
)
from .pos import PosPaymentMethod, ReceiptReference
from .rates import ProductCategory
from .receipt import CommercialDocument, ReceiptKind, ReceiptPayment
from .variations import VariationReason

__all__ = [
    "invoice_to_dict", "invoice_from_dict", "invoice_to_json", "invoice_from_json",
    "document_to_dict", "document_from_dict", "document_to_json", "document_from_json",
    "receipt_to_dict", "receipt_from_dict",
]

#: Any document :func:`document_to_dict` knows how to write.
Document = Invoice | Quote | ProForma | DeliveryNote


# ────────────────────────────────────────────────────────────── decode ──


#: The text fields of a party; an absent one keeps the default of the dataclass.
_PARTY_TEXTS = tuple(name for name in Party.__dataclass_fields__ if name != "address")


def _address(data: Fields | None) -> Address | None:
    if data is None:
        return None
    return Address(
        street=data.required_text("street"), postcode=data.required_text("postcode"),
        city=data.required_text("city"), province=data.text("province"),
        country=data.text("country") or "IT",
    )


def _party(data: Fields) -> Party:
    given = {name: data.text(name) for name in _PARTY_TEXTS if name in data}
    return Party(address=_address(data.object("address")), **given)  # type: ignore[arg-type]


def _allowance(data: Fields) -> AllowanceCharge:
    return AllowanceCharge(
        amount=data.required_amount("amount"), is_charge=data.flag("is_charge"),
        vat_rate=data.amount("vat_rate"), reason=data.text("reason"),
        percent=data.amount("percent"),
    )


def _line(data: Fields) -> LineItem:
    if "gross_unit_price" in data and "unit_price" in data:
        raise ValidationError(f"{data.name}: indicare 'unit_price' (netto) OPPURE "
                              "'gross_unit_price', non entrambi")
    make: Callable[..., LineItem] = LineItem
    if "gross_unit_price" in data:
        # POS/consumer pricing: VAT-included, de-grossed exactly as the model does.
        make, price = LineItem.from_gross, data.required_amount("gross_unit_price")
    else:
        price = data.required_amount("unit_price")
    line = make(data.required_text("description"), data.required_amount("quantity"), price,
                data.required_amount("vat_rate"), data.text("unit_of_measure"),
                data.choice(VatNature, "nature"))
    line.discounts = [_allowance(d) for d in data.objects("discounts")]
    line.article_code = data.text("article_code")
    line.article_code_type = data.text("article_code_type") or "INTERNO"
    line.article_codes = _article_codes(data)
    line.period_start = data.day("period_start")
    line.period_end = data.day("period_end")
    line.exemption_reason = data.text("exemption_reason")
    line.category = data.choice(ProductCategory, "category")
    line.management_data = _management_data(data)
    return line


def _article_codes(data: Fields) -> list[ArticleCode]:
    out = []
    for code in data.objects("article_codes"):
        kind, value = code.required_text("kind"), code.required_text("value")
        try:
            out.append(ArticleCode(kind, value))
        except ValidationError as exc:
            raise ValidationError(f"{code.name}: {exc}") from exc
    return out


def _article_codes_to_list(codes: list[ArticleCode]) -> list[dict]:
    return [{"kind": code.kind, "value": code.value} for code in codes]


def _management_data(data: Fields) -> list[ManagementData]:
    return [
        ManagementData(kind=d.required_text("kind"), text=d.text("text"),
                       number=d.amount("number"), date=d.day("date"))
        for d in data.objects("management_data")
    ]


def _payment(data: Fields) -> Payment:
    account = data.object("account")
    return Payment(
        means=data.choice(PaymentMeans, "means") or PaymentMeans.BANK_TRANSFER,
        amount=data.amount("amount"), due_date=data.day("due_date"),
        account=BankAccount(
            iban=account.required_text("iban"), bank_name=account.text("bank_name"),
            holder=account.text("holder"), bic=account.text("bic"),
        ) if account is not None else None,
        condition=data.text("condition") or "TP02",
    )


def _carrier(data: Fields | None) -> Carrier | None:
    if data is None:
        return None
    return Carrier(
        name=data.required_text("name"), vat_number=data.text("vat_number"),
        country_code=data.text("country_code") or "IT", tax_code=data.text("tax_code"),
        address=_address(data.object("address")), license_number=data.text("license_number"),
    )


def _transport(data: Fields | None) -> TransportDetails | None:
    if data is None:
        return None
    return TransportDetails(
        reason=data.choice(TransportReason, "reason") or TransportReason.SALE,
        reason_text=data.text("reason_text"),
        by=data.choice(TransportBy, "by") or TransportBy.SENDER,
        carrier=_carrier(data.object("carrier")), means=data.text("means"),
        packages=data.whole("packages"), goods_appearance=data.text("goods_appearance"),
        gross_weight=data.amount("gross_weight"), net_weight=data.amount("net_weight"),
        weight_unit=data.text("weight_unit") or "kg", start=data.instant("start"),
        freight=data.choice(Freight, "freight"), incoterm=data.text("incoterm"),
        delivery_address=_address(data.object("delivery_address")),
    )


def _references(data: Fields) -> list[DocumentReference]:
    return [
        DocumentReference(kind=r.required_text("kind"), doc_id=r.required_text("doc_id"),
                          date=r.day("date"), line_numbers=r.wholes("line_numbers"))
        for r in data.objects("references")
    ]


def _withholdings(data: Fields) -> list[WithholdingTax]:
    return [
        WithholdingTax(
            amount=w.required_amount("amount"), rate=w.required_amount("rate"),
            kind=w.choice(WithholdingType, "kind") or WithholdingType.NATURAL_PERSON,
            reason=w.text("reason") or "A")
        for w in data.objects("withholdings")
    ]


def _funds(data: Fields) -> list[SocialSecurityFund]:
    return [
        SocialSecurityFund(
            kind=f.required_text("kind"), rate=f.required_amount("rate"),
            amount=f.required_amount("amount"), taxable=f.amount("taxable"),
            vat_rate=f.amount("vat_rate") or Decimal("0"), nature=f.choice(VatNature, "nature"),
            withheld=f.flag("withheld"))
        for f in data.objects("funds")
    ]


def _attachments(data: Fields) -> list[Attachment]:
    return [
        Attachment(filename=a.required_text("filename"), content=a.binary("content_base64"),
                   mime=a.text("mime") or "application/octet-stream",
                   description=a.text("description"))
        for a in data.objects("attachments")
    ]


def _priced(data: Fields) -> dict[str, Any]:
    """The fields an invoice, a quote and a pro forma share."""
    return {
        "number": data.required_text("number"), "date": data.required_day("date"),
        "seller": _party(data.required_object("seller")),
        "buyer": _party(data.required_object("buyer")),
        "lines": [_line(ln) for ln in data.required_objects("lines")],
        "currency": data.text("currency") or "EUR",
        "payments": [_payment(p) for p in data.objects("payments")],
        "payment_terms_note": data.text("payment_terms_note"),
        "allowances_charges": [_allowance(a) for a in data.objects("allowances_charges")],
        "withholdings": _withholdings(data), "funds": _funds(data),
        "stamp_duty": data.amount("stamp_duty"), "rounding": data.amount("rounding"),
        "references": _references(data),
    }


def invoice_from_dict(data: dict) -> Invoice:
    """Build an :class:`Invoice` from the JSON shape.

    :raises ValidationError: a field is missing, of the wrong type or out of its
        list of codes; the message starts with its path (``lines[0].quantity``).
    """
    return _invoice(Fields(data, "invoice", root=True))


def _invoice(data: Fields) -> Invoice:
    return Invoice(
        **_priced(data),
        document_type=data.choice(DocumentType, "document_type") or DocumentType.INVOICE,
        transmission_format=(data.choice(TransmissionFormat, "transmission_format")
                             or TransmissionFormat.PRIVATE),
        causale=data.text("causale"),
        recipient_code=data.text("recipient_code"), recipient_pec=data.text("recipient_pec"),
        attachments=_attachments(data), split_payment=data.flag("split_payment"),
        buyer_reference=data.text("buyer_reference"),
        exigibility=data.choice(VatExigibility, "exigibility"), art73=data.flag("art73"),
        transport=_transport(data.object("transport")),
        variation=data.choice(VariationReason, "variation"),
        variation_event_date=data.day("variation_event_date"),
    )


def invoice_from_json(raw: str | bytes) -> Invoice:
    """:func:`invoice_from_dict` from the text, which may be anything: what is
    not JSON is a :class:`~einvoice.errors.ValidationError` too."""
    return invoice_from_dict(load_json(raw))


# ────────────────────────────────────────────────────────────── encode ──


def _money(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _prune(data: dict) -> dict:
    """Drop empty optionals so the output stays as small as the input was."""
    return {k: v for k, v in data.items() if v not in (None, [], {})}


def _address_to_dict(address: Address | None) -> dict | None:
    if address is None:
        return None
    return _prune({
        "street": address.street, "postcode": address.postcode, "city": address.city,
        "province": address.province, "country": address.country,
    })


def _party_to_dict(party: Party) -> dict:
    out = {f: getattr(party, f) for f in Party.__dataclass_fields__ if f != "address"}
    out["address"] = _address_to_dict(party.address)
    # tax_regime defaults to RF01 for every party but only means anything on the
    # seller; keeping it on the buyer would imply a claim the model never makes.
    return _prune(out)


def _allowance_to_dict(ac: AllowanceCharge) -> dict:
    return _prune({
        "amount": _money(ac.amount), "is_charge": ac.is_charge or None,
        "vat_rate": _money(ac.vat_rate), "reason": ac.reason,
        "percent": _money(ac.percent),
    })


def _line_to_dict(line: LineItem) -> dict:
    return _prune({
        "description": line.description,
        "quantity": _money(line.quantity),
        "unit_price": _money(line.unit_price),
        "vat_rate": _money(line.vat_rate),
        "unit_of_measure": line.unit_of_measure,
        "nature": line.nature.value if line.nature else None,
        "discounts": [_allowance_to_dict(d) for d in line.discounts],
        "article_code": line.article_code,
        "article_code_type": line.article_code_type if line.article_code else None,
        "article_codes": _article_codes_to_list(line.article_codes),
        "period_start": line.period_start.isoformat() if line.period_start else None,
        "period_end": line.period_end.isoformat() if line.period_end else None,
        "exemption_reason": line.exemption_reason,
        "category": line.category.value if line.category else None,
        "management_data": _management_data_to_list(line.management_data),
    })


def _management_data_to_list(items: list[ManagementData]) -> list[dict]:
    return [
        _prune({"kind": d.kind, "text": d.text, "number": _money(d.number),
                "date": d.date.isoformat() if d.date else None})
        for d in items
    ]


def _carrier_to_dict(carrier: Carrier | None) -> dict | None:
    if carrier is None:
        return None
    return _prune({
        "name": carrier.name, "vat_number": carrier.vat_number,
        "country_code": carrier.country_code, "tax_code": carrier.tax_code,
        "address": _address_to_dict(carrier.address),
        "license_number": carrier.license_number,
    })


def _transport_to_dict(t: TransportDetails | None) -> dict | None:
    if t is None:
        return None
    return _prune({
        "reason": t.reason.value, "reason_text": t.reason_text, "by": t.by.value,
        "carrier": _carrier_to_dict(t.carrier), "means": t.means, "packages": t.packages,
        "goods_appearance": t.goods_appearance,
        "gross_weight": _money(t.gross_weight), "net_weight": _money(t.net_weight),
        "weight_unit": t.weight_unit,
        "start": t.start.isoformat() if t.start else None,
        "freight": t.freight.value if t.freight else None, "incoterm": t.incoterm,
        "delivery_address": _address_to_dict(t.delivery_address),
    })


def _references_to_list(refs: list[DocumentReference]) -> list[dict]:
    return [
        _prune({"kind": r.kind, "doc_id": r.doc_id,
                "date": r.date.isoformat() if r.date else None,
                "line_numbers": list(r.line_numbers)})
        for r in refs
    ]


def _payments_to_list(payments: list[Payment]) -> list[dict]:
    return [
        _prune({
            "means": p.means.value,
            "amount": _money(p.amount),
            "due_date": p.due_date.isoformat() if p.due_date else None,
            "condition": p.condition,
            "account": _prune({
                "iban": p.account.iban, "bank_name": p.account.bank_name,
                "holder": p.account.holder, "bic": p.account.bic,
            }) if p.account else None,
        })
        for p in payments
    ]


def _withholdings_to_list(items: list[WithholdingTax]) -> list[dict]:
    return [{"amount": _money(w.amount), "rate": _money(w.rate),
             "kind": w.kind.value, "reason": w.reason} for w in items]


def _funds_to_list(items: list[SocialSecurityFund]) -> list[dict]:
    return [
        _prune({"kind": f.kind, "rate": _money(f.rate), "amount": _money(f.amount),
                "taxable": _money(f.taxable), "vat_rate": _money(f.vat_rate),
                "nature": f.nature.value if f.nature else None,
                "withheld": f.withheld or None})
        for f in items
    ]


def invoice_to_dict(invoice: Invoice) -> dict:
    """Serialize to the JSON shape :func:`invoice_from_dict` reads back."""
    return _prune({
        "number": invoice.number,
        "date": invoice.date.isoformat(),
        "document_type": invoice.document_type.value,
        "currency": invoice.currency,
        "transmission_format": invoice.transmission_format.value,
        "causale": invoice.causale,
        "seller": _party_to_dict(invoice.seller),
        "buyer": _party_to_dict(invoice.buyer),
        "lines": [_line_to_dict(ln) for ln in invoice.lines],
        "payments": _payments_to_list(invoice.payments),
        "recipient_code": invoice.recipient_code,
        "recipient_pec": invoice.recipient_pec,
        "allowances_charges": [_allowance_to_dict(a) for a in invoice.allowances_charges],
        "withholdings": _withholdings_to_list(invoice.withholdings),
        "references": _references_to_list(invoice.references),
        "attachments": [
            _prune({"filename": a.filename,
                    "content_base64": base64.b64encode(a.content).decode("ascii"),
                    "mime": a.mime, "description": a.description})
            for a in invoice.attachments
        ],
        "stamp_duty": _money(invoice.stamp_duty),
        "split_payment": invoice.split_payment or None,
        "buyer_reference": invoice.buyer_reference,
        "exigibility": invoice.exigibility.value if invoice.exigibility else None,
        "funds": _funds_to_list(invoice.funds),
        "art73": invoice.art73 or None,
        "rounding": _money(invoice.rounding),
        "payment_terms_note": invoice.payment_terms_note,
        "transport": _transport_to_dict(invoice.transport),
        "variation": invoice.variation.value if invoice.variation else None,
        "variation_event_date": (invoice.variation_event_date.isoformat()
                                 if invoice.variation_event_date else None),
    })


def invoice_to_json(invoice: Invoice, *, indent: int | None = 2) -> str:
    """La fattura come testo JSON. Si rilegge con :func:`invoice_from_json`."""

    return json.dumps(invoice_to_dict(invoice), indent=indent, ensure_ascii=False)


# ─────────────────────────────────────────────── commercial documents ──
#
# The same rules as the invoice shape, plus a ``"kind"`` discriminator: a host
# that stores documents of five kinds in one table reads them back with one
# call. Invoices keep their own shape — ``document_to_dict(invoice)`` is
# ``invoice_to_dict`` with the kind added.


def _priced_to_dict(doc: Quote | ProForma) -> dict[str, Any]:
    return {
        "number": doc.number, "date": doc.date.isoformat(), "currency": doc.currency,
        "seller": _party_to_dict(doc.seller), "buyer": _party_to_dict(doc.buyer),
        "lines": [_line_to_dict(ln) for ln in doc.lines],
        "notes": doc.notes, "payments": _payments_to_list(doc.payments),
        "payment_terms_note": doc.payment_terms_note,
        "allowances_charges": [_allowance_to_dict(a) for a in doc.allowances_charges],
        "withholdings": _withholdings_to_list(doc.withholdings),
        "funds": _funds_to_list(doc.funds),
        "stamp_duty": _money(doc.stamp_duty), "rounding": _money(doc.rounding),
        "references": _references_to_list(doc.references),
    }


def _delivery_line(data: Fields) -> DeliveryLine:
    return DeliveryLine(
        description=data.required_text("description"), quantity=data.required_amount("quantity"),
        unit_of_measure=data.text("unit_of_measure"), article_code=data.text("article_code"),
        unit_price=data.amount("unit_price"), vat_rate=data.amount("vat_rate"),
        nature=data.choice(VatNature, "nature"),
        discounts=[_allowance(d) for d in data.objects("discounts")],
        article_code_type=data.text("article_code_type") or "INTERNO",
        article_codes=_article_codes(data), exemption_reason=data.text("exemption_reason"),
        category=data.choice(ProductCategory, "category"), management_data=_management_data(data),
    )


def _delivery_line_to_dict(line: DeliveryLine) -> dict:
    return _prune({
        "description": line.description, "quantity": _money(line.quantity),
        "unit_of_measure": line.unit_of_measure, "article_code": line.article_code,
        "article_code_type": line.article_code_type if line.article_code else None,
        "article_codes": _article_codes_to_list(line.article_codes),
        "unit_price": _money(line.unit_price), "vat_rate": _money(line.vat_rate),
        "nature": line.nature.value if line.nature else None,
        "discounts": [_allowance_to_dict(d) for d in line.discounts],
        "exemption_reason": line.exemption_reason,
        "category": line.category.value if line.category else None,
        "management_data": _management_data_to_list(line.management_data),
    })


def document_from_dict(data: dict) -> Document:
    """Any document from its JSON shape, chosen by ``"kind"``.

    Without a ``kind`` the object is read as an invoice, which is what every
    JSON this package wrote before 0.10.0 is.
    """
    kind = Fields(data, "document", root=True).choice(DocumentKind, "kind")
    body = Fields(data, kind.value if kind is not None else "invoice", root=True)
    if kind in (None, DocumentKind.INVOICE, DocumentKind.CREDIT_NOTE, DocumentKind.DEBIT_NOTE):
        invoice = _invoice(body)
        if kind is DocumentKind.CREDIT_NOTE and not invoice.document_type.is_credit_note:
            raise ValidationError(
                f"kind 'credit_note' con document_type {invoice.document_type.value}")
        if kind is DocumentKind.DEBIT_NOTE and not invoice.document_type.is_debit_note:
            raise ValidationError(
                f"kind 'debit_note' con document_type {invoice.document_type.value}")
        # A debit note stored before 0.11.0 says kind "invoice": it reads as
        # what its document_type says it is.
        return invoice
    if kind is DocumentKind.QUOTE:
        return Quote(**_priced(body), notes=body.text("notes"), valid_until=body.day("valid_until"))
    if kind is DocumentKind.PROFORMA:
        return ProForma(
            **_priced(body), notes=body.text("notes"), causale=body.text("causale"),
            document_type=body.choice(DocumentType, "document_type") or DocumentType.INVOICE)
    return DeliveryNote(
        number=body.required_text("number"), date=body.required_day("date"),
        seller=_party(body.required_object("seller")), buyer=_party(body.required_object("buyer")),
        lines=[_delivery_line(ln) for ln in body.required_objects("lines")],
        transport=_transport(body.object("transport")) or TransportDetails(),
        currency=body.text("currency") or "EUR", notes=body.text("notes"),
        references=_references(body),
    )


def document_to_dict(document: Document) -> dict:
    """Serialize any document to the shape :func:`document_from_dict` reads."""
    kind = document_kind(document)
    if isinstance(document, Invoice):
        return {"kind": kind.value, **invoice_to_dict(document)}
    if isinstance(document, Quote):
        body = {**_priced_to_dict(document),
                "valid_until": document.valid_until.isoformat() if document.valid_until else None}
    elif isinstance(document, ProForma):
        body = {**_priced_to_dict(document), "document_type": document.document_type.value,
                "causale": document.causale}
    else:
        body = {
            "number": document.number, "date": document.date.isoformat(),
            "currency": document.currency,
            "seller": _party_to_dict(document.seller), "buyer": _party_to_dict(document.buyer),
            "lines": [_delivery_line_to_dict(ln) for ln in document.lines],
            "transport": _transport_to_dict(document.transport),
            "notes": document.notes,
            "references": _references_to_list(document.references),
        }
    return {"kind": kind.value, **_prune(body)}


def document_to_json(document: Document, *, indent: int | None = 2) -> str:
    """Un preventivo, un DDT, uno scontrino… come testo JSON, con il suo ``kind``."""

    return json.dumps(document_to_dict(document), indent=indent, ensure_ascii=False)


def document_from_json(raw: str | bytes) -> Document:
    """:func:`document_from_dict` from the text."""
    return document_from_dict(load_json(raw))


# ── il documento commerciale ───────────────────────────────────────────────


def _tranche_to_dict(payment: ReceiptPayment) -> dict:
    return _prune({"method": payment.method.value, "amount": _money(payment.amount),
                   "count": payment.count, "vat_rate": _money(payment.vat_rate),
                   "reference": payment.reference})


def _tranche(data: Fields) -> ReceiptPayment:
    return ReceiptPayment(
        data.required_choice(PosPaymentMethod, "method"), data.required_amount("amount"),
        count=data.whole("count"), vat_rate=data.amount("vat_rate"),
        reference=data.text("reference"),
    )


def receipt_to_dict(receipt: CommercialDocument) -> dict:
    """Uno scontrino — di vendita, di reso o di annullo — come dizionario JSON.

    Stessa forma e stesse regole di :func:`invoice_to_dict`: importi come
    stringhe, date ISO, niente chiavi vuote. Serve a chi tiene lo scontrino in
    un database e deve poterlo ristampare identico, o farne il reso mesi dopo.
    """
    reference = receipt.refers_to
    return _prune({
        "kind": receipt.kind.value,
        "number": receipt.number,
        "date": receipt.date.isoformat(),
        "lines": [_line_to_dict(line) for line in receipt.lines],
        "payments": [_tranche_to_dict(p) for p in receipt.payments],
        "tips": [_tranche_to_dict(t) for t in receipt.tips],
        "merchant": receipt.merchant or None,
        "merchant_details": list(receipt.merchant_details) or None,
        "rt_serial": receipt.rt_serial,
        "lottery_code": receipt.lottery_code,
        "fiscal": receipt.fiscal,
        "currency": receipt.currency,
        "footer": list(receipt.footer) or None,
        "country": receipt.country,
        "locale": receipt.locale,
        "customer_tax_id": receipt.customer_tax_id,
        "refers_to": _prune({
            "number": reference.number, "date": reference.date.isoformat(),
            "rt_serial": reference.rt_serial, "lottery_code": reference.lottery_code,
        }) if reference is not None else None,
    })


def receipt_from_dict(data: dict) -> CommercialDocument:
    """L'inverso di :func:`receipt_to_dict`.

    :raises ValidationError: un campo obbligatorio manca o non è leggibile.
    """
    return _receipt(Fields(data, "scontrino", root=True))


def _receipt(data: Fields) -> CommercialDocument:
    reference = data.object("refers_to")
    return CommercialDocument(
        number=data.required_text("number"), date=data.required_day("date"),
        lines=[_line(line) for line in data.objects("lines")],
        payments=[_tranche(p) for p in data.objects("payments")],
        tips=[_tranche(t) for t in data.objects("tips")],
        merchant=data.text("merchant") or "", merchant_details=data.texts("merchant_details"),
        rt_serial=data.text("rt_serial"), lottery_code=data.text("lottery_code"),
        fiscal=data.flag("fiscal"), currency=data.text("currency") or "EUR",
        footer=data.texts("footer"), country=data.text("country") or "IT",
        locale=data.text("locale"), kind=data.choice(ReceiptKind, "kind") or ReceiptKind.SALE,
        refers_to=ReceiptReference(
            number=reference.required_text("number"), date=reference.required_day("date"),
            rt_serial=reference.text("rt_serial"), lottery_code=reference.text("lottery_code"),
        ) if reference is not None else None,
        customer_tax_id=data.text("customer_tax_id"),
    )


# ── buoni corrispettivo e caparre (0.12.0) ─────────────────────────────────
#
# Ciò che un prodotto tiene in archivio oltre ai documenti: il buono venduto
# (per riscattarlo mesi dopo), la caparra incassata, la sua restituzione o
# trattenuta. Stesse regole di sopra: importi come stringhe, date ISO, enum
# come codice, niente chiavi vuote.


def voucher_to_dict(voucher: Any) -> dict:
    """Un :class:`~einvoice.vouchers.Voucher` come dizionario JSON."""
    return _prune({
        "code": voucher.code, "kind": voucher.kind.value,
        "face_value": _money(voucher.face_value), "issued_on": voucher.issued_on.isoformat(),
        "expires_on": voucher.expires_on.isoformat() if voucher.expires_on else None,
        "vat_rate": _money(voucher.vat_rate),
        "nature": voucher.nature.value if voucher.nature else None,
        "description": voucher.description, "price": _money(voucher.price),
        "currency": voucher.currency,
    })


def voucher_from_dict(data: dict) -> Any:
    """L'inverso di :func:`voucher_to_dict`."""
    from .vouchers import Voucher, VoucherKind

    fields = Fields(data, "buono", root=True)
    return Voucher(
        code=fields.required_text("code"), kind=fields.required_choice(VoucherKind, "kind"),
        face_value=fields.required_amount("face_value"),
        issued_on=fields.required_day("issued_on"), expires_on=fields.day("expires_on"),
        vat_rate=fields.amount("vat_rate"), nature=fields.choice(VatNature, "nature"),
        description=fields.text("description"), price=fields.amount("price"),
        currency=fields.text("currency") or "EUR",
    )


def deposit_to_dict(record: Any) -> dict:
    """Una caparra o un acconto, la sua restituzione o la sua trattenuta.

    Il campo ``record`` dice quale: ``deposit``, ``refund``, ``forfeit``. Il
    documento fiscale di una trattenuta (la nota di credito o il reso
    dell'acconto) viaggia dentro, con la sua forma.
    """
    from .deposits import Deposit, DepositForfeit, DepositRefund

    if isinstance(record, Deposit):
        return _prune({
            "record": "deposit", "number": record.number, "date": record.date.isoformat(),
            "amount": _money(record.amount), "kind": record.kind.value,
            "method": record.method.value if record.method else None, "payer": record.payer,
            "refers_to": record.refers_to, "description": record.description,
            "currency": record.currency, "merchant": record.merchant or None,
            "merchant_details": list(record.merchant_details) or None,
            "country": record.country, "locale": record.locale,
        })
    if isinstance(record, DepositRefund):
        return _prune({
            "record": "refund", "number": record.number, "date": record.date.isoformat(),
            "deposit_number": record.deposit_number,
            "deposit_date": record.deposit_date.isoformat(),
            "returned": _money(record.returned), "damages": _money(record.damages),
            "method": record.method.value if record.method else None, "reason": record.reason,
            "currency": record.currency,
        })
    if isinstance(record, DepositForfeit):
        document = record.document
        return _prune({
            "record": "forfeit", "number": record.number, "date": record.date.isoformat(),
            "deposit_number": record.deposit_number,
            "deposit_date": record.deposit_date.isoformat(),
            "amount": _money(record.amount), "kind": record.kind.value,
            "out_of_scope": record.out_of_scope, "reason": record.reason,
            "currency": record.currency,
            "document": (document_to_dict(document) if isinstance(document, Invoice)
                         else {"receipt": receipt_to_dict(document)} if document is not None
                         else None),
        })
    raise TypeError(f"{type(record).__name__}: non è una caparra né un acconto")


def deposit_from_dict(data: dict) -> Any:
    """L'inverso di :func:`deposit_to_dict`."""
    record = Fields(data, "caparra", root=True).text("record") or "deposit"
    readers = {"deposit": _deposit, "refund": _refund, "forfeit": _forfeit}
    if record not in readers:
        raise ValidationError(f"caparra: record {shown_code(record)} non valido ({', '.join(readers)})")
    return readers[record](data)


def _deposit(data: dict) -> Any:
    from .deposits import Deposit, DepositKind

    fields = Fields(data, "caparra", root=True)
    return Deposit(
        number=fields.required_text("number"), date=fields.required_day("date"),
        amount=fields.required_amount("amount"),
        kind=fields.required_choice(DepositKind, "kind"),
        method=fields.choice(PosPaymentMethod, "method"), payer=fields.text("payer"),
        refers_to=fields.text("refers_to"), description=fields.text("description"),
        currency=fields.text("currency") or "EUR", merchant=fields.text("merchant") or "",
        merchant_details=fields.texts("merchant_details"),
        country=fields.text("country") or "IT", locale=fields.text("locale"),
    )


def _refund(data: dict) -> Any:
    from .deposits import DepositRefund

    fields = Fields(data, "restituzione", root=True)
    return DepositRefund(
        number=fields.required_text("number"), date=fields.required_day("date"),
        deposit_number=fields.required_text("deposit_number"),
        deposit_date=fields.required_day("deposit_date"),
        returned=fields.required_amount("returned"),
        damages=fields.amount("damages") or Decimal("0.00"),
        method=fields.choice(PosPaymentMethod, "method"), reason=fields.text("reason"),
        currency=fields.text("currency") or "EUR",
    )


def _forfeit(data: dict) -> Any:
    from .deposits import DepositForfeit, DepositKind

    fields = Fields(data, "trattenuta", root=True)
    document: Invoice | CommercialDocument | None = None
    if (inner := fields.object("document")) is not None and "receipt" in inner:
        document = _receipt(inner.required_object("receipt"))
    elif inner is not None:
        found = document_from_dict(data["document"])
        if not isinstance(found, Invoice):
            raise ValidationError("trattenuta: il documento deve essere una nota di credito")
        document = found
    return DepositForfeit(
        number=fields.required_text("number"), date=fields.required_day("date"),
        deposit_number=fields.required_text("deposit_number"),
        deposit_date=fields.required_day("deposit_date"),
        amount=fields.required_amount("amount"),
        kind=fields.required_choice(DepositKind, "kind"),
        out_of_scope=fields.flag("out_of_scope"), document=document,
        reason=fields.text("reason"), currency=fields.text("currency") or "EUR",
    )


__all__ += ["voucher_to_dict", "voucher_from_dict", "deposit_to_dict", "deposit_from_dict"]
