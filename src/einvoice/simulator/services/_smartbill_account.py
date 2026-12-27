"""L'account di prova di SmartBill: ciò che rifiuta, e la fattura che scrive coi dati ricevuti.

I campi, i limiti e i testi degli errori sono quelli di https://api.smartbill.ro/ (``POST /invoice/v2``),
letta il 2026-12-26. Si fa il percorso dell'adattatore al contrario, apposta senza usare il suo codice.

Sono nostri, perché la pagina non li dice: la categoria IVA dietro il nome di una cota, il rifiuto di un
prezzo negativo e di un paese che non si riconosce, lo storno scritto come nota di credito.
"""
from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from datetime import date
from decimal import Decimal
from typing import Any

from ...countries import COUNTRY_PROFILES
from ...enums import DocumentType, VatExigibility, VatNature
from ...models import Address, DocumentReference, Invoice, LineItem, Party, Payment

__all__ = ["MANY", "TAXES", "day_of", "invoice_from", "storno_of", "unmapped", "wrong_invoice"]

#: ``GET /tax``: le tre dell'esempio, e le due a zero che la pagina nomina.
TAXES: list[dict[str, Any]] = [
    {"name": "Normala", "percentage": 21}, {"name": "Redusa", "percentage": 11},
    {"name": "Taxare inversa", "percentage": 0}, {"name": "SDD", "percentage": 0}, {"name": "SFDD", "percentage": 0}]
_NATURES = {"Taxare inversa": VatNature.REVERSE_CHARGE, "SDD": VatNature.NOT_TAXABLE}
#: L'errore che viaggia con un 410 invece che con un 400.
MANY = "Numarul maxim acceptat de 400 intrari pe document a fost depasit."
_CURRENCIES = ("RON EUR USD GBP CAD AUD CHF TRY CZK DKK HUF MDL SEK NOK JPY EGP PLN RUB AED BRL CNY HRK INR KRW MXN "
               "NZD RSD THB UAH XDR ZAR")
_UNITS = {"buc": "H87", "ora": "HUR", "kg": "KGM"}
#: Il nome di uno județ → il suo codice ISO 3166-2.
_COUNTIES = {
    "Alba": "AB", "Arad": "AR", "Arges": "AG", "Bacau": "BC", "Bihor": "BH", "Bistrita-Nasaud": "BN",
    "Botosani": "BT", "Braila": "BR", "Brasov": "BV", "Bucuresti": "B", "Buzau": "BZ", "Calarasi": "CL",
    "Caras-Severin": "CS", "Cluj": "CJ", "Constanta": "CT", "Covasna": "CV", "Dambovita": "DB", "Dolj": "DJ",
    "Galati": "GL", "Giurgiu": "GR", "Gorj": "GJ", "Harghita": "HR", "Hunedoara": "HD", "Ialomita": "IL",
    "Iasi": "IS", "Ilfov": "IF", "Maramures": "MM", "Mehedinti": "MH", "Mures": "MS", "Neamt": "NT", "Olt": "OT",
    "Prahova": "PH", "Salaj": "SJ", "Satu Mare": "SM", "Sibiu": "SB", "Suceava": "SV", "Teleorman": "TR",
    "Timis": "TM", "Tulcea": "TL", "Valcea": "VL", "Vaslui": "VS", "Vrancea": "VN"}

_TEXT, _NUMBER, _FLAG = (str,), (int, float), (bool,)
_CLIENT: dict[str, Any] = {
    **dict.fromkeys(("name", "vatCode", "regCom", "address", "city", "county", "country", "email", "phone", "contact",
                     "iban", "bank", "code"), _TEXT), "isTaxPayer": _FLAG, "saveToDb": _FLAG}
_PRODUCT: dict[str, Any] = {
    **dict.fromkeys(("name", "code", "productDescription", "measuringUnitName", "currency", "taxName",
                     "warehouseName", "translatedName", "translatedMeasuringUnit"), _TEXT),
    **dict.fromkeys(("quantity", "price", "exchangeRate", "taxPercentage", "numberOfItems", "discountType",
                     "discountValue", "discountPercentage"), _NUMBER),
    **dict.fromkeys(("isService", "isTaxIncluded", "isDiscount", "saveToDb", "useSBProductName"), _FLAG)}
