"""La fattura come la riceve SmartBill, e ciò che da lì non passa.

SmartBill non prende un file: ``POST /invoice/v2`` riceve i dati, dà lui il numero e scrive lui la
fattura, l'XML per ANAF compreso. Qui:

* ciò che la richiesta non sa portare è rifiutato per nome (:func:`require_portable`);
* il numero si divide fra la serie dell'account e le cifre (:func:`places_of`);
* ciò che conta e non ha un campo (riferimento dell'acquirente, ordine, contratto, conto, modo e
  condizioni di pagamento) va nelle menzioni, che si leggono sulla fattura. Se SmartBill le metta anche
  nell'XML non lo dice.

Fonti, lette il 2026-12-26: https://api.smartbill.ro/ per i campi e i loro limiti;
https://ajutor.smartbill.ro/article/1005-gestionarea-erorilor-e-factura-datele-furnizorului-si-ale-clientului
per județ, settore e codice fiscale del cliente. Gli județe sono quelli di ISO 3166-2:RO, scritti senza
segni come negli esempi della pagina.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from ...enums import DocumentType, PaymentMeans
from ...errors import ValidationError
from ...formats.en16931 import tax_category
from ...models import Address, DocumentReference, Invoice, LineItem, Party, Payment
from ...money import q2

__all__ = ["Place", "TAX_NAMES", "invoice_body", "nameless", "original_of", "places_of", "require_portable"]

#: ``currency``: le valute che la pagina elenca.
_CURRENCIES = frozenset({
    "RON", "EUR", "USD", "GBP", "CAD", "AUD", "CHF", "TRY", "CZK", "DKK", "HUF", "MDL", "SEK", "NOK", "JPY", "EGP",
    "PLN", "RUB", "AED", "BRL", "CNY", "HRK", "INR", "KRW", "MXN", "NZD", "RSD", "THB", "UAH", "XDR", "ZAR"})
_COUNTIES = {
    "AB": "Alba", "AR": "Arad", "AG": "Arges", "BC": "Bacau", "BH": "Bihor", "BN": "Bistrita-Nasaud",
    "BT": "Botosani", "BR": "Braila", "BV": "Brasov", "B": "Bucuresti", "BZ": "Buzau", "CL": "Calarasi",
    "CS": "Caras-Severin", "CJ": "Cluj", "CT": "Constanta", "CV": "Covasna", "DB": "Dambovita", "DJ": "Dolj",
    "GL": "Galati", "GR": "Giurgiu", "GJ": "Gorj", "HR": "Harghita", "HD": "Hunedoara", "IL": "Ialomita",
    "IS": "Iasi", "IF": "Ilfov", "MM": "Maramures", "MH": "Mehedinti", "MS": "Mures", "NT": "Neamt",
    "OT": "Olt", "PH": "Prahova", "SJ": "Salaj", "SM": "Satu Mare", "SB": "Sibiu", "SV": "Suceava",
    "TR": "Teleorman", "TM": "Timis", "TL": "Tulcea", "VL": "Valcea", "VS": "Vaslui", "VN": "Vrancea",
}
_SECTOR = re.compile(r"sector(?:ul)?\s*([1-6])", re.IGNORECASE)
#: Un codice fiscale romeno, dove altrove c'è il numero del registro (``J40/1234/2020``).
_FISCAL_CODE = re.compile(r"(?:RO)?\d{2,10}", re.IGNORECASE)
#: Le unità degli esempi della pagina. Il nome deve essere quello dell'account, maiuscole comprese.
_UNITS = {"": "buc", "C62": "buc", "H87": "buc", "EA": "buc", "HUR": "ora"}
#: Un cliente senza codice fiscale: la correzione che SmartBill stesso propone per una persona.
_NO_CODE = "-"
#: La cota dell'inversione contabile, nel nome che la pagina usa in ogni account d'esempio.
TAX_NAMES = {"AE": "Taxare inversa"}
_REFERENCES = {"order": "Comanda", "contract": "Contract", "invoice": "Factura"}
_MEANS = {
    PaymentMeans.BANK_TRANSFER: "", PaymentMeans.CASH: "numerar", PaymentMeans.CHEQUE: "CEC",
    PaymentMeans.PROMISSORY_NOTE: "bilet la ordin", PaymentMeans.CARD: "card",
    PaymentMeans.SEPA_DD: "debitare directa SEPA", PaymentMeans.SEPA_DD_CORE: "debitare directa SEPA",
    PaymentMeans.SEPA_DD_B2B: "debitare directa SEPA",
}
#: «Maxim 400 de pozitii pe document», righe di sconto comprese.
_MAX_ENTRIES = 400
#: ``precision``: «Valorile suportate sunt 2, 3 si 4».
_MAX_DECIMALS = 4
_VALUE_DISCOUNT = 1


# ── il numero ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Place:
    """Una fattura in SmartBill: la serie e il numero, con le cifre com'è scritto."""

    series: str
    digits: str

    @property
    def number(self) -> int:
        return int(self.digits)

    @property
    def key(self) -> str:
        """L'identificativo di :meth:`transmit`: ``FCT/0107``."""
        return f"{self.series}/{self.digits}"


