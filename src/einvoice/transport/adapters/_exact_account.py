"""Ciò che si legge nell'azienda di Exact Online prima di creare una fattura.

La richiesta non porta nomi ma codici dell'azienda: il registro, il codice IVA, l'articolo, la condizione di
pagamento. Qui si cercano fra quelli che l'azienda ha. Dove andrebbe bene più d'uno, o nessuno, lo dice chi chiama con
una tabella di ``extra``.

Fonte, letta il 2026-12-26: https://start.exactonline.nl/docs/HlpRestAPIResourcesDetails.aspx, alle voci
``SystemSystemDivisions``, ``FinancialJournals``, ``VATVATCodes``, ``LogisticsItems``, ``LogisticsUnits`` e
``CashflowPaymentConditions``.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any
from urllib.parse import quote

from ...enums import PaymentMeans
from ...errors import ProviderConfigError, ProviderError
from ...formats.en16931 import tax_category
from ...models import Invoice, LineItem
from ...units import unit_code
from ..generic_hub import GenericHubTransport
from ._exact_document import compact
from ._exact_odata import amount_of, entries_in, guid_of, literal, one_guid, path_in

__all__ = ["ExactAccount"]

_API = "/api/v1/"
#: Una pagina porta 60 voci: qui bastano per tremila.
_MAX_PAGES = 50
#: Quanti articoli si chiedono in una volta: il filtro sta nell'indirizzo.
_AT_ONCE = 20
_TABLES = ("item_codes", "vat_codes", "unit_codes", "payment_conditions", "account_codes", "account_fields",
           "line_fields", "print_fields")
#: Ciò che riguarda i clienti che ci sono già.
_CUSTOMERS = ("account_codes", "create_accounts")
_ITEM = ("ID", "Code", "Unit", "UnitType", "IsSalesItem", "IsFractionAllowedItem")
#: ``Type`` di un registro: «12 (Bank)», «20 (Sales)», «21 (Return invoice)».
_BANK, _SALES, _RETURNS = "12", "20", "21"
#: ``Type`` di un codice IVA: «B = VAT 0% (Only base amount), E = Excluding, I = Including, N = No VAT».
_EXCLUDING, _INCLUDING, _WITHOUT = "E", "I", ("B", "N")
_PIECES = frozenset({"C62", "H87", "EA"})
#: ``TimeUnit``, coi codici UN/ECE.
_TIMES = {"yy": "ANN", "mm": "MON", "wk": "WEE", "dd": "DAY", "hh": "HUR", "mi": "MIN", "ss": "SEC"}
#: Un'unità di tempo che non si sa quale sia.
_SOME_TIME = "?"


class ExactAccount:
    """L'azienda (``division``), con le tabelle che chi chiama ha dato in ``extra``."""

    def __init__(self, hub: GenericHubTransport, given: Mapping[str, Any], *, casual: bool = False) -> None:
        """``casual``: è l'azienda di comodo del simulatore. Ha i codici di ``given`` e nessun cliente, e di conti
        e unità di misura non sa niente.

        :raises ProviderConfigError: una delle tabelle di ``given`` non è una tabella.
        """
        self.hub, self.casual = hub, casual
        self.given = {name: value for name, value in given.items() if not (casual and name in _CUSTOMERS)}
        self._lists: dict[str, list[dict[str, Any]]] = {}
        self.tables: dict[str, Mapping[str, Any]] = {}
        for knob in _TABLES:
            table = self.given.get(knob) or {}
            if not isinstance(table, Mapping):
                raise ProviderConfigError(f"{hub.name}: extra[{knob!r}] è una tabella: un nome e un valore per voce.")
            self.tables[knob] = table

    # ── le letture ─────────────────────────────────────────────────────
    def at(self, resource: str) -> str:
        """Il percorso di una risorsa dell'azienda."""
        return f"{_API}{quote(self.hub.config.company_id or '', safe='')}/{resource}"

    async def entries(self, resource: str, *fields: str, where: str = "", top: int = 0,
                      division: str = "") -> list[dict[str, Any]]:
        """Le voci di ``resource``, una pagina dopo l'altra, o le prime ``top``. I campi si nominano sempre: senza,
        Exact li manda tutti.

        :raises ProviderError: una pagina non è un elenco, o le pagine non finiscono.
        """
        start = f"{_API}{division}/{resource}" if division else self.at(resource)
        path = f"{start}?$select={','.join(fields)}" + (f"&$filter={quote(where, safe='')}" if where else "") + (
            f"&$top={top}" if top else "")
        found: list[dict[str, Any]] = []
        for _page in range(_MAX_PAGES):
            listed, following = entries_in(self.hub.name, await self.hub._call("GET", path))
            found += listed
            if top or not following:
                return found
            path = path_in(following, _API)
            if not path:
                break
        raise ProviderError(f"{self.hub.name}: l'elenco chiesto a Exact non si legge fino in fondo.")

    async def _listed(self, resource: str, *fields: str) -> list[dict[str, Any]]:
        """Un elenco dell'azienda (registri, codici IVA…), letto una volta."""
        if resource not in self._lists:
            self._lists[resource] = await self.entries(resource, *fields)
        return self._lists[resource]

    def forget(self) -> None:
        """Gli elenchi si rileggono: chi ha aggiunto in Exact la voce che mancava deve poter riprovare."""
        self._lists.clear()

    def _only(self, what: str, found: list[dict[str, Any]], listed: Iterable[Mapping[str, Any]],
              remedy: str) -> dict[str, Any]:
        """La sola voce trovata.

        :raises ProviderConfigError: non ce n'è una, o ce n'è più d'una. Dice quali ha l'azienda, se è quella vera.
        """
        if len(found) == 1:
            return found[0]
        known = "; ".join(f"{_code(entry)} = {entry.get('Description') or '?'}" for entry in listed)
        why = "nell'azienda ce n'è più d'uno" if found else "nell'azienda non si trova"
        choices = "" if self.casual else f" Fra cui scegliere: {known or 'niente'}."
        raise ProviderConfigError(f"{self.hub.name}: {what}: {why}. {remedy}.{choices}")

    # ── l'azienda ──────────────────────────────────────────────────────
    async def division(self) -> dict[str, Any]:
        """L'azienda di ``company_id``.

        :raises ProviderConfigError: chi ha dato il token non la vede.
        """
        number = int(self.hub.config.company_id or 0)
        found = await self.entries("system/Divisions", "Code", "CustomerName", "VATNumber", "OBNumber",
                                   "ChamberOfCommerceNumber", "SiretNumber", where=f"Code eq {number}")
        if not found:
            raise ProviderConfigError(f"{self.hub.name}: l'azienda di company_id non è fra quelle che vede chi ha dato "
                                      "il token. Quali sono lo dice divisions().")
        return found[0]

    async def owns(self, sale: Invoice) -> bool:
        """Chi vende è l'azienda, o non si può dire: la fattura esce comunque a nome di quella."""
        if "division" not in self._lists:
            self._lists["division"] = [await self.division()]
        company, seller = self._lists["division"][0], sale.seller
        pairs = ((_digits(seller.vat_number or seller.tax_code), ("VATNumber", "OBNumber")),
                 (_digits(seller.registration_number), ("ChamberOfCommerceNumber", "SiretNumber")))
        known = [(ours, theirs) for ours, fields in pairs for field in fields
                 if ours and (theirs := _digits(company.get(field)))]
        # Un SIRET comincia col SIREN.
        return not known or any(theirs.startswith(ours) for ours, theirs in known)

    async def _journals(self) -> list[dict[str, Any]]:
        listed = await self._listed("financial/Journals", "Code", "Description", "Type", "IsBlocked", "Currency",
                                    "AllowVariableCurrency", "BankAccountIBAN")
        return [one for one in listed if one.get("IsBlocked") is not True]

    async def receives_payment(self, sale: Invoice) -> bool:
        """Il conto su cui si chiede il pagamento è dell'azienda: la fattura porta comunque quello di Exact."""
        wanted = {compact(payment.account.iban) for payment in sale.payments if payment.account} - {""}
        if self.casual or not wanted:
            return True
        return wanted <= {compact(one.get("BankAccountIBAN")) for one in await self._journals()
                          if str(one.get("Type")) == _BANK}

    async def journal(self, sale: Invoice) -> str:
        """Il registro in cui va la fattura.

        :raises ProviderConfigError: i registri delle vendite sono più d'uno, o quello scelto non ha questa valuta.
        """
        knob = "credit_journal" if sale.document_type.is_credit_note and self.given.get("credit_journal") else "journal"
        chosen = str(self.given.get(knob) or "").strip()
        sales = [one for one in await self._journals() if str(one.get("Type")) in (_SALES, _RETURNS)]
        found = [one for one in sales if (_code(one) == chosen if chosen else str(one.get("Type")) == _SALES)]
        entry = self._only(f"il registro delle vendite {chosen}".strip(), found, sales,
                           f"Indicarne uno con extra[{knob!r}]")
        if entry.get("AllowVariableCurrency") is not True and entry.get("Currency") not in (sale.currency, None, ""):
            raise ProviderConfigError(f"{self.hub.name}: il registro {_code(entry)} non prende fatture in "
                                      f"{sale.currency}. Indicarne un altro con extra[{knob!r}].")
        return str(entry["Code"])

    async def payment_condition(self, sale: Invoice) -> str | None:
        """La condizione di pagamento. ``None``, quella del cliente: la fattura non ne porta una, o è un bonifico."""
        table, payment = self.tables["payment_conditions"], next(iter(sale.payments), None)
        if payment is None or (payment.means is PaymentMeans.BANK_TRANSFER and payment.means.value not in table):
            return None
        means = payment.means.value
        listed = await self._listed("cashflow/PaymentConditions", "Code", "Description")
        found = [one for one in listed if means in table and _code(one) == str(table[means]).strip()]
        return str(self._only(f"la condizione di pagamento per {means}", found, listed,
                              f"Indicarla con extra['payment_conditions'] = {{{means!r}: codice}}")["Code"])

    # ── l'IVA ──────────────────────────────────────────────────────────
    async def vat_codes(self, sale: Invoice) -> list[str]:
        """Il codice IVA di ogni riga."""
        listed = await self._listed("vat/VATCodes", "Code", "Description", "Percentage", "Type", "IsBlocked", "Charged",
                                    "VatMargin", "OssCountry", "VATTransactionType")
        return [self._vat_code(line, listed) for line in sale.lines]

    def _vat_code(self, line: LineItem, listed: list[dict[str, Any]]) -> str:
        """Quello indicato o, per un'aliquota, il solo che la applica. A zero lo dice sempre chi chiama: per
        un'esportazione e per un'inversione contabile i codici sono due, e finiscono in due righe della dichiarazione.
        """
        table, usable = self.tables["vat_codes"], [one for one in listed if _applies(one, line.vat_rate)]
        rate = format(line.vat_rate.normalize() + 0, "f")
        keys = [rate] if line.vat_rate else [
            *([line.nature.value] if line.nature else []), tax_category(line.vat_rate, line.nature), rate]
        chosen = next((str(table[key]).strip() for key in keys if key in table), "")
        found = [one for one in usable if _code(one) == chosen] if chosen else [
            one for one in usable if line.vat_rate and _ordinary(one)]
        return str(self._only(f"il codice IVA per l'aliquota {rate}" + ("" if line.vat_rate else f" ({keys[0]})"),
                              found, usable, f"Indicarlo con extra['vat_codes'] = {{{keys[0]!r}: codice}}")["Code"])

    # ── gli articoli ───────────────────────────────────────────────────
    async def items(self, sale: Invoice) -> list[dict[str, Any]]:
        """L'articolo di ogni riga: quello col suo codice o, se in Exact non c'è, quello generico.

        :raises ProviderConfigError: una riga resta senza articolo, o il suo non si può vendere così.
        """
        table = self.tables["item_codes"]
        codes = [_own_code(line) for line in sale.lines]
        named = [str(table.get(code) or code).strip() for code in codes]
        known, found = await self._items_named([name for name in named if name]), []
        for place, (line, code, name) in enumerate(zip(sale.lines, codes, named, strict=True), start=1):
            item = known.get(name.casefold())
            if item is None and code in table:
                raise ProviderConfigError(f"{self.hub.name}: extra['item_codes'] dà alla riga {place} un articolo che "
                                          "in Exact non c'è.")
            item = item or await self._generic(line, place, sale.seller.country_code)
            self._require_sold_so(item, line, place)
            found.append(item)
        return found

    async def _items_named(self, names: Iterable[str]) -> dict[str, dict[str, Any]]:
        """Gli articoli chiesti per codice o per identificativo, sotto tutti e due."""
        wanted = list(dict.fromkeys(names))
        found: dict[str, dict[str, Any]] = {}
        for start in range(0, len(wanted), _AT_ONCE):
            asked = [one_guid("ID", guid) if (guid := guid_of(name)) else f"Code eq {literal(name)}"
                     for name in wanted[start:start + _AT_ONCE]]
            for item in await self.entries("logistics/Items", *_ITEM, where=" or ".join(asked)):
                found |= {_code(item).casefold(): item, str(item.get("ID")).casefold(): item}
        return found

    def _generic_code(self, line: LineItem, place: int, country: str) -> str:
        """Il codice in ``extra["item"]``: uno per tutte le righe libere, o uno per ogni unità di misura."""
        given = self.given.get("item") or ""
        if not isinstance(given, Mapping):
            return str(given).strip()
        written = (line.unit_of_measure or "").strip()
        chosen = next((str(given[key]).strip() for key in (written, unit_code(written, country))
                       if key and key in given), "")
        if not chosen:
            raise ProviderConfigError(f"{self.hub.name}: la riga {place} è in {written or 'pezzi (C62)'}, ed "
                                      "extra['item'] non ha un articolo per questa unità.")
        return chosen

    async def _generic(self, line: LineItem, place: int, country: str) -> dict[str, Any]:
        """L'articolo delle righe libere: quello di ``extra["item"]``, o il solo che l'azienda vende."""
        chosen = self._generic_code(line, place, country)
        kept = f"generic {chosen}"
        if kept not in self._lists:
            named = (await self._items_named([chosen])).get(chosen.casefold()) if chosen else None
            self._lists[kept] = [named] if named else [] if chosen else await self.entries(
                "logistics/Items", *_ITEM, where="IsSalesItem eq true", top=2)
        found = self._lists[kept]
        if len(found) != 1:
            why = "quello di extra['item'] in Exact non c'è" if chosen else "in Exact ogni riga ne vuole uno"
            raise ProviderConfigError(
                f"{self.hub.name}: la riga {place} non ha un articolo di Exact, e {why}. Indicare con extra['item'] il "
                "codice di un articolo generico, o con extra['item_codes'] quello di ogni articolo.")
        return found[0]

    def _require_sold_so(self, item: Mapping[str, Any], line: LineItem, place: int) -> None:
        if item.get("IsSalesItem") is False:
            raise ProviderConfigError(f"{self.hub.name}: l'articolo della riga {place} in Exact non è in vendita.")
        if item.get("IsFractionAllowedItem") is False and line.quantity % 1:
            raise ProviderConfigError(f"{self.hub.name}: l'articolo della riga {place} in Exact vuole quantità intere.")

    async def other_unit(self, sale: Invoice, items: Iterable[Mapping[str, Any]]) -> str:
        """Perché la quantità di una riga sarebbe un'altra; vuoto se ogni articolo ha l'unità della sua."""
        if self.casual:
            return ""
        for place, (line, item) in enumerate(zip(sale.lines, items, strict=True), start=1):
            if not await self._same_unit(item, line, sale.seller.country_code):
                return (f"la riga {place} è in {line.unit_of_measure or 'pezzi'}, e il suo articolo in Exact è in "
                        f"{item.get('Unit') or 'pezzi'}: la quantità sarebbe un'altra. Indicare un altro articolo con "
                        "extra['item'] o extra['item_codes'] o, se l'unità è la stessa, il suo codice con "
                        "extra['unit_codes'].")
        return ""

    async def _same_unit(self, item: Mapping[str, Any], line: LineItem, country: str) -> bool:
        """La quantità vale nell'unità dell'articolo, che è quella che Exact scrive sulla fattura."""
        written, theirs = (line.unit_of_measure or "").strip(), str(item.get("Unit") or "").strip()
        wanted, table = unit_code(written, country), self.tables["unit_codes"]
        chosen = next((str(table[key]).strip() for key in (written, wanted) if key and key in table), written)
        if chosen and chosen.casefold() == theirs.casefold():
            return True
        if chosen != written:
            return False
        known = unit_code(theirs, "NL")
        if item.get("UnitType") == "T":
            units = await self._listed("logistics/Units", "Code", "TimeUnit")
            time = next((str(one.get("TimeUnit")).lower() for one in units if _code(one) == theirs), "")
            known = _TIMES.get(time, _SOME_TIME)
        # Il codice di un'unità è di chi ha l'azienda: uno che non si riconosce va bene per i pezzi.
        return known is None or known in _PIECES if wanted in _PIECES else wanted is not None and known == wanted


