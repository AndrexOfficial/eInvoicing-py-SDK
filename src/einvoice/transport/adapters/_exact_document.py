"""La fattura come la riceve Exact Online, e ciò che da lì non passa.

Exact non prende un file: ``POST salesinvoice/SalesInvoices`` riceve i dati, e il documento lo scrive lui quando la
fattura si stampa. Qui:

* ciò che la richiesta non sa portare è rifiutato per nome (:func:`require_portable`);
* ciò che si deve leggere e non ha un campo (numero e data, causale, contratto, sconti, periodo) va nei testi;
* una nota di credito ha le quantità negative;
* l'IVA si manda già calcolata: è quella della fattura, divisa fra le righe;
* la fattura creata si confronta con quella di partenza prima di stamparla (:func:`differences`).

Fonti, lette il 2026-12-26: https://start.exactonline.nl/docs/HlpRestAPIResourcesDetails.aspx alle voci
``SalesInvoiceSalesInvoices`` e ``SalesInvoiceSalesInvoiceLines``. Il segno delle note di credito è quello di
``GAccountAmountFC`` («in case of a credit invoice the amount should have negative value»).
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any

from ...enums import DocumentType
from ...errors import ValidationError
from ...models import DocumentReference, Invoice, LineItem, Payment
from ...money import q2
from ._exact_odata import amount_of, day_of

__all__ = ["OTHER_TEXT", "bare", "compact", "differences", "header_differences", "header_of", "is_ours", "lines_of",
           "other_number", "reference_of", "require_portable", "spaced"]

#: ``Type``: «8020 - Sales invoices, 8021 - Sales credit note».
_KINDS = {DocumentType.INVOICE: 8020, DocumentType.CREDIT_NOTE: 8021}
_LABELS = {"order": "Order", "contract": "Contract", "invoice": "Invoice", "ddt": "Delivery note"}
_MARK = "Ref. "
#: Come si chiama, fra le differenze, una descrizione che non è quella della fattura.
OTHER_TEXT = "la descrizione"
#: I decimali di un prezzo ricavato dal totale della riga: su un milione di pezzi non spostano un centesimo.
_PRICE_DECIMALS = 8
#: Quanto un ``Double`` può distare dal numero mandato.
_DOUBLE_MARGIN = Decimal("0.000001")


def spaced(text: str | None) -> str:
    """``text`` su una riga sola, con uno spazio fra le parole."""
    return " ".join((text or "").split())


def bare(told: object) -> str:
    """Un messaggio senza il punto in fondo, da mettere dentro un altro."""
    return spaced(str(told)).rstrip(".")


def compact(value: Any) -> str:
    """Un codice per il confronto: maiuscole, senza spazi né segni."""
    return "".join(sign for sign in str(value or "").upper() if sign.isalnum())


# ── ciò che da qui non passa ───────────────────────────────────────────────


def _partial(invoice: Invoice, payment: Payment) -> bool:
    return payment.amount is not None and payment.amount != invoice.total_payable()


def _orders(invoice: Invoice) -> list[DocumentReference]:
    return [reference for reference in invoice.references if reference.kind == "order"]


def _dropped(invoice: Invoice) -> list[str]:
    """Ciò che la fattura porta e che da qui non arriverebbe, per nome."""
    orders = {spaced(order.doc_id) for order in _orders(invoice)}
    asked = spaced(invoice.buyer_reference)
    found = (
        (f"tipo documento {invoice.document_type.value}", invoice.document_type not in _KINDS),
        ("sconti o maggiorazioni sul totale", bool(invoice.allowances_charges)),
        ("ritenuta", bool(invoice.withholdings)),
        ("cassa previdenziale", bool(invoice.funds)),
        ("bollo", bool(invoice.stamp_duty)),
        ("arrotondamento", bool(invoice.rounding)),
        ("allegati", bool(invoice.attachments)),
        ("dati di trasporto", invoice.transport is not None),
        ("articolo 73", invoice.art73),
        ("un'esigibilità IVA che non è quella immediata", invoice.resolved_exigibility() != "I"),
        ("altri dati gestionali", any(line.management_data for line in invoice.lines)),
        ("riferimenti a singole righe", any(reference.line_numbers for reference in invoice.references)),
        ("riferimenti che non sono ordini, contratti, fatture o documenti di trasporto", any(
            reference.kind not in _LABELS for reference in invoice.references)),
        ("più ordini", len(orders) > 1),
        # ``YourRef`` è uno solo, e vale per tutti e due.
        ("un riferimento del cliente diverso dal numero d'ordine", bool(asked and orders) and orders != {asked}),
        ("più scadenze di pagamento", len(invoice.payments) > 1),
        ("un pagamento parziale", any(_partial(invoice, payment) for payment in invoice.payments)),
        ("un importo su una riga senza quantità", any(line.total and not line.quantity for line in invoice.lines)),
    )
    return [label for label, present in found if present]


def require_portable(invoice: Invoice) -> None:
    """:raises ValidationError: la fattura porta qualcosa che Exact non riceve."""
    lost = _dropped(invoice)
    if lost:
        raise ValidationError(
            f"exact: il documento porta {', '.join(lost)}, che la sua API non riceve: la fattura registrata sarebbe "
            "un'altra. Serve un canale che prenda la fattura già scritta.")


# ── i testi ────────────────────────────────────────────────────────────────


def _plain(value: Decimal) -> str:
    """Un numero senza zeri in fondo: «10», «8.1»."""
    return format(value.normalize() + 0, "f")


def reference_of(invoice: Invoice) -> str:
    """L'inizio di ``Description``: numero e data, con cui si ritrova la fattura quando la risposta si perde."""
    return f"{_MARK}{spaced(invoice.number)} ({invoice.date.isoformat()})"