def places_of(number: str, series: Iterable[str]) -> list[Place]:
    """Come si legge ``number`` con le serie dell'account: ``"FCT-0107"`` è 107 della serie ``FCT``.
    Prima la serie dal nome più lungo; vuoto se non comincia con nessuna."""
    found = []
    for name in sorted(series, key=len, reverse=True):
        rest = number.strip().removeprefix(name)
        digits = re.fullmatch(r"[ /_.-]?([0-9]{1,18})", rest) if number.strip().startswith(name) else None
        if digits:
            found.append(Place(name, digits[1]))
    return found


# ── ciò che da qui non passa ───────────────────────────────────────────────


def _decimals(value: Decimal) -> int:
    return max(0, -int(value.normalize().as_tuple().exponent))


def _precision(invoice: Invoice) -> int:
    return max([2, *(_decimals(line.unit_price) for line in invoice.lines)])


def _tax(line: LineItem) -> str:
    """L'IVA di una riga: l'aliquota, o la categoria EN 16931 quando è zero."""
    return format(line.vat_rate.normalize() + 0, "f") if line.vat_rate else tax_category(line.vat_rate, line.nature)


def _one_discount(invoice: Invoice) -> bool:
    """Uno sconto di documento è una riga che vale per quelle prima: si capisce solo se è uno, se le
    righe hanno la stessa IVA e se nessuna ne ha uno suo."""
    found, lines = invoice.allowances_charges, invoice.lines
    return not found or (
        len(found) == 1 and not found[0].is_charge and not any(line.discounts for line in lines)
        and len({_tax(line) for line in lines}) == 1 and found[0].vat_rate in (None, lines[0].vat_rate))


def _partial(invoice: Invoice, payment: Payment) -> bool:
    return payment.amount is not None and payment.amount != invoice.total_payable()


def _dropped(invoice: Invoice) -> list[str]:
    """Ciò che la fattura porta e che da qui non arriverebbe, per nome."""
    lines, kinds = invoice.lines, [reference.kind for reference in invoice.references]
    precision = _precision(invoice)
    found = (
        (f"tipo documento {invoice.document_type.value}", invoice.document_type is not DocumentType.INVOICE),
        (f"valuta {invoice.currency}", invoice.currency not in _CURRENCIES),
        ("maggiorazioni di riga", any(d.is_charge for line in lines for d in line.discounts)),
        ("maggiorazioni o più sconti di documento", not _one_discount(invoice)),
        ("ritenuta", bool(invoice.withholdings)),
        ("cassa previdenziale", bool(invoice.funds)),
        ("bollo", bool(invoice.stamp_duty)),
        ("arrotondamento", bool(invoice.rounding)),
        ("allegati", bool(invoice.attachments)),
        ("dati di trasporto", invoice.transport is not None),
        ("articolo 73", invoice.art73),
        ("scissione dei pagamenti", invoice.resolved_exigibility() == "S"),
        ("altri dati gestionali", any(line.management_data for line in lines)),
        ("codici articolo oltre a quello interno", any(
            line.article_codes or (line.article_code and line.article_code_type != "INTERNO") for line in lines)),
        ("più documenti di trasporto", kinds.count("ddt") > 1),
        ("riferimenti a singole righe", any(reference.line_numbers for reference in invoice.references)),
        ("più scadenze di pagamento", len(invoice.payments) > 1),
        ("un pagamento parziale", any(_partial(invoice, p) for p in invoice.payments)),
        ("un modo di pagamento che c'è solo in Italia", any(p.means not in _MEANS for p in invoice.payments)),
        ("prezzi con più di quattro decimali", precision > _MAX_DECIMALS),
        # Con ``precision`` sopra 2 anche le somme hanno più decimali, e il totale sarebbe un altro.
        ("prezzi con più di due decimali su righe che non danno un importo esatto al centesimo",
         2 < precision <= _MAX_DECIMALS and any(_decimals(ln.unit_price * ln.quantity) > 2 for ln in lines)),
        ("più di 400 righe, sconti compresi",
         sum(2 if line.discounts else 1 for line in lines) + len(invoice.allowances_charges) > _MAX_ENTRIES),
    )
    return [label for label, present in found if present]


