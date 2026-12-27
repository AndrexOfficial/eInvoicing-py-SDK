"""Il cliente di una fattura fra quelli di Exact Online.

La fattura vuole un cliente dell'azienda: si cerca per partita IVA, per numero di registro o per nome e CAP, e se non
c'è si crea. Quello sbagliato riceverebbe la fattura di un altro, quindi nel dubbio sceglie chi chiama
(``extra["account_codes"]``).

Fonte, letta il 2026-12-26: https://start.exactonline.nl/docs/HlpRestAPIResourcesDetails.aspx?name=CRMAccounts. Un
cliente riceve con Peppol se la sua scheda ha un identificativo: ``PeppolIdentifier``, scritto a mano, o quello che
Exact ricava dalla partita IVA, dal registro, dall'OIN o dal GLN.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ...errors import ProviderConfigError, ProviderError
from ...models import Invoice, Party
from .._fields import identifier, merged
from .._http import json_bytes
from ._exact_account import ExactAccount
from ._exact_document import compact, spaced
from ._exact_odata import any_of, entity_in, guid_of, literal, one_guid

__all__ = ["customer_for", "is_customer", "other_details"]

_ACCOUNTS = "crm/Accounts"
_FIELDS = ("ID", "Code", "Name", "Status", "Blocked", "VATNumber", "ChamberOfCommerce", "AddressLine1", "Postcode",
           "City", "State", "Country", "Email", "OINNumber", "GlnNumber", "PeppolIdentifier")
#: «fixed length numeric string with leading spaces, length 18».
_CODE_LENGTH = 18
#: ``Status``: «C=Customer».
_CUSTOMER = "C"
#: Il campo della scheda che porta l'identificativo di uno schema Peppol (EAS): KvK, KBO, OIN, GLN, partite IVA.
_IDENTIFIED_BY = {"0106": "ChamberOfCommerce", "0208": "ChamberOfCommerce", "0190": "OINNumber", "0088": "GlnNumber",
                  "9944": "VATNumber", "9925": "VATNumber"}
_IDENTIFIERS = ("PeppolIdentifier", "VATNumber", "ChamberOfCommerce", "OINNumber", "GlnNumber")
#: ``InvoicingMethod``: «2: EMail, 4: Mailbox, 32: Send via Peppol».
_METHODS = {"peppol": 32, "email": 2, "postbox": 4}
_REMEDY = "Indicare il suo codice con extra['account_codes'], per partita IVA, codice fiscale, email o nome."


async def customer_for(account: ExactAccount, sale: Invoice, way: str) -> dict[str, Any]:
    """La scheda del cliente: quella indicata, quella trovata, o una nuova. ``way`` è il modo in cui la fattura parte.

    :raises ProviderConfigError: le schede che vanno bene sono più d'una, o a quella trovata la fattura non arriva.
    """
    found = await _named_by_caller(account, sale.buyer) or await _found(account, sale.buyer)
    if found is None:
        if account.given.get("create_accounts") is False:
            raise ProviderConfigError(f"{account.hub.name}: il cliente non è fra quelli di Exact, e non se ne devono "
                                      f"creare. {_REMEDY}")
        return await _created(account, sale.buyer, way)
    _require_reachable(account, found, sale.buyer, way)
    return found


# ── chi è ──────────────────────────────────────────────────────────────────


def _chosen(account: ExactAccount, buyer: Party) -> str:
    """Il codice, o l'identificativo, che chi chiama ha dato per questo cliente."""
    table = account.tables["account_codes"]
    keys = (buyer.vat_number, buyer.tax_code, buyer.email, buyer.display_name())
    return next((str(table[key]).strip() for key in keys if key and key in table), "")


async def _named_by_caller(account: ExactAccount, buyer: Party) -> dict[str, Any] | None:
    chosen = _chosen(account, buyer)
    if not chosen:
        return None
    guid = guid_of(chosen)
    where = one_guid("ID", guid) if guid else f"Code eq {literal(chosen.rjust(_CODE_LENGTH))}"
    found = await account.entries(_ACCOUNTS, *_FIELDS, where=where)
    if len(found) != 1:
        raise ProviderConfigError(f"{account.hub.name}: extra['account_codes'] dà un cliente che in Exact non c'è.")
    return found[0]


