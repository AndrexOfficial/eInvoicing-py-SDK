"""Ciò che si legge nell'account di bexio prima di creare una fattura.

La richiesta non porta nomi ma numeri dell'account: la valuta, l'aliquota, l'unità, il conto, il cliente. Qui si
cercano, e un contatto che non c'è si crea.

Fonte, letta il 2026-12-26: https://docs.bexio.com/ (Document Settings, Currencies, Taxes, Units, Bank Accounts,
Payment Types, Languages, Company Profile, Contacts, Countries).
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from ...enums import PaymentMeans
from ...errors import ProviderConfigError, ProviderError, ValidationError
from ...models import Invoice
from .._fields import identifier
from .._http import require_list
from ..generic_hub import GenericHubTransport
from ._bexio_document import (
    amount_of,
    contact_names,
    pick_payment_type,
    pick_tax,
    pick_unit,
    tax_key,
    unit_key,
    untaxed,
)
from ._reading import read_again

__all__ = ["BexioAccount", "upcoming"]

_TABLES = ("tax_ids", "unit_ids", "payment_type_ids", "contact_ids", "position_fields")
#: Ciò che riguarda i contatti che ci sono già.
_CONTACTS = ("contact_ids", "create_contacts")
_NUMBER = "%nummer%"


class BexioAccount:
    """Le voci dell'account, coi numeri che chi chiama ha dato in ``extra``."""

    def __init__(self, hub: GenericHubTransport, given: Mapping[str, Any], *, casual: bool = False) -> None:
        """``casual``: è l'account di comodo del simulatore, che non ha contatti e li crea coi dati della fattura.

        :raises ProviderConfigError: una delle tabelle di ``given`` non è una tabella, o non ha dei numeri.
        """
        given = {name: value for name, value in given.items() if not (casual and name in _CONTACTS)}
        self._hub = hub
        self._lists: dict[str, list[dict[str, Any]]] = {}
        self._creates = given.get("create_contacts") is not False
        self.tables: dict[str, Mapping[str, Any]] = {}
        for knob in _TABLES:
            table = given.get(knob) or {}
            if not isinstance(table, Mapping):
                raise ProviderConfigError(f"{hub.name}: extra[{knob!r}] è una tabella: un nome e un valore per voce.")
            if knob.endswith("_ids") and not all(str(number).strip().isdigit() for number in table.values()):
                raise ProviderConfigError(f"{hub.name}: extra[{knob!r}]: ogni valore è il numero di una voce "
                                          "dell'account.")
            self.tables[knob] = table

    # ── le letture ─────────────────────────────────────────────────────
    async def listed(self, path: str) -> list[dict[str, Any]]:
        """Un elenco dell'account (aliquote, unità, conti…), letto una volta."""
        if path not in self._lists:
            self._lists[path] = require_list(self._hub.name, await self._hub._call("GET", path), "data", "id")
        return self._lists[path]

    def forget(self) -> None:
        """Gli elenchi si rileggono: chi ha aggiunto in bexio la voce che mancava deve poter riprovare."""
        self._lists.clear()

    async def search(self, path: str, **wanted: Any) -> list[dict[str, Any]]:
        """Una ricerca: si chiede in POST, e non scrive niente."""
        asked = [{"field": name, "value": value, "criteria": "="} for name, value in wanted.items() if value]
        answer = await read_again(lambda: self._hub._call("POST", path, json=asked, document=False))
        return require_list(self._hub.name, answer, "data", "id")

    async def settings(self) -> dict[str, Any]:
        """Le impostazioni delle fatture: il prossimo numero e i valori consueti. Si rileggono ogni volta."""
        answer = await self._hub._call("GET", "/2.0/kb_item_setting")
        for entry in require_list(self._hub.name, answer, "data", "id"):
            if entry.get("kb_item_class") == "KbInvoice":
                return entry
        raise ProviderError(f"{self._hub.name}: la risposta non porta le impostazioni delle fatture. Nessun documento "
                            "è partito.", raw=answer)

    async def owns(self, sale: Invoice) -> bool:
        """Chi vende è l'azienda dell'account, o non si può dire: la fattura esce comunque a nome di quella."""
        theirs = _digits(sale.seller.vat_number or sale.seller.tax_code)
        ours = {_digits(company.get(field)) for company in await self.listed("/2.0/company_profile")
                for field in ("mwst_nr", "ust_id_nr")} - {""}
        return not theirs or not ours or theirs in ours

    # ── i numeri della fattura ─────────────────────────────────────────
    async def currency(self, sale: Invoice) -> int:
        """La valuta, se bexio sa scrivere questo totale."""
        entry = next((one for one in await self.listed("/3.0/currencies") if one.get("name") == sale.currency), None)
        if entry is None:
            raise ProviderConfigError(f"{self._hub.name}: l'account non ha la valuta {sale.currency}. Aggiungerla in "
                                      "bexio.")
        step = amount_of(entry.get("round_factor"))
        if step and sale.total_document() % step:
            raise ValidationError(
                f"{self._hub.name}: nell'account i totali in {sale.currency} si arrotondano a {step}, e questa fattura "
                "ne ha un altro. La differenza va in Invoice.rounding, o si cambia l'arrotondamento in bexio.")
        return int(entry["id"])

    async def taxes(self, sale: Invoice) -> dict[str, int]:
        """Ogni aliquota della fattura. Vuoto: è senza IVA."""
        chosen = self.tables["tax_ids"]
        if untaxed(sale, chosen):
            return {}
        listed = await self.listed("/3.0/taxes?types=sales_tax&scope=active")
        return {tax_key(line): pick_tax(line, listed, chosen) for line in sale.lines}

    async def units(self, sale: Invoice) -> dict[str, int]:
        """Ogni unità di misura, tranne i pezzi."""
        chosen = self.tables["unit_ids"]
        wanted = dict.fromkeys(unit_key(line) for line in sale.lines if unit_key(line))
        listed = await self.listed("/2.0/unit") if set(wanted) - set(chosen) else []
        return {unit: pick_unit(unit, listed, chosen) for unit in wanted}

    async def payment_type(self, sale: Invoice) -> int | None:
        """La modalità di pagamento. ``None``, quella consueta: la fattura non ne porta una, o è un bonifico."""
        chosen = self.tables["payment_type_ids"]
        payment = next(iter(sale.payments), None)
        if payment is None or (payment.means is PaymentMeans.BANK_TRANSFER and payment.means.value not in chosen):
            return None
        listed = [] if payment.means.value in chosen else await self.listed("/2.0/payment_type")
        return pick_payment_type(payment, listed, chosen)

    async def bank_account(self, sale: Invoice, *, required: bool) -> int | None:
        """Il conto con l'IBAN della fattura. ``None``, quello consueto: la fattura non ne porta uno, o manca e non
        è ``required``."""
        wanted = next((_compact(payment.account.iban) for payment in sale.payments if payment.account), "")
        if not wanted:
            return None
        for account in await self.listed("/3.0/banking/accounts"):
            if wanted in (_compact(account.get("iban_nr")), _compact(account.get("qr_invoice_iban"))):
                return int(account["id"])
        if required:
            raise ValidationError(f"{self._hub.name}: il conto su cui si chiede il pagamento non è fra quelli "
                                  "dell'account, e la fattura ne porterebbe un altro. Aggiungerlo in bexio, o togliere "
                                  "l'IBAN dalla fattura.")
        return None

    async def language(self, number: Any) -> str:
        """Il codice di una lingua dell'account («de»)."""
        return next((str(one.get("iso_639_1")) for one in await self.listed("/2.0/language")
                     if one.get("id") == number), "")

    # ── il cliente ─────────────────────────────────────────────────────
    async def contact(self, sale: Invoice, user: int) -> int:
        """Il cliente fra i contatti: quello indicato, quello trovato, o uno nuovo.

        :raises ProviderConfigError: i contatti con quel nome e quel CAP sono più d'uno, o non ce n'è e non se ne
            devono creare.
        """
        buyer, chosen = sale.buyer, self.tables["contact_ids"]
        for key in (buyer.vat_number, buyer.tax_code, buyer.email, buyer.display_name()):
            if key and key in chosen:
                return int(chosen[key])
        names = contact_names(buyer)
        same = [one for one in await self.search("/2.0/contact/search", **names) if _lives_there(one, sale)]
        if len(same) == 1:
            return int(same[0]["id"])
        if same or not self._creates:
            why = (f"nell'account ci sono {len(same)} contatti con quel nome e quel CAP" if same else
                   "il cliente non è fra i contatti dell'account, e non se ne devono creare")
            raise ProviderConfigError(f"{self._hub.name}: {why}. Indicare quale con extra['contact_ids'], per partita "
                                      "IVA, codice fiscale, email o nome.")
        return await self._new_contact(sale, names, user)

    async def _new_contact(self, sale: Invoice, names: dict[str, Any], user: int) -> int:
        buyer, address = sale.buyer, sale.buyer.postal_address
        code = address.country.upper()
        country = next((one["id"] for one in await self.listed("/2.0/country")
                        if code in (one.get("iso_3166_alpha2"), one.get("name_short"))), None)
        data = {**names, "user_id": user, "owner_id": user, "street_name": address.street, "postcode": address.postcode,
                "city": address.city, "country_id": country, "mail": buyer.email, "phone_fixed": buyer.phone}
        # Una risposta persa non lascia un doppione: al prossimo invio il contatto si trova.
        created = await self._hub._call("POST", "/2.0/contact", document=False,
                                        json={name: value for name, value in data.items() if value})
        contact = identifier(created.get("id"))
        if contact is None:
            raise ProviderError(f"{self._hub.name}: la risposta non porta il numero del contatto creato. Nessun "
                                "documento è partito.", raw=created)
        return int(contact)


def upcoming(settings: Mapping[str, Any]) -> str | None:
    """Il prossimo numero, dal formato («RE-%nummer%»). ``None`` se ha altri segnaposto o ricomincia ogni anno:
    la pagina non dice come si scrivono."""
    written, following = str(settings.get("enumeration_format") or ""), str(settings.get("next_nr") or "")
    plain = written.count(_NUMBER) == 1 and "%" not in written.replace(_NUMBER, "")
    if not plain or settings.get("use_yearly_enumeration") or not following.isdigit():
        return None
    return written.replace(_NUMBER, following.zfill(int(settings.get("nr_min_length") or 0)))


def _digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _compact(value: Any) -> str:
    return "".join(str(value or "").split()).upper()


def _lives_there(contact: Mapping[str, Any], sale: Invoice) -> bool:
    """Il contatto trovato per nome è questo cliente: ha il suo CAP o, se uno dei due non l'ha, la sua email."""
    theirs, ours = str(contact.get("postcode") or "").strip(), (sale.buyer.postal_address.postcode or "").strip()
    if theirs and ours:
        return theirs == ours
    mail = str(contact.get("mail") or "").strip().lower()
    return bool(mail) and mail == (sale.buyer.email or "").strip().lower()