def _referred(reference: DocumentReference) -> str:
    day = f" ({reference.date.isoformat()})" if reference.date else ""
    return f"{_LABELS[reference.kind]}: {reference.doc_id}{day}"


def _adjusted(line: LineItem) -> list[str]:
    """Sconti e maggiorazioni della riga. Sono già nel prezzo che si manda: qui si dice da quale si parte."""
    told = [f"Price {_plain(line.unit_price)}"] if line.discounts else []
    for discount, percent in zip(line.discounts, line.discount_percentages(), strict=True):
        size = str(q2(discount.amount)) if percent is None else f"{_plain(percent)}%"
        told.append(spaced(f"{'Charge' if discount.is_charge else 'Discount'} {size} {discount.reason or ''}"))
    return told


def _described(line: LineItem, item_code: str) -> str:
    """La descrizione, e fra parentesi ciò che la riga dice e che qui non ha un campo. Il codice che l'articolo ha
    già in Exact non si ripete."""
    days = [day.isoformat() for day in (line.period_start, line.period_end) if day]
    codes = [code.value for code in line.all_article_codes() if compact(code.value) != compact(item_code)]
    details = [" - ".join(days), ", ".join(codes), line.exemption_reason or "", *_adjusted(line)]
    told = "; ".join(part for part in details if part)
    return spaced(f"{line.description} ({told})" if told else line.description)


# ── il corpo della richiesta ───────────────────────────────────────────────


def _sign(invoice: Invoice) -> int:
    return -1 if invoice.document_type.is_credit_note else 1


def _due(invoice: Invoice) -> date | None:
    return next((payment.due_date for payment in invoice.payments if payment.due_date), None)


def header_of(invoice: Invoice) -> dict[str, Any]:
    """Tipo, valuta, date e testi di ``POST salesinvoice/SalesInvoices``."""
    order, due = next(iter(_orders(invoice)), None), _due(invoice)
    told = [reference_of(invoice), spaced(invoice.causale), *(
        _referred(reference) for reference in invoice.references if reference.kind != "order"),
        spaced(invoice.payment_terms_note)]
    found = {
        "Type": _KINDS[invoice.document_type], "Currency": invoice.currency,
        "Description": spaced("; ".join(part for part in told if part)),
        "YourRef": spaced(invoice.buyer_reference or (order.doc_id if order else "")),
        "OrderDate": order.date.isoformat() if order and order.date else "",
        "DueDate": due.isoformat() if due else ""}
    return {name: value for name, value in found.items() if value}


def _taxes(invoice: Invoice) -> list[Decimal]:
    """L'IVA di ogni riga. La somma è quella della fattura, che si calcola sul totale di ogni aliquota: si arrotonda
    il totale progressivo e non la riga."""
    taxable: dict[tuple[Decimal, Any], Decimal] = {}
    found = []
    for line in invoice.lines:
        rate = q2(line.vat_rate)
        before = taxable.get((rate, line.nature), Decimal(0))
        after = taxable[rate, line.nature] = before + line.total
        found.append(q2(after * rate / 100) - q2(before * rate / 100))
    return found


def _priced(line: LineItem) -> tuple[Decimal, Decimal]:
    """Quantità e prezzo netto. Lo sconto sta nel prezzo; un prezzo negativo passa alla quantità, perché una fattura
    elettronica non ne ammette (EN 16931, BR-27)."""
    price = line.unit_price
    if line.discounts and line.quantity:
        price = round(line.total / line.quantity, _PRICE_DECIMALS)
    return (-line.quantity, -price) if price < 0 else (line.quantity, price)