def _vat_numbers(buyer: Party) -> list[str]:
    """La partita IVA nei modi in cui può essere scritta: col paese, senza, e com'è nella fattura."""
    if not buyer.vat_number:
        return []
    return list(dict.fromkeys(filter(None, (buyer.tax_company_id(), buyer.normalized_vat(), buyer.vat_number.strip()))))


def _alike(entry: Mapping[str, Any], buyer: Party) -> list[bool]:
    """Per che cosa la scheda è di questo cliente, dalla prova più forte: partita IVA, registro, nome e luogo."""
    theirs = {field: compact(entry.get(field)) for field in _FIELDS}
    ours = compact(buyer.postal_address.postcode)
    same_name = theirs["Name"] == compact(buyer.display_name())
    if ours and theirs["Postcode"]:
        there = ours == theirs["Postcode"]
    else:
        there = bool(buyer.email) and compact(buyer.email) == theirs["Email"]
    return [bool(theirs["VATNumber"]) and theirs["VATNumber"] in map(compact, _vat_numbers(buyer)),
            bool(theirs["ChamberOfCommerce"]) and theirs["ChamberOfCommerce"] == compact(buyer.registration_number),
            same_name and there]


async def _found(account: ExactAccount, buyer: Party) -> dict[str, Any] | None:
    """Il cliente già in Exact, o ``None``.

    :raises ProviderConfigError: le schede sono più d'una, o l'unica non è di un cliente attivo.
    """
    asked = [any_of("VATNumber", _vat_numbers(buyer))] if buyer.vat_number else []
    asked += [f"ChamberOfCommerce eq {literal(spaced(buyer.registration_number))}"] if buyer.registration_number else []
    listed = await account.entries(_ACCOUNTS, *_FIELDS, where=" or ".join(
        [*asked, f"Name eq {literal(buyer.display_name())}"]))
    for proof in range(3):
        same = [entry for entry in listed if _alike(entry, buyer)[proof]]
        if same:
            return _active(account, same, buyer)
    return None


def _active(account: ExactAccount, same: list[dict[str, Any]], buyer: Party) -> dict[str, Any]:
    """Il solo cliente attivo fra le schede trovate. Più sedi con la stessa partita IVA si distinguono dal CAP."""
    active = [entry for entry in same if entry.get("Status") == _CUSTOMER and entry.get("Blocked") is not True]
    there = [entry for entry in active if compact(entry.get("Postcode")) == compact(buyer.postal_address.postcode)]
    if len(active) > 1 and len(there) == 1:
        active = there
    if len(active) != 1:
        why = f"in Exact ci sono {len(active)} clienti che gli corrispondono" if active else (
            "in Exact la sua scheda è bloccata, o non è quella di un cliente")
        raise ProviderConfigError(f"{account.hub.name}: il cliente non si riconosce: {why}. {_REMEDY}")
    return active[0]


async def is_customer(account: ExactAccount, account_id: Any, sale: Invoice) -> bool:
    """La scheda con quell'identificativo è di chi compra: si guarda quando una fattura già creata si riprende."""
    guid, chosen = guid_of(account_id), _chosen(account, sale.buyer)
    listed = await account.entries(_ACCOUNTS, *_FIELDS, where=one_guid("ID", guid)) if guid else []
    return any(str(entry.get("Code")).strip() == chosen or guid_of(chosen) == guid if chosen
               else any(_alike(entry, sale.buyer)) for entry in listed)


def other_details(entry: Mapping[str, Any], buyer: Party) -> list[str]:
    """Ciò che la scheda dice in un altro modo, per nome. Sulla fattura va quello che c'è in Exact."""
    address = buyer.postal_address
    pairs = (("il nome", "Name", buyer.display_name()), ("la via", "AddressLine1", address.street),
             ("il CAP", "Postcode", address.postcode), ("la città", "City", address.city),
             ("il paese", "Country", address.country))
    told = [label for label, field, ours in pairs if compact(entry.get(field)) != compact(ours)]
    if address.province and compact(entry.get("State")) != compact(address.province):
        told.append("la provincia")
    theirs = compact(entry.get("VATNumber"))
    if buyer.vat_number and theirs not in map(compact, _vat_numbers(buyer)):
        told.append("la partita IVA")
    # La scheda non ha un campo per questi due.
    unwritten = (("il codice fiscale", buyer.tax_code and not buyer.vat_number), ("il referente", buyer.contact_name))
    return told + [label for label, present in unwritten if present]