def require_portable(invoice: Invoice) -> None:
    """Ciò che si può dire della fattura senza chiedere niente a nessuno.

    :raises ValidationError: porta qualcosa che SmartBill non riceve, o al cliente manca ciò che
        e-Factura vuole.
    """
    lost = _dropped(invoice)
    if lost:
        raise ValidationError(
            f"SmartBill: il documento porta {', '.join(lost)}, che la sua API non riceve: la fattura emessa "
            "sarebbe un'altra. Serve un canale che prenda la fattura già scritta (e-Factura di ANAF, un "
            "intermediario).")
    _client(invoice.buyer)


def original_of(invoice: Invoice) -> DocumentReference:
    """La fattura che la nota di credito storna: SmartBill ne storna una, e per intero.

    :raises ValidationError: non ne indica una sola, o porta un testo che lo storno perderebbe.
    """
    found = [reference for reference in invoice.references if reference.kind == "invoice"]
    if len(found) != 1 or found[0].line_numbers:
        raise ValidationError("SmartBill storna una fattura per volta, tutta: la nota di credito deve indicare "
                              "quella sola (DocumentReference di tipo «invoice»), senza numeri di riga.")
    lost = [label for label, present in (
        ("la causale", invoice.causale), ("gli allegati", invoice.attachments),
        ("le condizioni di pagamento", invoice.payment_terms_note),
        ("altri riferimenti", len(invoice.references) > 1 or invoice.buyer_reference)) if present]
    if lost:
        raise ValidationError(f"SmartBill scrive lo storno coi dati della fattura d'origine: {', '.join(lost)} della "
                              "nota di credito andrebbero persi.")
    return found[0]


# ── il corpo della richiesta ───────────────────────────────────────────────


def _written(fields: Mapping[str, Any]) -> dict[str, Any]:
    """``fields`` senza i vuoti."""
    return {name: value for name, value in fields.items() if value not in (None, "")}


def _plain(text: str) -> str:
    """``București`` e ``Bucuresti`` sono lo stesso județ."""
    return "".join(sign for sign in unicodedata.normalize("NFKD", text) if not unicodedata.combining(sign)).casefold()


def _county_and_city(address: Address) -> tuple[str, str]:
    code = (address.province or "").strip()
    known = {_plain(name): name for name in _COUNTIES.values()}
    name = _COUNTIES.get(code.upper().removeprefix("RO-")) or known.get(_plain(code))
    if name is None:
        raise ValidationError("SmartBill: e-Factura non prende una fattura se lo județ del cliente manca o non si "
                              "riconosce. Scriverlo in Address.province col codice ISO 3166-2 (RO-CJ, RO-B).")
    if name != _COUNTIES["B"]:
        return name, address.city
    sector = _SECTOR.fullmatch(address.city.strip())
    if sector is None:
        raise ValidationError("SmartBill: per un cliente di Bucarest la città è il settore (SECTOR1 … SECTOR6), "
                              "altrimenti e-Factura non prende la fattura.")
    return name, f"Sector {sector[1]}"


def _client(buyer: Party) -> dict[str, Any]:
    address = buyer.address or Address("", "", "", country=buyer.country_code)
    country = address.country.upper()
    county, city = _county_and_city(address) if country == "RO" else (address.province or "", address.city)
    registered = (buyer.registration_number or "").strip()
    is_code = _FISCAL_CODE.fullmatch(registered) is not None
    own_code = buyer.normalized_tax_code() if buyer.tax_code else registered if is_code else ""
    return _written({
        "name": buyer.display_name(), "vatCode": buyer.tax_company_id() or own_code or _NO_CODE,
        "isTaxPayer": bool(buyer.vat_number), "regCom": "" if is_code else registered,
        # La richiesta non ha un campo per il codice postale.
        "address": ", ".join(part for part in (address.street, address.postcode) if part),
        "city": city, "county": county, "country": "Romania" if country == "RO" else country,
        "email": buyer.email, "phone": buyer.phone, "contact": buyer.contact_name})


def _tax_name(line: LineItem, names: Mapping[str, str]) -> str | None:
    """Il nome della cota di una riga: per natura, per categoria o per aliquota."""
    keys = (line.nature.value if line.nature else "", _tax(line), "" if line.vat_rate else "0")
    return next((names[key] for key in keys if names.get(key)), None)


