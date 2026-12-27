"""L'account di prova di bexio: le sue voci, ciò che rifiuta, e la fattura che esce dai dati ricevuti.

Le forme sono quelle degli esempi di https://docs.bexio.com/, letta il 2026-12-26. Si fa il percorso
dell'adattatore al contrario, apposta senza usare il suo codice.

Sono nostri, perché la pagina non li dice: i numeri e i nomi delle voci, il rifiuto di un campo che la pagina non
elenca (così un nome sbagliato si vede), i testi degli errori, il totale calcolato sulle righe non arrotondate.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from ...countries import COUNTRY_PROFILES
from ...enums import VatNature
from ...models import Address, AllowanceCharge, Invoice, LineItem, Party, Payment

__all__ = ["account_with", "contact_with", "invoice_from", "matching", "next_number", "stored", "why_not",
           "why_no_contact"]

_CUSTOM, _DISCOUNT = "KbPositionCustom", "KbPositionDiscount"
_POSITIONS = {
    _CUSTOM: {"type", "amount", "unit_id", "account_id", "tax_id", "text", "unit_price", "discount_in_percent",
              "parent_id"},
    _DISCOUNT: {"type", "text", "is_percentual", "value"}}
#: I campi di una fattura che si possono scrivere.
_INVOICE = {
    "document_nr", "title", "contact_id", "contact_sub_id", "user_id", "pr_project_id", "logopaper_id", "language_id",
    "bank_account_id", "currency_id", "payment_type_id", "header", "footer", "mwst_type", "mwst_is_net",
    "show_position_taxes", "is_valid_from", "is_valid_to", "contact_address_manual", "reference", "api_reference",
    "template_slug", "positions"}
_CONTACT = {
    "nr", "contact_type_id", "name_1", "name_2", "salutation_id", "salutation_form", "title_id", "birthday",
    "street_name", "house_number", "address_addition", "postcode", "city", "country_id", "mail", "mail_second",
    "phone_fixed", "phone_fixed_second", "phone_mobile", "fax", "url", "skype_name", "remarks", "language_id",
    "contact_group_ids", "contact_branch_ids", "user_id", "owner_id"}
_NEEDED = ("contact_type_id", "name_1", "user_id", "owner_id")
#: Campo della fattura → elenco dell'account in cui deve esserci quel numero.
_LINKS = {"contact_id": "contacts", "currency_id": "currencies", "bank_account_id": "accounts",
          "payment_type_id": "payment_types", "language_id": "languages"}
_AMOUNT = re.compile(r"-?\d+(\.\d{1,6})?")
#: Quanto si sposta il numero di una voce consueta, se chi chiama ha dato lo stesso a una sua.
_ASIDE = 9000
_UNIT_CODES = {"h": "HUR", "kg": "KGM"}
_EXEMPT, _CENT = 2, Decimal("0.01")
#: La rete del simulatore porta una fattura svizzera su Peppol, che vuole l'indirizzo elettronico di chi riceve. Un
#: contatto di bexio non ne ha uno: questo è di comodo.
_ADDRESS = {"endpoint_scheme": "9927", "endpoint_id": "CHE116281710"}
_LANGUAGES = (("German", "de"), ("French", "fr"), ("Italian", "it"), ("English", "en"))
_COMPANY = {"id": 1, "name": "Beispiel AG", "address": "Musterstrasse 1", "address_nr": "", "postcode": 8640,
            "city": "Rapperswil", "country_id": 1, "country_name": "Switzerland", "ust_id_nr": "", "mwst_nr": ""}
_BANK = {"id": 4, "name": "UBS", "owner": "Beispiel AG", "bank_name": "UBS Switzerland AG",
         "iban_nr": "CH560025025010367101Y", "currency_id": 1, "account_id": 77, "invoice_mode": "qr_invoice",
         "qr_invoice_iban": "CH4431999123000889012", "type": "bank"}
#: ``GET /2.0/kb_item_setting``: l'esempio della pagina sono le offerte; le fatture hanno gli stessi campi.
_SETTINGS = {
    "id": 3, "text": "Invoice", "kb_item_class": "KbInvoice", "enumeration_format": "RE-%nummer%",
    "use_automatic_enumeration": False, "use_yearly_enumeration": False, "next_nr": 1, "nr_min_length": 5,
    "default_time_period_in_days": 30, "default_logopaper_id": 1, "default_language_id": 1,
    "default_client_bank_account_new_id": 4, "default_currency_id": 1, "default_mwst_type": 1,
    "default_mwst_is_net": True, "default_nb_decimals_amount": 2, "default_nb_decimals_price": 2,
    "default_show_position_taxes": False, "default_title": "Rechnung", "default_show_esr_on_same_page": False,
    "default_payment_type_id": 1, "kb_terms_of_payment_template_id": 1, "default_show_total": True}
_OFFERS = {**_SETTINGS, "id": 1, "text": "Quote", "kb_item_class": "KbOffer", "enumeration_format": "AN-%nummer%"}


def _tax(number: Any, rate: float) -> dict[str, Any]:
    return {"id": number, "name": f"lib.model.tax.ch.sales_{rate}.name", "code": f"UN{rate}", "type": "sales_tax",
            "value": rate, "net_tax_value": None, "is_active": True, "display_name": f"{rate:.2f}%"}


def _numbered_in(extra: Mapping[str, Any], usual: Mapping[str, list[dict[str, Any]]],
                 ) -> dict[str, list[dict[str, Any]]]:
    """Le voci coi numeri scritti in ``extra``: sono di un account vero, e chi l'ha già configurato deve poter
    provare così com'è."""
    def table(knob: str) -> dict[str, int]:
        given = extra.get(knob)
        pairs = given.items() if isinstance(given, Mapping) else ()
        return {str(key): int(number) for key, number in pairs if str(number).strip().isdigit()}

    own = {
        "taxes": [_tax(number, float(rate)) for rate, number in table("tax_ids").items() if _AMOUNT.fullmatch(rate)],
        "units": [{"id": number, "name": unit} for unit, number in table("unit_ids").items()],
        "payment_types": [{"id": number, "name": means} for means, number in table("payment_type_ids").items()]}
    fixed = table("extra_fields")
    for field, name in _LINKS.items():
        if field in fixed and usual[name]:
            own.setdefault(name, []).append({**usual[name][0], "id": fixed[field]})
    return own


