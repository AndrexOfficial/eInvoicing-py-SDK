"""L'account di prova di Fatture in Cloud: aliquote, paesi, e la fattura che ne esce.

L'API riceve i dati e scrive lei la FatturaPA. Qui si fa lo stesso percorso
dell'adattatore al contrario, apposta senza usare il suo codice.

Fonti, lette il 2026-12-26: la specifica pubblica
(https://github.com/fattureincloud/openapi-fattureincloud) e le guide
https://developers.fattureincloud.it/docs/guides/invoice-creation/ (gli ``id``
0 = 22% e 21 = escluso art. 15) e
https://developers.fattureincloud.it/docs/guides/invoice-totals/ (i pagamenti
che non tornano). Gli altri ``id`` e i nomi dei paesi sono nostri.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import date
from decimal import Decimal
from typing import Any

from ...countries import COUNTRY_PROFILES
from ...enums import DocumentType, PaymentMeans, TransmissionFormat, VatExigibility, VatNature
from ...models import Address, BankAccount, DocumentReference, Invoice, LineItem, Party, Payment

__all__ = ["COUNTRIES", "SELLER", "VAT_TYPES", "invoice_from", "totals_of", "vat_types_with"]

_RATES = {"22": 0, "10": 3, "5": 4, "4": 5}
#: Quanto si sposta il numero di un'aliquota consueta, se chi chiama ha dato lo stesso a una sua.
_ASIDE = 9000
#: Una voce di ``vat_ids``: un'aliquota o una natura.
_KEY = re.compile(r"\d+(\.\d+)?|N\d(\.\d)?")


def _vat_types() -> list[dict[str, Any]]:
    """Un'aliquota per ogni percentuale in vigore e una per ogni natura."""
    common = {"notes": "", "e_invoice": True, "ei_description": None, "is_disabled": False,
              "editable": False}
    found = [{"id": number, "value": int(rate), "description": "", "ei_type": "0", **common}
             for rate, number in _RATES.items()]
    for position, nature in enumerate(VatNature, 1001):
        found.append({"id": 21 if nature is VatNature.EXCLUDED else position, "value": 0,
                      "description": f"Natura {nature.value}",
                      "ei_type": nature.value.removeprefix("N"), **common})
    return found


#: ``GET /c/{company_id}/info/vat_types``.
VAT_TYPES = _vat_types()


def _own_type(key: str, number: int) -> dict[str, Any]:
    """L'aliquota di una voce di ``vat_ids``: ``"22"``, o la natura quando è zero."""
    nature = key.partition("N")[2]
    return {**VAT_TYPES[0], "id": number, "value": 0 if nature else float(key), "ei_type": nature or "0",
            "description": f"Natura {key}" if nature else ""}


def vat_types_with(chosen: Any) -> list[dict[str, Any]]:
    """Le aliquote dell'account, e prima quelle coi numeri di ``extra["vat_ids"]``: sono di un account vero, e chi
    l'ha già configurato deve poter provare così com'è."""
    pairs = chosen.items() if isinstance(chosen, Mapping) else ()
    own = [_own_type(str(key), int(number)) for key, number in pairs
           if _KEY.fullmatch(str(key)) and str(number).isdigit()]
    taken = {entry["id"] for entry in own}
    return [*own, *({**entry, "id": entry["id"] + _ASIDE * (entry["id"] in taken)} for entry in VAT_TYPES)]


#: ``GET /info/detailed_countries``.
COUNTRIES = [{"name": profile.name, "settings_name": profile.name, "iso": code, "fiscal_iso": code}
             for code, profile in COUNTRY_PROFILES.items()]

_TYPES = {"invoice": DocumentType.INVOICE, "credit_note": DocumentType.CREDIT_NOTE}
_ORIGINALS = {"ordine": "order", "contratto": "contract"}
#: Il cedente è l'azienda dell'account, che la richiesta non porta.
SELLER = Party(name="Azienda di prova", vat_number="99999999990",
               address=Address("Via di Prova 1", "00100", "Roma", "RM"))


def _text(value: Any) -> str | None:
    return str(value) if value not in (None, "") else None


def _day(value: Any) -> date | None:
    return date.fromisoformat(str(value)[:10]) if value else None