def lines_of(invoice: Invoice, items: Sequence[Mapping[str, Any]], vat_codes: Sequence[str],
             added: Mapping[str, Any]) -> list[dict[str, Any]]:
    """``SalesInvoiceLines``. ``items`` e ``vat_codes`` danno, riga per riga, l'articolo e il codice IVA dell'azienda;
    ``added`` sono campi in più per ogni riga."""
    sign, found = _sign(invoice), []
    for line, item, vat_code, tax in zip(invoice.lines, items, vat_codes, _taxes(invoice), strict=True):
        quantity, price = _priced(line)
        sent = {**added, "Item": item["ID"], "Quantity": sign * quantity, "UnitPrice": price, "VATCode": vat_code,
                "VATAmountFC": sign * tax, "Description": _described(line, str(item.get("Code") or ""))}
        if line.period_start and line.period_end:
            sent |= {"StartTime": line.period_start.isoformat(), "EndTime": line.period_end.isoformat()}
        found.append(sent)
    return found


# ── il confronto ───────────────────────────────────────────────────────────


def is_ours(invoice: Invoice, found: Mapping[str, Any], *, same_number: bool) -> bool:
    """La fattura trovata in Exact è questa: lo dicono numero e data nella descrizione. ``same_number``: la fattura ha
    il numero di Exact, e se è stata rinumerata dopo la creazione lo dicono quello, la data e il totale."""
    if str(found.get("Type")) != str(_KINDS.get(invoice.document_type)):
        return False
    written = str(found.get("Description") or "")
    if written.startswith(reference_of(invoice)):
        return True
    renumbered = same_number and written.startswith(_MARK) and f"({invoice.date.isoformat()})" in written
    return renumbered and not other_number(invoice, found) and (
        amount_of(found.get("AmountFC")) == _sign(invoice) * invoice.total_document())


def other_number(invoice: Invoice, found: Mapping[str, Any]) -> str:
    """Perché il numero della fattura non è quello di Exact; vuoto se è lo stesso."""
    given = str(found.get("InvoiceNumber") or "").strip()
    if given == invoice.number.strip():
        return ""
    return "le ha dato un altro numero" if given else "le darà il numero solo quando la registra"


def _money(label: str, value: Any, wanted: Decimal) -> str:
    """«il totale (120.99 invece di 121.00)»; vuoto se è lo stesso."""
    given = amount_of(value)
    if given is not None and q2(given) == wanted:
        return ""
    return f"{label} ({'illeggibile' if given is None else q2(given)} invece di {wanted})"


def header_differences(invoice: Invoice, found: Mapping[str, Any]) -> list[str]:
    """In che cosa la testata scritta in Exact non è quella di questa fattura."""
    sign, sent = _sign(invoice), header_of(invoice)
    due = _due(invoice)
    checks = [
        _money("il totale", found.get("AmountFC"), sign * invoice.total_document()),
        _money("l'imponibile", found.get("AmountFCExclVat"), sign * invoice.taxable_total()),
        _money("l'IVA", found.get("VATAmountFC"), sign * invoice.tax_total()),
        "la valuta" if found.get("Currency") != invoice.currency else "",
        "la scadenza" if due and day_of(found.get("DueDate")) != due else ""]
    texts = ((OTHER_TEXT, "Description"), ("il riferimento del cliente", "YourRef"))
    checks += [label for label, field in texts if spaced(found.get(field)) != sent.get(field, "")]
    return [told for told in checks if told]


def _line_differences(place: int, line: LineItem, tax: Decimal, sign: int, found: Mapping[str, Any]) -> list[str]:
    quantity, written = amount_of(found.get("Quantity")), amount_of(found.get("UnitPrice"))
    wanted, price = _priced(line)
    checks = [
        _money(f"l'importo della riga {place}", found.get("AmountFC"), sign * line.total),
        _money(f"l'IVA della riga {place}", found.get("VATAmountFC"), sign * tax),
        "" if _close(quantity, sign * wanted) else f"la quantità della riga {place}",
        "" if _close(written, price) else f"il prezzo della riga {place}",
        "" if spaced(found.get("Description")) == _described(line, str(found.get("ItemCode") or "")) else
        f"la descrizione della riga {place}"]
    return [told for told in checks if told]


def _close(value: Decimal | None, wanted: Decimal) -> bool:
    return value is not None and abs(value - wanted) <= _DOUBLE_MARGIN


def differences(invoice: Invoice, header: Mapping[str, Any], lines: Sequence[Mapping[str, Any]]) -> list[str]:
    """In che cosa la fattura scritta in Exact non è questa. Il numero si guarda a parte (:func:`other_number`)."""
    found = header_differences(invoice, header)
    if len(lines) != len(invoice.lines):
        return [*found, f"le righe ({len(lines)} invece di {len(invoice.lines)})"]
    ordered = sorted(lines, key=lambda one: amount_of(one.get("LineNumber")) or Decimal(0))
    for place, (line, tax, one) in enumerate(zip(invoice.lines, _taxes(invoice), ordered, strict=True), start=1):
        found += _line_differences(place, line, tax, _sign(invoice), one)
    return found
