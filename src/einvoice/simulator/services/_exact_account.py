"""L'azienda di prova di Exact Online: le sue voci, ciò che rifiuta, e la fattura che esce dai dati ricevuti.

Le voci, e i valori che possono avere, sono quelli di https://start.exactonline.nl/docs/HlpRestAPIResources.aspx, letta
il 2026-12-26. Si fa il percorso dell'adattatore al contrario, apposta senza usare il suo codice.

Sono nostri, perché le pagine non li dicono: i codici e i nomi delle voci, i testi degli errori, il segno di una nota di
credito guardato sul totale, la scadenza a trenta giorni di una fattura che non ne porta una, l'IVA di una riga presa
com'è arrivata purché il totale sia quello della fattura.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from ...enums import DocumentType, VatNature
from ...models import Address, Invoice, LineItem, Party, Payment
from ._exact_query import ACCOUNTS, FIELDS, FIXED, INVOICES, LINES, PRINTED, WRITABLE

__all__ = ["BOOKED", "OPEN", "account_with", "customer_with", "dated", "entry_in", "invoice_from", "name_for", "stored",
           "why_no_customer", "why_not", "why_not_printed"]

#: ``Status``: «20 = open», «50 = processed».
OPEN, BOOKED = 20, 50
_INVOICE_TYPES = {8020: DocumentType.INVOICE, 8021: DocumentType.CREDIT_NOTE}
_CENT, _DAY = Decimal("0.01"), re.compile(r"\d{4}-\d{2}-\d{2}")
_GUID, _RATE = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"), re.compile(r"\d+(\.\d+)?")

# ── le voci consuete ───────────────────────────────────────────────────────

_COMPANY = {"CustomerName": "Voorbeeld BV", "Description": "Voorbeeld BV", "AddressLine1": "Voorbeeldstraat 1",
            "Postcode": "2628 XJ", "City": "Delft", "Country": "NL"}
#: Chi vende, per la rete, quando l'azienda non dice i suoi numeri: partita IVA e registro.
_NUMBERS = {"NL": ("NL004495445B01", "12345678"), "BE": ("BE0428759497", "0428759497")}
_JOURNALS = (
    {"Code": "20", "Description": "Bank", "Type": 12, "BankAccountIBAN": "NL91ABNA0417164300"},
    {"Code": "60", "Description": "Inkoopboek", "Type": 22},
    {"Code": "70", "Description": "Verkoopboek", "Type": 20, "AllowVariableCurrency": True})
_VAT_CODES = (
    {"Code": "1", "Description": "Btw 9%", "Percentage": 0.09},
    {"Code": "2", "Description": "Btw 21%", "Percentage": 0.21},
    {"Code": "3", "Description": "Btw 21%, inclusief", "Percentage": 0.21, "Type": "I"},
    {"Code": "5", "Description": "Btw 6%", "Percentage": 0.06},
    {"Code": "6", "Description": "Btw 12%", "Percentage": 0.12},
    {"Code": "P2", "Description": "Voorbelasting 21%", "Percentage": 0.21, "VATTransactionType": "P"},
    {"Code": "0", "Description": "Vrijgesteld van btw", "Type": "N", "nature": VatNature.EXEMPT},
    {"Code": "7", "Description": "Btw verlegd", "Percentage": 0.21, "Charged": True,
     "nature": VatNature.REVERSE_CHARGE},
    {"Code": "8", "Description": "Levering binnen de EU", "nature": VatNature.NOT_TAXABLE},
    {"Code": "9", "Description": "Export buiten de EU", "nature": VatNature.NOT_TAXABLE_EXPORT})
#: Le voci dell'azienda. In ``simulated_account`` ogni elenco si dà intero.
_LISTS: dict[str, tuple[dict[str, Any], ...]] = {
    "journals": _JOURNALS, "vat_codes": _VAT_CODES, "accounts": (),
    "items": ({"Code": "DIENST", "Description": "Diensten", "Unit": "st"},),
    "units": ({"Code": "st", "Description": "Stuk", "Type": "O"},
              {"Code": "uur", "Description": "Uur", "Type": "T", "TimeUnit": "hh"}),
    "conditions": ({"Code": "30", "Description": "30 dagen", "PaymentDays": 30},)}
#: Ciò che una voce ha quando chi la scrive non lo dice.
_USUAL: dict[str, dict[str, Any]] = {
    "journals": {"IsBlocked": False, "Currency": "EUR", "AllowVariableCurrency": False},
    "vat_codes": {"Type": "E", "Percentage": 0, "IsBlocked": False, "Charged": False, "VatMargin": 0,
                  "VATTransactionType": "B"},
    "accounts": {"Status": "C", "Blocked": False, "Country": "NL"},
    "items": {"IsSalesItem": True, "IsFractionAllowedItem": True, "Unit": "st", "UnitType": "O"},
    "units": {"Active": True}, "conditions": {}}
#: Unità UN/ECE → la voce consueta.
_UNIT_NAMES = {"C62": "st", "H87": "st", "EA": "st", "HUR": "uur"}
_KNOBS = {"division": None, "numbering": "entry", "next_number": 26700001, "peppol": True, "description_limit": 0}


def name_for(*parts: Any) -> str:
    """Un GUID che dipende solo da ``parts``: la stessa voce ha sempre lo stesso."""
    return str(uuid5(NAMESPACE_URL, "einvoice:exact:" + ":".join(map(str, parts))))


def _coded(code: Any, **more: Any) -> dict[str, Any]:
    """Una voce col suo codice. Un articolo si può indicare anche col suo identificativo."""
    text = str(code or "").strip()
    return {**({"ID": text, "Code": text[:8]} if _GUID.fullmatch(text) else {"Code": text}), **more}


def _taxed_as(key: str) -> dict[str, Any]:
    """Un codice IVA per ``key``: un'aliquota, una categoria EN 16931 o una natura."""
    rate = Decimal(key) if _RATE.fullmatch(key) else Decimal(0)
    nature = next((one for one in VatNature if key in (one.value, one.en16931_category)), VatNature.EXEMPT)
    return {"Description": f"Btw {key}", "Percentage": float(rate / 100), "nature": nature}


