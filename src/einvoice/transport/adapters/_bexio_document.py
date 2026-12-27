"""La fattura come la riceve bexio, e ciò che da lì non passa.

bexio non prende un file: ``POST /2.0/kb_invoice`` riceve i dati, ne fa una bozza e scrive lui il PDF. Qui:

* ciò che la richiesta non sa portare è rifiutato per nome (:func:`require_portable`);
* aliquote, unità e modi di pagamento viaggiano col numero che hanno nell'account: si scelgono fra quelli che
  l'account ha, e dove non si capisce quale lo dice chi chiama;
* ciò che si deve leggere e non ha un campo (ordine, contratto, codice articolo, periodo) va nei testi;
* la bozza si confronta con la fattura prima di emetterla (:func:`differences`).

Fonte, letta il 2026-12-26: https://docs.bexio.com/ (Invoices, Contacts, Taxes, Units, Payment Types).
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any

from ...enums import DocumentType, PaymentMeans
from ...errors import ProviderConfigError, ValidationError
from ...models import Invoice, LineItem, Party, Payment
from ...money import D, q2

__all__ = ["address_lines", "amount_of", "contact_names", "differences", "invoice_data", "pick_payment_type",
           "pick_tax", "pick_unit", "reference_of", "require_portable", "tax_key", "texts", "unit_key", "untaxed"]

#: «6 is the maximum amount of decimals you can put after the . in a price or amount field».
_MAX_DECIMALS = 6
#: ``api_reference``: ``maxLength: 80``.
_MAX_REFERENCE = 80
#: ``mwst_type``: i prezzi sono senza IVA, o la fattura non ne ha.
_NET, _WITHOUT_TAX = 1, 2
_PIECES = frozenset({"C62", "H87", "EA"})
#: Le unità che la pagina usa negli esempi.
_UNITS = {"HUR": "h", "KGM": "kg"}
#: Il modo di pagamento che la pagina usa nell'esempio.
_CASH = "Cash"
#: Quanto un'IVA non arrotondata può distare da un'altra calcolata riga per riga.
_TAX_MARGIN = Decimal("0.01")
_LABELS = {
    "de": {"order": "Bestellung", "contract": "Vertrag", "invoice": "Rechnung", "ddt": "Lieferschein"},
    "fr": {"order": "Commande", "contract": "Contrat", "invoice": "Facture", "ddt": "Bulletin de livraison"},
    "it": {"order": "Ordine", "contract": "Contratto", "invoice": "Fattura", "ddt": "Bolla di consegna"},
    "en": {"order": "Order", "contract": "Contract", "invoice": "Invoice", "ddt": "Delivery note"}}


# ── ciò che da qui non passa ───────────────────────────────────────────────


def _decimals(value: Decimal) -> int:
    return max(0, -int(value.normalize().as_tuple().exponent))


def _partial(invoice: Invoice, payment: Payment) -> bool:
    return payment.amount is not None and payment.amount != invoice.total_payable()


def _dropped(invoice: Invoice) -> list[str]:
    """Ciò che la fattura porta e che da qui non arriverebbe, per nome."""
    lines, discounts = invoice.lines, invoice.allowances_charges
    found = (
        # «Currently Credit Notes are not available».
        (f"tipo documento {invoice.document_type.value}", invoice.document_type is not DocumentType.INVOICE),
        ("maggiorazioni", any(d.is_charge for d in discounts) or any(
            d.is_charge for line in lines for d in line.discounts)),
        ("uno sconto di documento su righe con IVA diversa", bool(discounts) and (
            len({tax_key(line) for line in lines}) > 1
            or any(d.vat_rate not in (None, lines[0].vat_rate) for d in discounts))),
        ("ritenuta", bool(invoice.withholdings)),
        ("cassa previdenziale", bool(invoice.funds)),
        ("bollo", bool(invoice.stamp_duty)),
        ("allegati", bool(invoice.attachments)),
        ("dati di trasporto", invoice.transport is not None),
        ("articolo 73", invoice.art73),
        ("un'esigibilità IVA che non è quella immediata", invoice.resolved_exigibility() != "I"),
        ("altri dati gestionali", any(line.management_data for line in lines)),
        ("riferimenti a singole righe", any(reference.line_numbers for reference in invoice.references)),
        ("riferimenti che non sono ordini, contratti, fatture o documenti di trasporto", any(
            reference.kind not in _LABELS["en"] for reference in invoice.references)),
        ("più scadenze di pagamento", len(invoice.payments) > 1),
        ("un pagamento parziale", any(_partial(invoice, payment) for payment in invoice.payments)),
        ("prezzi o quantità con più di sei decimali", any(
            max(_decimals(line.unit_price), _decimals(line.quantity)) > _MAX_DECIMALS for line in lines)),
        ("un numero troppo lungo", len(reference_of(invoice)) > _MAX_REFERENCE),
    )
    return [label for label, present in found if present]


def require_portable(invoice: Invoice) -> None:
    """:raises ValidationError: la fattura porta qualcosa che bexio non riceve."""
    lost = _dropped(invoice)
    if lost:
        raise ValidationError(
            f"bexio: il documento porta {', '.join(lost)}, che la sua API non riceve: la fattura emessa sarebbe "
            "un'altra. Serve un canale che prenda la fattura già scritta.")


# ── ciò che si sceglie fra quello che l'account ha ─────────────────────────


def _only(what: str, key: str, found: Iterable[Mapping[str, Any]], listed: Iterable[Mapping[str, Any]], *,
          knob: str, shown: str = "name") -> int:
    """Il numero della sola voce trovata.

    :raises ProviderConfigError: non ce n'è una, o ce n'è più d'una. Dice quali ha l'account.
    """
    ids = [int(entry["id"]) for entry in found]
    if len(ids) == 1:
        return ids[0]
    known = "; ".join(f"{entry.get(shown) or '?'} = {entry.get('id')}" for entry in listed)
    why = "nell'account ce n'è più d'una" if ids else "nell'account non si trova"
    raise ProviderConfigError(f"bexio: {what} {key}: {why}. Indicarla con extra[{knob!r}] = {{{key!r}: numero}}. "
                              f"L'account ha: {known or 'niente'}.")


def tax_key(line: LineItem) -> str:
    """L'aliquota di una riga, com'è in ``tax_ids``: «8.1», «0»."""
    return format(line.vat_rate.normalize() + 0, "f")


def untaxed(invoice: Invoice, chosen: Mapping[str, Any]) -> bool:
    """La fattura è senza IVA: chi vende non ha una partita IVA. A zero per un altro motivo (un'esportazione) ha
    invece un'aliquota sua, che va nella dichiarazione."""
    return not (any(line.vat_rate for line in invoice.lines) or "0" in chosen or invoice.seller.vat_number)


def pick_tax(line: LineItem, taxes: list[dict[str, Any]], chosen: Mapping[str, Any]) -> int:
    """Il numero dell'aliquota di una riga. Due aliquote uguali (beni e servizi, due zeri) sono due voci della
    dichiarazione IVA: quale sia lo sa solo chi vende."""
    key = tax_key(line)
    if key in chosen:
        return int(chosen[key])
    same = [tax for tax in taxes if amount_of(tax.get("value")) == line.vat_rate]
    return _only("l'aliquota", key, same, taxes, knob="tax_ids", shown="display_name")


def unit_key(line: LineItem) -> str:
    """L'unità di misura della riga; vuota per i pezzi, che non si scrivono."""
    unit = (line.unit_of_measure or "").strip()
    return "" if unit.upper() in _PIECES else unit


def pick_unit(unit: str, units: list[dict[str, Any]], chosen: Mapping[str, Any]) -> int:
    """Il numero dell'unità di misura: i nomi sono di chi ha l'account."""
    if unit in chosen:
        return int(chosen[unit])
    same = [one for one in units if one.get("name") in (unit, _UNITS.get(unit.upper()))]
    return _only("l'unità di misura", unit, same, units, knob="unit_ids")


def pick_payment_type(payment: Payment, types: list[dict[str, Any]], chosen: Mapping[str, Any]) -> int:
    """Il numero del modo di pagamento. I nomi sono di chi ha l'account: si riconosce solo quello dell'esempio."""
    key = payment.means.value
    if key in chosen:
        return int(chosen[key])
    same = [one for one in types if payment.means is PaymentMeans.CASH and one.get("name") == _CASH]
    return _only("la modalità di pagamento", key, same, types, knob="payment_type_ids")


# ── il cliente ─────────────────────────────────────────────────────────────


def contact_names(buyer: Party) -> dict[str, Any]:
    """Tipo e nomi di un contatto: ``name_1`` è la ragione sociale, o il cognome di una persona."""
    if buyer.last_name:
        return {"contact_type_id": 2, "name_1": buyer.last_name.strip(), "name_2": (buyer.first_name or "").strip()}
    return {"contact_type_id": 1, "name_1": buyer.display_name().strip()}


def address_lines(buyer: Party) -> str:
    """L'indirizzo com'è sulla fattura, una riga per voce. In fondo la partita IVA, che non ha un campo."""
    address = buyer.postal_address
    abroad = address.country.upper() != "CH"
    town = " ".join(part for part in (address.postcode, address.city, address.province if abroad else "") if part)
    return "\n".join(line for line in (
        buyer.display_name(), buyer.contact_name, address.street, town, address.country.upper() if abroad else "",
        buyer.vat_number) if line)


# ── il corpo della richiesta ───────────────────────────────────────────────


def reference_of(invoice: Invoice) -> str:
    """``api_reference``: il numero e la data, con cui si ritrova la fattura quando la risposta si perde."""
    return f"{invoice.number.strip()} {invoice.date.isoformat()}"


def texts(invoice: Invoice, language: str) -> dict[str, str]:
    """I testi sopra e sotto le righe: la causale coi riferimenti, e le condizioni di pagamento."""
    labels = _LABELS.get(language, _LABELS["en"])
    told = [invoice.causale or ""]
    for reference in invoice.references:
        day = f" ({reference.date:%d.%m.%Y})" if reference.date else ""
        told.append(f"{labels[reference.kind]}: {reference.doc_id}{day}")
    found = {"header": "; ".join(part for part in told if part), "footer": invoice.payment_terms_note or "",
             "reference": invoice.buyer_reference or ""}
    return {name: text for name, text in found.items() if text}


def _number(value: Decimal) -> str:
    """bexio scrive gli importi come testo: «5.000000»."""
    return format(value, "f")


def _described(line: LineItem) -> str:
    """La descrizione, e fra parentesi ciò che la riga dice e che qui non ha un campo."""
    days = [f"{day:%d.%m.%Y}" for day in (line.period_start, line.period_end) if day]
    details = [" - ".join(days), ", ".join(code.value for code in line.all_article_codes()),
               line.exemption_reason or "", *dict.fromkeys(d.reason for d in line.discounts if d.reason)]
    told = "; ".join(part for part in details if part)
    return f"{line.description} ({told})" if told else line.description


def _position(line: LineItem, taxes: Mapping[str, int], units: Mapping[str, int]) -> dict[str, Any]:
    full = line.unit_price * line.quantity
    found: dict[str, Any] = {"type": "KbPositionCustom", "amount": _number(line.quantity), "text": _described(line),
                             "unit_price": _number(line.unit_price)}
    if unit_key(line) in units:
        found["unit_id"] = units[unit_key(line)]
    if tax_key(line) in taxes:
        found["tax_id"] = taxes[tax_key(line)]
    if line.discounts and full:
        percent = -sum((discount.signed for discount in line.discounts), Decimal(0)) / full * 100
        found["discount_in_percent"] = _number(round(percent, _MAX_DECIMALS))
    return found


def invoice_data(invoice: Invoice, *, taxes: Mapping[str, int], units: Mapping[str, int],
                 added: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Le righe, le date e l'IVA di ``POST /2.0/kb_invoice``. Senza ``taxes`` la fattura è senza IVA; ``added``
    sono campi in più per ogni riga."""
    positions = [{**(added or {}), **_position(line, taxes, units)} for line in invoice.lines]
    positions += [{"type": "KbPositionDiscount", "text": discount.reason or "", "is_percentual": False,
                   "value": _number(discount.amount)} for discount in invoice.allowances_charges]
    due = next((payment.due_date for payment in invoice.payments if payment.due_date), None)
    return {
        "mwst_type": _NET if taxes else _WITHOUT_TAX, "mwst_is_net": True,
        "is_valid_from": invoice.date.isoformat(), **({"is_valid_to": due.isoformat()} if due else {}),
        "api_reference": reference_of(invoice), "positions": positions}


# ── il confronto ───────────────────────────────────────────────────────────


def amount_of(value: Any) -> Decimal | None:
    """Un importo di bexio, testo o numero; ``None`` se non lo è."""
    written = str(value if value is not None else "").strip()
    return D(written) if re.fullmatch(r"-?\d+(\.\d+)?", written) else None


def differences(invoice: Invoice, draft: Mapping[str, Any]) -> list[str]:
    """In che cosa la bozza di bexio non è questa fattura. L'IVA di bexio non è arrotondata («1.3706»)."""
    total, tax = amount_of(draft.get("total")), amount_of(draft.get("total_taxes"))
    exact = sum((part.taxable * part.vat_rate / 100 for part in invoice.vat_summary()), Decimal(0))
    checks = (
        ("il numero", str(draft.get("document_nr") or "").strip() == invoice.number.strip()),
        ("la data", str(draft.get("is_valid_from") or "")[:10] == invoice.date.isoformat()),
        (f"il totale ({'illeggibile' if total is None else q2(total)} invece di {invoice.total_document()})",
         total is not None and q2(total) == invoice.total_document()),
        (f"l'IVA ({'illeggibile' if tax is None else q2(tax)} invece di {invoice.tax_total()})",
         tax is not None and abs(tax - exact) <= _TAX_MARGIN))
    return [label for label, same in checks if not same]