def _buyer(entity: dict[str, Any]) -> Party:
    name = str(entity.get("country") or "Italia")
    country = next((c["iso"] for c in COUNTRIES if c["name"] == name), "IT")
    person = entity.get("type") == "person"
    return Party(
        name=None if person else _text(entity.get("name")),
        first_name=_text(entity.get("first_name")), last_name=_text(entity.get("last_name")),
        country_code=country, vat_number=_text(entity.get("vat_number")),
        tax_code=_text(entity.get("tax_code")), sdi_code=_text(entity.get("ei_code")),
        pec=_text(entity.get("certified_email")),
        address=Address(street=str(entity.get("address_street") or ""),
                        postcode=str(entity.get("address_postal_code") or ""),
                        city=str(entity.get("address_city") or ""),
                        province=_text(entity.get("address_province")), country=country))


def _line(item: dict[str, Any], vat_types: Iterable[Mapping[str, Any]]) -> LineItem:
    wanted = (item.get("vat") or {}).get("id")
    vat = next((v for v in vat_types if v["id"] == wanted), None)
    if vat is None:
        raise ValueError(f"aliquota {wanted!r} inesistente")
    nature = f"N{vat['ei_type']}"
    return LineItem(
        str(item.get("name") or ""), Decimal(str(item.get("qty"))),
        Decimal(str(item.get("net_price"))), Decimal(str(vat["value"])),
        nature=None if vat["value"] else VatNature(nature),
        exemption_reason=None if vat["value"] else str(vat["description"]),
        unit_of_measure=_text(item.get("measure")), article_code=_text(item.get("code")))


def _references(electronic: dict[str, Any]) -> list[DocumentReference]:
    found = []
    kind = _ORIGINALS.get(str(electronic.get("original_document_type")))
    if kind and electronic.get("od_number"):
        found.append(DocumentReference(kind, str(electronic["od_number"]), _day(electronic.get("od_date"))))
    if electronic.get("invoice_number"):
        found.append(DocumentReference("invoice", str(electronic["invoice_number"]),
                                       _day(electronic.get("invoice_date"))))
    return found


def invoice_from(data: dict[str, Any], next_number: int, today: date,
                 vat_types: Iterable[Mapping[str, Any]] = VAT_TYPES) -> Invoice:
    """La fattura descritta dal corpo di ``createIssuedDocument``. Numero e data
    mancanti li mette il servizio.

    :raises ValueError: un valore che non si legge.
    """
    electronic = data.get("ei_data") or {}
    buyer = _buyer(data.get("entity") or {})
    means = PaymentMeans(str(electronic.get("payment_method")))
    iban = _text(electronic.get("bank_iban"))
    account = BankAccount(iban, bank_name=_text(electronic.get("bank_name")),
                          holder=_text(electronic.get("bank_beneficiary"))) if iban else None
    return Invoice(
        number=f"{data.get('number') or next_number}{data.get('numeration') or ''}",
        date=_day(data.get("date")) or today, seller=SELLER, buyer=buyer,
        lines=[_line(item, vat_types) for item in data.get("items_list") or []],
        document_type=_TYPES[str(data["type"])],
        # Sei caratteri: l'ufficio di una pubblica amministrazione.
        transmission_format=TransmissionFormat.PA
        if len(buyer.sdi_code or "") == 6 else TransmissionFormat.PRIVATE,
        causale=_text(data.get("visible_subject")), references=_references(electronic),
        payments=[Payment(means, Decimal(str(p["amount"])), _day(p.get("due_date")), account)
                  for p in data.get("payments_list") or []],
        split_payment=bool(data.get("use_split_payment")),
        exigibility=VatExigibility(electronic["vat_kind"]) if electronic.get("vat_kind") else None)


def totals_of(invoice: Invoice) -> dict[str, float]:
    """I totali che l'API calcola per conto suo e confronta coi pagamenti."""
    vat, gross = invoice.tax_total(), invoice.total_document()
    due = invoice.total_payable() - (vat if invoice.resolved_exigibility() == "S" else 0)
    paid = sum((p.amount for p in invoice.payments if p.amount is not None), Decimal(0))
    return {"amount_net": float(gross - vat), "amount_vat": float(vat),
            "amount_gross": float(gross), "amount_due": float(due), "payments_sum": float(paid)}