def nameless(invoice: Invoice, names: Mapping[str, str]) -> list[str]:
    """Le categorie a zero di cui ``names`` non ha il nome. «La cota 0%, specifica intotdeauna si un
    taxName»: senza, SmartBill mette «Taxare inversa» a qualunque riga."""
    return sorted({_tax(line) for line in invoice.lines if not line.vat_rate and not _tax_name(line, names)})


def _entries(line: LineItem, currency: str, units: Mapping[str, str], names: Mapping[str, str]) -> list[dict[str, Any]]:
    """Una riga, e dopo di lei il suo sconto. Il prezzo non può essere negativo: lo è la quantità."""
    sign, unit = (-1 if line.unit_price < 0 else 1), (line.unit_of_measure or "").strip()
    days = [f"{day:%d.%m.%Y}" for day in (line.period_start, line.period_end) if day]
    common = {"measuringUnitName": units.get(unit) or _UNITS.get(unit.upper(), unit),
              "taxPercentage": line.vat_rate, "taxName": _tax_name(line, names)}
    entry = {"name": line.description, "code": line.article_code,
             "productDescription": f"Perioada: {' - '.join(days)}" if days else "",
             "quantity": line.quantity * sign, "price": line.unit_price * sign, "currency": currency,
             "isTaxIncluded": False, **common}
    value = line.total - q2(line.unit_price * line.quantity)
    reasons = dict.fromkeys(discount.reason for discount in line.discounts if discount.reason)
    return [_written(entry), *([_discount("; ".join(reasons), value, 1, common)] if value else [])]


def _discount(reason: str, value: Decimal, lines: int, common: Mapping[str, Any]) -> dict[str, Any]:
    """Uno sconto in valore sulle ``lines`` righe prima. Senza ``numberOfItems`` SmartBill lo ignora
    e risponde lo stesso di sì."""
    return _written({"name": reason or "Discount", "isDiscount": True, "numberOfItems": lines,
                     "discountType": _VALUE_DISCOUNT, "discountValue": value, **common})


def _products(invoice: Invoice, units: Mapping[str, str], names: Mapping[str, str]) -> list[dict[str, Any]]:
    entries = [entry for line in invoice.lines for entry in _entries(line, invoice.currency, units, names)]
    for allowance in invoice.allowances_charges:  # uno al più: vedi _one_discount
        common = {name: entries[0].get(name) for name in ("measuringUnitName", "taxPercentage", "taxName")}
        entries.append(_discount(allowance.reason or "", -allowance.amount, len(entries), common))
    return entries


def _mentions(invoice: Invoice) -> str:
    """Ciò che si legge sulla fattura e non ha un campo suo."""
    told = [invoice.payment_terms_note]
    if invoice.buyer_reference:
        told.append(f"Referinta cumparatorului: {invoice.buyer_reference}")
    for reference in invoice.references:
        if reference.kind in _REFERENCES:
            told.append(f"{_REFERENCES[reference.kind]}: {_dated(reference)}")
    for payment in invoice.payments:
        if _MEANS[payment.means]:
            told.append(f"Modalitate de plata: {_MEANS[payment.means]}")
        if payment.account is not None:
            account = payment.account
            told.append("Cont: " + ", ".join(
                part for part in (account.iban, account.bic, account.bank_name, account.holder) if part))
    return "; ".join(part for part in told if part)


def _dated(reference: DocumentReference) -> str:
    return reference.doc_id + (f" din {reference.date:%d.%m.%Y}" if reference.date else "")


def invoice_body(invoice: Invoice, place: Place, *, units: Mapping[str, str],
                 names: Mapping[str, str]) -> dict[str, Any]:
    """Il corpo di ``POST /invoice/v2``, senza ``companyVatCode``.

    ``units`` traduce le unità di misura nei nomi dell'account, ``names`` dà il nome delle cote. Gli
    importi sono :class:`~decimal.Decimal` e partono come numeri esatti.
    """
    precision = _precision(invoice)
    delivery = next((_dated(r) for r in invoice.references if r.kind == "ddt"), None)
    return _written({
        "seriesName": place.series, "isDraft": False, "issueDate": invoice.date.isoformat(),
        "dueDate": next((p.due_date.isoformat() for p in invoice.payments if p.due_date), None),
        "currency": invoice.currency, "precision": precision if precision > 2 else None,
        "client": _client(invoice.buyer), "products": _products(invoice, units, names),
        "observations": invoice.causale, "mentions": _mentions(invoice), "aviz": delivery,
        "usePaymentTax": True if invoice.resolved_exigibility() == "D" else None})