# ── se la fattura gli arriva ───────────────────────────────────────────────


def _require_reachable(account: ExactAccount, entry: Mapping[str, Any], buyer: Party, way: str) -> None:
    """Prima di registrarla si guarda se la fattura può partire: una fattura registrata non si riapre."""
    name = account.hub.name
    if way == "email" and not entry.get("Email"):
        raise ProviderConfigError(f"{name}: al cliente manca un indirizzo email. Scriverlo nella sua scheda in Exact, "
                                  "o nella fattura se è nuovo.")
    if way != "peppol":
        return
    if not any(entry.get(field) for field in _IDENTIFIERS):
        raise ProviderConfigError(f"{name}: per Peppol il cliente vuole una partita IVA, un numero di registro, un OIN "
                                  "o un GLN. Scriverne uno nella sua scheda in Exact, o nella fattura se è nuovo.")
    if buyer.endpoint_id and not _same_endpoint(entry, buyer):
        raise ProviderConfigError(f"{name}: l'indirizzo Peppol del cliente non è quello che ha in Exact, e la fattura "
                                  "andrebbe a un altro. Correggere la scheda in Exact, o la fattura.")


def _same_endpoint(entry: Mapping[str, Any], buyer: Party) -> bool:
    """L'identificativo scritto a mano nella scheda vale prima di quello che Exact ricava dagli altri campi."""
    wanted, typed = compact(buyer.endpoint_id), compact(entry.get("PeppolIdentifier"))
    if typed:
        return typed in (wanted, compact(buyer.endpoint_scheme) + wanted)
    return compact(entry.get(_IDENTIFIED_BY.get(buyer.endpoint_scheme or "", ""))) == wanted


# ── uno nuovo ──────────────────────────────────────────────────────────────


async def _created(account: ExactAccount, buyer: Party, way: str) -> dict[str, Any]:
    """Un cliente nuovo, con ciò che serve a mandargli la fattura."""
    address = buyer.postal_address
    sent = {"Name": spaced(buyer.display_name()), "Status": _CUSTOMER, "AddressLine1": address.street,
            "Postcode": address.postcode, "City": address.city, "Country": address.country.upper(),
            "Email": buyer.email, "Phone": buyer.phone, "VATNumber": buyer.tax_company_id(),
            "ChamberOfCommerce": spaced(buyer.registration_number)}
    if buyer.endpoint_id:
        field = _IDENTIFIED_BY.get(buyer.endpoint_scheme or "")
        if field is None and way == "peppol":
            raise ProviderConfigError(
                f"{account.hub.name}: il cliente non è fra quelli di Exact, e col suo tipo di indirizzo Peppol va "
                "creato a mano: la documentazione dell'API non dice come si scrive.")
        sent |= {field: buyer.endpoint_id} if field else {}
    entry = {name: value for name, value in sent.items() if value}
    _require_reachable(account, entry, buyer, way)
    usual = {"InvoicingMethod": _METHODS[way]} if way in _METHODS else {}
    body = merged(merged(usual, account.tables["account_fields"]), entry)
    # Una risposta persa non lascia un doppione: al prossimo invio il cliente si trova.
    answer = await account.hub._call("POST", account.at(_ACCOUNTS), document=False, content=json_bytes(body),
                                     headers={"Content-Type": "application/json"})
    created = entity_in(answer)
    if identifier(created.get("ID")) is None:
        raise ProviderError(f"{account.hub.name}: la risposta non porta l'identificativo del cliente creato. Nessun "
                            "documento è partito.", raw=answer)
    return {**entry, **{field: created[field] for field in _FIELDS if created.get(field) is not None}}