#: I campi di ``InvoiceRequest``: un nome diverso è un errore, e lo è un valore di un altro tipo.
_REQUEST: dict[str, Any] = {
    **dict.fromkeys(("companyVatCode", "seriesName", "issueDate", "dueDate", "currency", "paymentDate", "paymentUrl",
                     "language", "observations", "mentions", "deliveryDate", "issuerName", "issuerCnp", "delegateName",
                     "delegateIdentityCard", "delegateAuto", "aviz"), _TEXT),
    **dict.fromkeys(("exchangeRate", "precision"), _NUMBER),
    **dict.fromkeys(("isDraft", "useStock", "sendEmail", "useIntraCif", "usePaymentTax", "useEstimateDetails"), _FLAG),
    "client": _CLIENT, "products": [_PRODUCT],
    "payment": {"value": _NUMBER, "paymentSeries": _TEXT, "type": _TEXT, "isCash": _FLAG},
    "email": dict.fromkeys(("to", "cc", "bcc"), _TEXT), "estimate": dict.fromkeys(("seriesName", "number"), _TEXT)}


# ── ciò che non prende ─────────────────────────────────────────────────────


def _pieces(value: Any, kind: Any, path: str) -> Iterator[tuple[Any, Any, str]]:
    """Gli oggetti dentro un campo, coi campi che possono avere e il loro percorso."""
    if isinstance(kind, dict):
        yield value, kind, path
    elif isinstance(value, list):
        yield from ((one, kind[0], f"{path}[{place}]") for place, one in enumerate(value))
    else:
        yield value, None, path


def unmapped(body: Any, known: Any = _REQUEST, where: str = "") -> tuple[str, str] | None:
    """Il primo campo che la richiesta non sa leggere: il messaggio e il suo percorso."""
    if not isinstance(body, dict) or known is None:
        return f"Could not map property: {where}.", where
    for name, value in body.items():
        kind, path = known.get(name), f"{where}.{name}" if where else name
        if kind is None:
            return f"Unrecognized property: {name}.", path
        if isinstance(kind, tuple):
            fits = value is None or (isinstance(value, kind) and (kind == _FLAG or not isinstance(value, bool)))
            found = None if fits else (f"Could not map property: {path}.", path)
        else:
            pieces = () if value is None else _pieces(value, kind, path)
            found = next((wrong for piece in pieces if (wrong := unmapped(*piece))), None)
        if found:
            return found
    return None


def day_of(value: Any) -> date | None:
    """Una data ``yyyy-MM-dd``; ``None`` se è scritta in un altro modo."""
    try:
        return date.fromisoformat(value) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(value)) else None
    except ValueError:
        return None


def wrong_invoice(body: Mapping[str, Any]) -> str:
    """Perché SmartBill non emette la fattura, col suo testo; vuoto se la emette."""
    client, entries, currency = body.get("client") or {}, body.get("products") or [], body.get("currency") or "RON"
    checks = (
        (body.get("issueDate") and day_of(body["issueDate"]) is None,
         "Data documentului trebuie sa fie de forma yyyy-MM-dd."),
        (not client.get("country"), "tara trebuie specificata"),
        (not str(client.get("name") or "").strip(), "Client invalid!"),
        (not entries, "invoiceProducts trebuie specificat si trebuie sa contina cel putin un element"),
        (len(entries) > 400, MANY),
        (currency not in _CURRENCIES.split(), "Moneda nu a fost gasita pe server!"),
        (all(entry.get("isDiscount") for entry in entries),
         "Nu poti sa emiti un document care contine doar un discount. Trebuie sa ai si produse / servicii adaugate."))
    return next((why for wrong, why in checks if wrong), "") or next(
        (why for entry in entries if (why := _wrong_entry(entry, currency))), "")


def _wrong_entry(entry: Mapping[str, Any], currency: str) -> str:
    name, rate, by_value = str(entry.get("name") or ""), entry.get("taxPercentage"), entry.get("discountType", 2) == 1
    checks = (
        (not name, "name trebuie specificat pentru fiecare produs"),
        (not entry.get("measuringUnitName"), "measuringUnitName trebuie specificat pentru fiecare produs"),
        (rate is None, f"Trebuie sa setezi o cota tva pentru produsul {name}"),
        (not any(tax["percentage"] == rate and entry.get("taxName") in (None, tax["name"]) for tax in TAXES),
         f"Cota tva a produsului {name} nu a fost gasita pe server!"))
    more = (
        (by_value and entry.get("discountValue") is None,
         "discountValue trebuie specificat pentru fiecare produs de tip discount"),
        (not by_value and not entry.get("discountPercentage"), "Trebuie sa introduceti valoarea procentului!"),
    ) if entry.get("isDiscount") else (
        (entry.get("currency", "RON") != currency,
         "Aveti produse care au pretul in alta moneda decat cea a facturii."),
        ((entry.get("price") or 0) < 0, "Simulatore: price ha un minimo di 0"))
    return next((why for wrong, why in (*checks, *more) if wrong), "")


# ── la fattura che ne esce ─────────────────────────────────────────────────