def _beside(own: list[dict[str, Any]], usual: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Le voci di chi chiama e quelle consuete, ognuna col suo numero."""
    taken = {entry["id"] for entry in own}
    return [*own, *({**entry, "id": entry["id"] + _ASIDE * (entry["id"] in taken)} for entry in usual)]


def account_with(given: Mapping[str, Any], extra: Mapping[str, Any]) -> dict[str, Any]:
    """L'account, con le voci di ``given`` al posto di quelle consuete: un elenco intero, o i soli campi che
    cambiano in ``settings`` e ``company``. Senza ``given`` è quello consueto, più i numeri scritti in ``extra``."""
    usual: dict[str, Any] = {
        "currencies": [{"id": place, "name": name, "round_factor": 0.01} for place, name in enumerate(
            ("CHF", "EUR", "USD", "GBP"), 1)],
        # Le aliquote svizzere in vigore dal 2024, e una a zero.
        "taxes": [_tax(place, rate) for place, rate in enumerate((8.1, 3.8, 2.6, 0), 1)],
        "units": [{"id": 1, "name": "h"}, {"id": 2, "name": "kg"}], "accounts": [_BANK],
        "payment_types": [{"id": 1, "name": "Cash"}], "contacts": [],
        "languages": [{"id": place, "name": name, "iso_639_1": code} for place, (name, code) in enumerate(
            _LANGUAGES, 1)],
        "countries": [{"id": place, "name": profile.name, "name_short": code, "iso3166_alpha2": code,
                       "iso_3166_alpha2": code} for place, (code, profile) in enumerate(COUNTRY_PROFILES.items(), 1)]}
    named = {} if given else _numbered_in(extra, usual)
    found = {name: [dict(entry) for entry in given.get(name, _beside(named.get(name, []), entries))]
             for name, entries in usual.items()}
    return {**found, "company": {**_COMPANY, **(given.get("company") or {})},
            "settings": {**_SETTINGS, **(given.get("settings") or {})}, "offers": dict(_OFFERS),
            "user": {"id": 4, "salutation_type": "male", "firstname": "Rudolph", "lastname": "Smith",
                     "email": "rudolph.smith@example.com", "is_superadmin": True, "is_accountant": False}}


def next_number(settings: Mapping[str, Any]) -> str:
    """Il numero che la numerazione automatica dà adesso."""
    return str(settings["enumeration_format"]).replace(
        "%nummer%", str(settings["next_nr"]).zfill(int(settings["nr_min_length"])))


def matching(entries: Iterable[Mapping[str, Any]], asked: Any, fields: set[str]) -> list[Mapping[str, Any]] | str:
    """Le voci che soddisfano una ricerca, o perché la ricerca non si legge. ``like`` è il criterio di chi non ne
    scrive uno."""
    if not isinstance(asked, list) or not all(isinstance(one, dict) and one.get("field") in fields for one in asked):
        return "The search fields are not supported"
    kept = list(entries)
    for one in asked:
        name, wanted, how = one["field"], str(one.get("value")), one.get("criteria", "like")
        if how not in ("=", "equal", "like"):
            return "Simulatore: legge solo i criteri =, equal e like"
        kept = [entry for entry in kept if (
            wanted.lower() in str(entry.get(name) or "").lower() if how == "like" else str(entry.get(name)) == wanted)]
    return kept


# ── ciò che non salva ──────────────────────────────────────────────────────


def why_no_contact(body: Mapping[str, Any]) -> str:
    """Perché il contatto non si crea; vuoto se si crea."""
    unknown = sorted(set(body) - _CONTACT)
    missing = [name for name in _NEEDED if not body.get(name)]
    if unknown or missing:
        return f"{(unknown or missing)[0]}: {'unknown field' if unknown else 'required'}"
    if (body.get("house_number") or body.get("address_addition")) and not body.get("street_name"):
        return "street_name: required"
    return "" if body["contact_type_id"] in (1, 2) else "contact_type_id: 1 or 2"


def contact_with(body: Mapping[str, Any], number: int) -> dict[str, Any]:
    """Il contatto salvato, coi campi che la risposta ha sempre."""
    return {**dict.fromkeys(sorted(_CONTACT)), **body, "id": number, "is_lead": False}


def why_not(body: Mapping[str, Any], account: Mapping[str, Any]) -> str:
    """Perché la bozza non si salva; vuoto se si salva."""
    positions = body.get("positions")
    if not isinstance(positions, list) or not all(isinstance(one, dict) for one in positions):
        return "positions: a list is expected"
    unknown = sorted(set(body) - _INVOICE)
    automatic, given = account["settings"]["use_automatic_enumeration"], body.get("document_nr")
    checks = (
        (bool(unknown), f"{(unknown or [''])[0]}: unknown field"),
        (automatic and given is not None, "document_nr: can not be used, automatic numbering is activated"),
        (not automatic and not given, "document_nr: required, automatic numbering is deactivated"),
        (body.get("user_id") != account["user"]["id"], "user_id: not found"),
        (body.get("mwst_type") not in (1, _EXEMPT), "Simulatore: scrive solo fatture con prezzi al netto dell'IVA"),
        (len(str(body.get("api_reference") or "")) > 80, "api_reference: 80 characters at most"),
        (not any(one.get("type") == _CUSTOM for one in positions), "positions: at least one is expected"))
    why = next((text for wrong, text in checks if wrong), "") or next(
        (f"{field}: not found" for field, name in _LINKS.items() if field in body and not _entry(
            account[name], body[field])), "")
    return why or next((text for one in positions if (text := _wrong_position(one, body, account))), "")


def _wrong_position(position: Mapping[str, Any], body: Mapping[str, Any], account: Mapping[str, Any]) -> str:
    known = _POSITIONS.get(str(position.get("type")))
    if known is None:
        return "Simulatore: legge solo KbPositionCustom e KbPositionDiscount"
    unknown = sorted(set(position) - known)
    custom = position["type"] == _CUSTOM
    amounts = ("amount", "unit_price") if custom else ("value",)
    taxed = custom and body["mwst_type"] != _EXEMPT
    checks = (
        (bool(unknown), f"{(unknown or [''])[0]}: unknown field"),
        (any(not _AMOUNT.fullmatch(str(position.get(name))) for name in amounts), f"{amounts[-1]}: invalid amount"),
        (not _AMOUNT.fullmatch(str(position.get("discount_in_percent", "0"))), "discount_in_percent: invalid"),
        (taxed and not _entry(account["taxes"], position.get("tax_id")), "tax_id: not found"),
        ("unit_id" in position and not _entry(account["units"], position["unit_id"]), "unit_id: not found"),
        (custom and not str(position.get("text") or "").strip(), "text: required"))
    return next((text for wrong, text in checks if wrong), "")


def _entry(entries: Iterable[Mapping[str, Any]], number: Any) -> Mapping[str, Any]:
    """La voce con quel numero; vuota se non c'è."""
    return next((entry for entry in entries if entry["id"] == number), {})


# ── i conti ────────────────────────────────────────────────────────────────


def _rate(position: Mapping[str, Any], body: Mapping[str, Any], account: Mapping[str, Any]) -> Decimal:
    if body["mwst_type"] == _EXEMPT:
        return Decimal(0)
    return Decimal(str(_entry(account["taxes"], position["tax_id"])["value"]))


def _reduction(position: Mapping[str, Any]) -> Decimal:
    """Quanto lo sconto della riga toglie."""
    full = Decimal(str(position["amount"])) * Decimal(str(position["unit_price"]))
    return full * Decimal(str(position.get("discount_in_percent") or 0)) / 100


def _priced(body: Mapping[str, Any], account: Mapping[str, Any]) -> tuple[dict[Decimal, Decimal], list[Decimal]]:
    """L'imponibile di ogni aliquota, già con gli sconti di documento, e quanto vale ognuno di quelli."""
    nets: dict[Decimal, Decimal] = {}
    for one in body["positions"]:
        if one["type"] == _CUSTOM:
            rate = _rate(one, body, account)
            nets[rate] = nets.get(rate, Decimal(0)) + Decimal(str(one["amount"])) * Decimal(
                str(one["unit_price"])) - _reduction(one)
    before, taken = sum(nets.values(), Decimal(0)), []
    for one in body["positions"]:
        if one["type"] == _DISCOUNT:
            value = Decimal(str(one["value"]))
            taken.append(before * value / 100 if one.get("is_percentual") else value)
    left = 1 - sum(taken, Decimal(0)) / before if before else Decimal(1)
    return {rate: net * left for rate, net in nets.items()}, taken


def _text(value: Decimal, places: str = "0.000001") -> str:
    return format(value.quantize(Decimal(places), ROUND_HALF_UP), "f")


def stored(body: Mapping[str, Any], account: Mapping[str, Any], number: str) -> dict[str, Any]:
    """La bozza salvata: ciò che è arrivato, e i totali. L'IVA non è arrotondata («1.3706»), il totale lo è secondo
    la valuta («19.150000»)."""
    nets, _discounts = _priced(body, account)
    taxes = {rate: net * rate / 100 for rate, net in nets.items() if rate}
    net, tax = sum(nets.values(), Decimal(0)), sum(taxes.values(), Decimal(0))
    step = Decimal(str(_entry(account["currencies"], body.get("currency_id", 1))["round_factor"])) or _CENT
    total = ((net + tax) / step).quantize(Decimal(1), ROUND_HALF_UP) * step
    day = date.fromisoformat(str(body["is_valid_from"]))
    due = str(body.get("is_valid_to") or day + timedelta(days=account["settings"]["default_time_period_in_days"]))
    return {
        **body, "document_nr": number, "is_valid_from": day.isoformat(), "is_valid_to": due,
        "total_gross": _text(net), "total_net": _text(net), "total_taxes": format(tax.normalize() + 0, "f"),
        "total_received_payments": "0.000000", "total_credit_vouchers": "0.000000",
        "total_remaining_payments": _text(total), "total": _text(total),
        "total_rounding_difference": float((total - net - tax).quantize(_CENT, ROUND_HALF_UP)),
        "taxs": [{"percentage": _text(rate, "0.01"), "value": format(value.normalize() + 0, "f")}
                 for rate, value in taxes.items()],
        "contact_address": body.get("contact_address_manual"), "network_link": ""}


# ── la fattura che ne esce ─────────────────────────────────────────────────


def _line(position: Mapping[str, Any], body: Mapping[str, Any], account: Mapping[str, Any]) -> LineItem:
    rate, unit = _rate(position, body, account), str(_entry(account["units"], position.get("unit_id")).get("name", ""))
    taken = _reduction(position).quantize(_CENT, ROUND_HALF_UP)
    return LineItem(
        str(position["text"]), Decimal(str(position["amount"])), Decimal(str(position["unit_price"])), rate,
        unit_of_measure=_UNIT_CODES.get(unit, unit) or None, nature=None if rate else VatNature.EXEMPT,
        exemption_reason=None if rate else "Steuerfrei", discounts=[AllowanceCharge(taken)] if taken else [])


def _buyer(contact: Mapping[str, Any], account: Mapping[str, Any]) -> Party:
    country = str(_entry(account["countries"], contact.get("country_id")).get("name_short") or "CH")
    names = [str(contact.get(name) or "") for name in ("name_2", "name_1")]
    person = contact.get("contact_type_id") == 2
    return Party(
        name=None if person else names[1], first_name=names[0] or None if person else None,
        last_name=names[1] if person else None, country_code=country, email=contact.get("mail") or None,
        address=Address(str(contact.get("street_name") or ""), str(contact.get("postcode") or ""),
                        str(contact.get("city") or ""), country=country), **_ADDRESS)


def invoice_from(draft: Mapping[str, Any], account: Mapping[str, Any]) -> Invoice:
    """La fattura descritta da una bozza salvata.

    :raises ValueError: un valore che non si legge.
    """
    company, (_nets, taken) = account["company"], _priced(draft, account)
    lines = [_line(one, draft, account) for one in draft["positions"] if one["type"] == _CUSTOM]
    invoice = Invoice(
        number=str(draft["document_nr"]), date=date.fromisoformat(draft["is_valid_from"]),
        seller=Party(name=company["name"], vat_number=company["mwst_nr"] or "CHE-116.281.710 MWST", country_code="CH",
                     address=Address(company["address"], str(company["postcode"]), company["city"], country="CH")),
        buyer=_buyer(_entry(account["contacts"], draft["contact_id"]), account), lines=lines,
        currency=str(_entry(account["currencies"], draft.get("currency_id", 1))["name"]),
        causale=draft.get("header") or None, buyer_reference=draft.get("reference") or None,
        payments=[Payment(due_date=date.fromisoformat(draft["is_valid_to"]))],
        allowances_charges=[AllowanceCharge(value.quantize(_CENT, ROUND_HALF_UP), vat_rate=lines[0].vat_rate)
                            for value in taken])
    invoice.rounding = Decimal(draft["total"]).quantize(_CENT) - invoice.total_document() or None
    return invoice