def _named_in(extra: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Le voci coi codici scritti in ``extra``: sono di un'azienda vera, e chi l'ha già configurata deve poter
    provare così com'è."""
    def table(knob: str) -> Mapping[Any, Any]:
        given = extra.get(knob)
        return given if isinstance(given, Mapping) else {}

    free = extra.get("item")
    articles = table("item") or {"C62": free}
    return {
        "journals": [_coded(extra.get(knob), Type=kind, AllowVariableCurrency=True) for knob, kind in (
            ("journal", 20), ("credit_journal", 21))],
        "vat_codes": [_coded(code, **_taxed_as(str(key))) for key, code in table("vat_codes").items()],
        "items": [*(_coded(code, Unit=_UNIT_NAMES.get(str(unit), str(unit))) for unit, code in articles.items()),
                  *(_coded(code) for code in table("item_codes").values())],
        "conditions": [_coded(code) for code in table("payment_conditions").values()]}


def _each_once(entries: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Una voce per codice, la prima; senza codice nessuna."""
    found: dict[str, Mapping[str, Any]] = {}
    for entry in entries:
        found.setdefault(str(entry["Code"]).lower(), entry)
    return [entry for code, entry in found.items() if code]


def account_with(given: Mapping[str, Any], extra: Mapping[str, Any]) -> dict[str, Any]:
    """L'azienda, con le voci di ``given`` al posto di quelle consuete: un elenco intero, i soli campi che cambiano in
    ``company``, un valore per il resto. Senza ``given`` è quella consueta, più i codici nominati in ``extra``."""
    named = {} if given else _named_in(extra)
    lists = {name: given.get(name, _each_once([*named.get(name, ()), *usual])) for name, usual in _LISTS.items()}
    found = {name: [{"ID": name_for(name, place), **_USUAL[name], **entry} for place, entry in enumerate(
        entries, 1)] for name, entries in lists.items()}
    for place, customer in enumerate(found["accounts"], 1):
        customer["Code"] = str(customer.get("Code") or place).strip().rjust(18)
    return {**found, "company": {**_COMPANY, **(given.get("company") or {})},
            **{name: given.get(name, value) for name, value in _KNOBS.items()}}


def entry_in(entries: Iterable[Mapping[str, Any]], field: str, value: Any) -> Mapping[str, Any]:
    """La voce con quel valore; vuota se non c'è."""
    wanted = str(value or "").strip().lower()
    return next((one for one in entries if wanted and str(one.get(field) or "").strip().lower() == wanted), {})


def dated(day: date) -> str:
    """Una data come la scrive OData v2: ``/Date(1785369600000)/``."""
    return f"/Date({int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp()) * 1000})/"


# ── ciò che non salva ──────────────────────────────────────────────────────


def _unknown(body: Mapping[str, Any], known: frozenset[str]) -> str:
    return next((f"il campo {name} non esiste, o non si scrive" for name in sorted(set(body) - known)), "")


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _is_day(value: Any) -> bool:
    try:
        return bool(_DAY.fullmatch(str(value))) and date.fromisoformat(str(value)) is not None
    except ValueError:
        return False


def why_no_customer(body: Mapping[str, Any]) -> str:
    """Perché il cliente non si crea; vuoto se si crea."""
    checks = (
        (not str(body.get("Name") or "").strip(), "Name è obbligatorio"),
        (body.get("Status", "A") not in ("A", "S", "P", "C"), "Status è uno fra A, S, P e C"),
        (not re.fullmatch(r"[A-Z]{2}", str(body.get("Country", "NL"))), "Country è un codice di due lettere"),
        (body.get("InvoicingMethod", 1) not in (1, 2, 4, 8, 32), "InvoicingMethod è uno fra 1, 2, 4, 8 e 32"))
    return _unknown(body, WRITABLE[ACCOUNTS]) or next((why for wrong, why in checks if wrong), "")


def customer_with(body: Mapping[str, Any], account: Mapping[str, Any]) -> dict[str, Any]:
    """Il cliente salvato, coi campi che la risposta ha sempre."""
    place = len(account["accounts"]) + 1
    return {**dict.fromkeys(FIELDS[ACCOUNTS]), "Status": "A", "Blocked": False, **body,
            "ID": name_for("accounts", place, body["Name"]), "Code": str(body.get("Code") or place).strip().rjust(18)}


def _wrong_customer(field: str, body: Mapping[str, Any], account: Mapping[str, Any]) -> str:
    if field not in body:
        return "" if field == "InvoiceTo" else f"{field} è obbligatorio"
    found = entry_in(account["accounts"], "ID", body[field])
    return "" if found.get("Status") == "C" and not found["Blocked"] else f"{field} non è un cliente attivo"


def why_not(body: Mapping[str, Any], account: Mapping[str, Any], *, changing: bool = False) -> str:
    """Perché la fattura non si salva; vuoto se si salva. ``changing``: c'è già, e la si cambia."""
    unknown = _unknown(body, WRITABLE[INVOICES] - FIXED if changing else WRITABLE[INVOICES])
    days = next((f"{name} non è una data" for name in ("DueDate", "OrderDate") if name in body and not _is_day(
        body[name])), "")
    if unknown or days or changing:
        return unknown or days
    journal, lines = entry_in(account["journals"], "Code", body.get("Journal")), body.get("SalesInvoiceLines")
    currency = body.get("Currency") or "EUR"
    checks = (
        (journal.get("Type") not in (20, 21) or journal.get("IsBlocked"), "Journal non è un registro delle vendite"),
        (not journal.get("AllowVariableCurrency") and currency != journal.get("Currency"),
         "Currency non è quella del registro"),
        (body.get("Type", 8020) not in _INVOICE_TYPES, "Type è 8020 o 8021"),
        ("PaymentCondition" in body and not entry_in(account["conditions"], "Code", body["PaymentCondition"]),
         "PaymentCondition non esiste"),
        (not isinstance(lines, list) or not lines or not all(isinstance(one, dict) for one in lines),
         "SalesInvoiceLines è obbligatorio"))
    return (next((why for wrong, why in checks if wrong), "")
            or _wrong_customer("OrderedBy", body, account) or _wrong_customer("InvoiceTo", body, account)
            or next((f"riga {place}: {why}" for place, one in enumerate(body["SalesInvoiceLines"], 1)
                     if (why := _wrong_line(one, account))), ""))


def _wrong_line(line: Mapping[str, Any], account: Mapping[str, Any]) -> str:
    item, code = entry_in(account["items"], "ID", line.get("Item")), entry_in(
        account["vat_codes"], "Code", line.get("VATCode"))
    amounts = [name for name in ("Quantity", "UnitPrice", "VATAmountFC") if not _is_number(line.get(name, 0))]
    period = [name for name in ("StartTime", "EndTime") if name in line]
    checks = (
        (not item, "Item non esiste"), (not item.get("IsSalesItem"), "l'articolo non è in vendita"),
        (not code or code["IsBlocked"] or code["VATTransactionType"] == "P", "VATCode non esiste per le vendite"),
        (code.get("Type") == "I", "simulatore: legge solo prezzi senza IVA"),
        (bool(amounts), f"{(amounts or [''])[0]} non è un numero"),
        (len(period) == 1 or not all(_is_day(line[name]) for name in period),
         "StartTime e EndTime sono due date, e vanno insieme"))
    return _unknown(line, WRITABLE[LINES]) or next((why for wrong, why in checks if wrong), "")


def why_not_printed(body: Mapping[str, Any]) -> str:
    """Perché la richiesta di stampa non si legge; vuoto se si legge."""
    flags = [name for name in body if name.startswith("Send") and name != "SenderEmailAddress"]
    checks = (
        (not body.get("InvoiceID"), "InvoiceID è obbligatorio"),
        ("InvoiceDate" in body and not _is_day(body["InvoiceDate"]), "InvoiceDate non è una data"),
        (any(not isinstance(body[name], bool) for name in flags), "una scelta di invio è vero o falso"))
    return _unknown(body, WRITABLE[PRINTED]) or next((why for wrong, why in checks if wrong), "")


# ── ciò che salva ──────────────────────────────────────────────────────────


def _cents(value: Decimal) -> Decimal:
    return value.quantize(_CENT, ROUND_HALF_UP)


def _rate(line: Mapping[str, Any], account: Mapping[str, Any]) -> Decimal:
    """L'aliquota che si espone, come frazione."""
    code = entry_in(account["vat_codes"], "Code", line["VATCode"])
    return Decimal(0) if code["Type"] in ("B", "N") or code["Charged"] else Decimal(str(code["Percentage"]))


def _stored_line(line: Mapping[str, Any], place: int, account: Mapping[str, Any]) -> dict[str, Any]:
    item, rate = entry_in(account["items"], "ID", line["Item"]), _rate(line, account)
    net = _cents(Decimal(str(line.get("Quantity", 1))) * Decimal(str(line.get("UnitPrice", 0))))
    tax = _cents(Decimal(str(line["VATAmountFC"])) if "VATAmountFC" in line else net * rate)
    return {**dict.fromkeys(FIELDS[LINES]), "Quantity": 1, "UnitPrice": 0, **line, "LineNumber": place,
            "ItemCode": item["Code"], "UnitCode": item["Unit"], "VATPercentage": float(rate), "AmountFC": float(net),
            "VATAmountFC": float(tax), "Description": line.get("Description") or item.get("Description") or ""}


def stored(body: Mapping[str, Any], account: Mapping[str, Any],
           day: date) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """La testata e le righe salvate: ciò che è arrivato, i totali, e la data dell'immissione."""
    lines = [_stored_line(one, place, account) for place, one in enumerate(body["SalesInvoiceLines"], 1)]
    net, tax = (sum((Decimal(str(line[name])) for line in lines), Decimal(0)) for name in ("AmountFC", "VATAmountFC"))
    given = {name: value for name, value in body.items() if name != "SalesInvoiceLines"}
    # La scheda di chi ordina può nominare un altro a cui fatturare.
    other = entry_in(account["accounts"], "ID", body["OrderedBy"]).get("InvoiceAccount")
    header = {**dict.fromkeys(FIELDS[INVOICES]), "Type": 8020, "Currency": "EUR",
              "InvoiceTo": other or body["OrderedBy"], **given,
              "Status": OPEN, "InvoiceDate": dated(day), "InvoiceStatusInformation": None,
              "DueDate": dated(date.fromisoformat(body["DueDate"]) if "DueDate" in body else day + timedelta(days=30)),
              "OrderDate": dated(date.fromisoformat(body.get("OrderDate") or day.isoformat())),
              "AmountFC": float(net + tax), "AmountFCExclVat": float(net), "VATAmountFC": float(tax)}
    limit = account["description_limit"]
    return {**header, "Description": (header["Description"] or "")[:limit or None]}, lines


# ── la fattura che ne esce ─────────────────────────────────────────────────


def _day_of(value: Any) -> date:
    """Il giorno dentro ``/Date(…)/``."""
    return datetime.fromtimestamp(int(str(value)[6:-2]) / 1000, UTC).date()


def _seller(company: Mapping[str, Any]) -> Party:
    country = str(company["Country"])
    usual = _NUMBERS.get(country, (None, None))
    return Party(name=company["CustomerName"], country_code=country, vat_number=company.get("VATNumber") or usual[0],
                 registration_number=company.get("ChamberOfCommerceNumber") or usual[1],
                 address=Address(company["AddressLine1"], company["Postcode"], company["City"], country=country))


def _buyer(customer: Mapping[str, Any], country: str) -> Party:
    """Il cliente, con l'indirizzo Peppol che Exact ricava dalla sua scheda. Chi non ne ha uno ne riceve uno di comodo:
    che non sia raggiungibile lo dice Exact quando la fattura si manda."""
    theirs = str(customer.get("Country") or country)
    typed = str(customer.get("PeppolIdentifier") or "")
    number, belgian = customer.get("ChamberOfCommerce") or None, theirs == "BE"
    pairs = (("0190", customer.get("OINNumber")), ("0088", customer.get("GlnNumber")),
             ("0208" if belgian else "0106", number))
    scheme, _, identifier = typed.rpartition(":") if typed else next(
        ((scheme, "", value) for scheme, value in pairs if value), ("0106", "", "12345678"))
    derived = not typed and bool(customer.get("VATNumber"))
    return Party(
        name=customer["Name"], country_code=theirs, vat_number=customer.get("VATNumber") or None,
        email=customer.get("Email") or None, registration_number=number,
        address=Address(str(customer.get("AddressLine1") or "-"), str(customer.get("Postcode") or "-"),
                        str(customer.get("City") or "-"), country=theirs),
        endpoint_scheme=None if derived else scheme or "0106", endpoint_id=None if derived else str(identifier))


def _line(line: Mapping[str, Any], sign: int, account: Mapping[str, Any]) -> LineItem:
    rate, code = _rate(line, account), entry_in(account["vat_codes"], "Code", line["VATCode"])
    unit = {"uur": "HUR"}.get(str(line["UnitCode"]), "C62" if line["UnitCode"] == "st" else line["UnitCode"])
    return LineItem(
        str(line["Description"]), sign * Decimal(str(line["Quantity"])), Decimal(str(line["UnitPrice"])), rate * 100,
        unit_of_measure=unit, nature=None if rate else code.get("nature", VatNature.EXEMPT),
        exemption_reason=None if rate else str(code["Description"]))


def invoice_from(header: Mapping[str, Any], lines: Iterable[Mapping[str, Any]], account: Mapping[str, Any]) -> Invoice:
    """La fattura descritta da ciò che è salvato.

    :raises ValueError: il segno, o il totale, non è quello di una fattura di questo tipo.
    """
    kind = _INVOICE_TYPES[header["Type"]]
    sign, total = -1 if kind.is_credit_note else 1, Decimal(str(header["AmountFC"]))
    if total * sign < 0:
        raise ValueError("una nota di credito ha importi negativi, una fattura positivi")
    company = account["company"]
    invoice = Invoice(
        number=str(header["InvoiceNumber"] or account["next_number"]), date=_day_of(header["InvoiceDate"]),
        document_type=kind, seller=_seller(company), currency=str(header["Currency"]),
        buyer=_buyer(entry_in(account["accounts"], "ID", header["InvoiceTo"]), str(company["Country"])),
        lines=[_line(one, sign, account) for one in lines], causale=header["Description"] or None,
        buyer_reference=header["YourRef"] or None, payments=[Payment(due_date=_day_of(header["DueDate"]))])
    if invoice.total_document() * sign != total:
        raise ValueError(f"l'IVA delle righe fa {total}, e quella della fattura {invoice.total_document() * sign}")
    return invoice