def _code(entry: Mapping[str, Any]) -> str:
    return str(entry.get("Code") if entry.get("Code") is not None else "").strip()


def _digits(value: Any) -> str:
    return "".join(sign for sign in str(value or "") if sign.isdigit())


def _own_code(line: LineItem) -> str:
    """Il codice che l'articolo ha per chi vende. Un EAN o il codice del fabbricante sono di un altro."""
    return next((code.value.strip() for code in line.all_article_codes() if code.kind.strip().upper() == "INTERNO"), "")


def _applies(entry: Mapping[str, Any], rate: Decimal) -> bool:
    """Con questo codice una vendita ha quell'aliquota, sopra prezzi senza IVA. ``Percentage`` è una frazione;
    ``Charged`` è un'inversione contabile, dove l'IVA non si espone."""
    if entry.get("IsBlocked") is True or entry.get("VATTransactionType") not in ("S", "B", None, ""):
        return False
    if entry.get("Type") in _WITHOUT or entry.get("Charged") is True:
        return not rate
    return entry.get("Type") != _INCLUDING and (amount_of(entry.get("Percentage")) or Decimal(0)) * 100 == rate


def _ordinary(entry: Mapping[str, Any]) -> bool:
    """Un'aliquota applicata per intero e in casa: non il margine, non lo sportello unico."""
    return entry.get("Type") == _EXCLUDING and not (entry.get("VatMargin") or entry.get("OssCountry"))