def _seller(code: str) -> Party:
    """L'azienda dell'account, che la richiesta nomina e basta."""
    digits = re.sub(r"\D", "", code)
    return Party(name="Firma de proba SRL", vat_number=digits if 2 <= len(digits) <= 10 else "99999999",
                 country_code="RO", address=Address("Str. Exemplu 1", "010101", "SECTOR1", "RO-B", country="RO"))


def _country(text: str) -> str:
    """Il codice di un paese scritto col nome o col codice.

    :raises ValueError: non si riconosce.
    """
    names = {profile.name.casefold(): code for code, profile in COUNTRY_PROFILES.items()} | {"romania": "RO"}
    code = names.get(text.strip().casefold()) or text.strip().upper()
    if not re.fullmatch(r"[A-Z]{2}", code):
        raise ValueError("il paese del cliente non si riconosce")
    return code


def _buyer(client: Mapping[str, Any]) -> Party:
    country, payer = _country(str(client["country"])), bool(client.get("isTaxPayer"))
    code = re.sub(r"[\s.-]", "", str(client.get("vatCode") or "")).upper().strip("0")
    city, county = str(client.get("city") or ""), str(client.get("county") or "")
    if country == "RO":
        county = f"RO-{_COUNTIES[county]}" if county in _COUNTIES else county
        city = city.replace(" ", "").upper() if re.fullmatch(r"Sector [1-6]", city) else city
    return Party(
        name=str(client["name"]), country_code=country, vat_number=str(client["vatCode"]) if payer and code else None,
        registration_number=str(client["vatCode"]) if code and not payer else client.get("regCom") or None,
        address=Address(str(client.get("address") or ""), "", city, county or None, country=country),
        email=client.get("email") or None, phone=client.get("phone") or None,
        contact_name=client.get("contact") or None)


def _net(entry: Mapping[str, Any]) -> Decimal:
    price, rate = Decimal(str(entry["price"])), Decimal(str(entry["taxPercentage"]))
    return price / (1 + rate / 100) if entry.get("isTaxIncluded") else price


def _line(entry: Mapping[str, Any], quantity: Decimal, price: Decimal) -> LineItem:
    rate, unit = Decimal(str(entry["taxPercentage"])), str(entry["measuringUnitName"])
    return LineItem(
        str(entry["name"]), quantity, price, rate, unit_of_measure=_UNITS.get(unit, unit),
        # Senza un nome la pagina dice che cosa sceglie: «Taxare inversa».
        nature=None if rate else _NATURES.get(entry.get("taxName") or "Taxare inversa", VatNature.EXEMPT),
        article_code=entry.get("code") or None)


def _lines(entries: list[dict[str, Any]]) -> Iterator[LineItem]:
    """Le righe, con gli sconti come righe in meno: 100 al 21% con −10 dà 108,9."""
    before: list[Decimal] = []
    for entry in entries:
        if not entry.get("isDiscount"):
            quantity, price = Decimal(str(entry.get("quantity") or 0)), _net(entry)
            before.append(quantity * price)
            yield _line(entry, quantity, price)
        elif entry.get("numberOfItems"):  # senza, lo sconto «e ignorat in silentiu»
            percent = Decimal(str(entry.get("discountPercentage") or 0))
            value = Decimal(str(entry["discountValue"])) if entry.get("discountType", 2) == 1 else (
                -sum(before[-int(entry["numberOfItems"]):], Decimal(0)) * percent / 100)
            yield _line(entry, Decimal(-1 if value < 0 else 1), abs(value))


def invoice_from(body: Mapping[str, Any], number: str, today: date) -> Invoice:
    """La fattura descritta dal corpo di ``POST /invoice/v2``.

    :raises ValueError: un valore che non si legge.
    """
    day, due = day_of(body.get("issueDate")) or today, day_of(body.get("dueDate"))
    told = "; ".join(str(body[name]) for name in ("observations", "mentions") if body.get(name))
    delivery = [DocumentReference("ddt", str(body["aviz"]))] if body.get("aviz") else []
    return Invoice(
        number=number, date=day, seller=_seller(str(body["companyVatCode"])), buyer=_buyer(body["client"]),
        lines=list(_lines(body["products"])), currency=str(body.get("currency") or "RON"), causale=told or None,
        payments=[Payment(due_date=due or day)], references=delivery,
        exigibility=VatExigibility.DEFERRED if body.get("usePaymentTax") else None)


def storno_of(original: Invoice, number: str, day: date) -> Invoice:
    """Lo storno di ``original``: tutta, con un altro numero."""
    return Invoice(
        number=number, date=day, seller=original.seller, buyer=original.buyer, lines=original.lines,
        currency=original.currency, document_type=DocumentType.CREDIT_NOTE, exigibility=original.exigibility,
        payment_terms_note="Storno", references=[DocumentReference("invoice", original.number, original.date)])
