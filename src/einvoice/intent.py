"""La dichiarazione d'intento: vendere senza IVA a un esportatore abituale.

Un esportatore abituale può comprare senza IVA entro il suo plafond, se lo
dichiara: trasmette all'Agenzia delle Entrate una **dichiarazione d'intento**,
riceve una ricevuta con un protocollo, e la comunica al fornitore. Il fornitore
fattura con natura **N3.5** e cita quella dichiarazione in fattura.

Le regole, con la fonte (lette l'8 dicembre 2026):

* **Il protocollo va in fattura.** «Gli estremi del protocollo di ricezione
  della dichiarazione devono essere indicati nelle fatture emesse in base ad
  essa» — art. 1 c.1 lett. c DL 746/1983; dal 1° gennaio 2027 art. 46 c.1
  lett. b del testo unico IVA (D.Lgs. 10/2026, letto su Normattiva).
* **Dove e in che forma** (specifiche tecniche FatturaPA 1.9.1, campo
  2.2.1.16, in vigore dal 1° gennaio 2022 con la versione 1.6.4): nella riga,
  blocco ``AltriDatiGestionali`` con ``TipoDato`` = ``INTENTO``;
  ``RiferimentoTesto`` = il protocollo di ricezione e il suo progressivo
  separati da «-» o «/» (esempio delle specifiche: ``08060120341234567-000001``);
  ``RiferimentoData`` = la data della ricevuta telematica.
* **Il controllo di SdI**: se la dichiarazione citata è stata invalidata
  dall'Agenzia la fattura è scartata con codice **00477** (specifiche 1.8 e
  seguenti; provvedimento del 28 ottobre 2021 sull'invalidazione). Il pacchetto
  non può sapere quali dichiarazioni sono invalidate: lo verifica SdI, e
  l'ambiente di mock lo simula con ``SdiRegistry.invalidated_intents``.
* **Il plafond**: la dichiarazione si riferisce a «una sola operazione»,
  specificando l'importo (campo 1), o a «una o più operazioni fino a
  concorrenza dell'importo» indicato (campo 2), per un anno di riferimento
  (istruzioni del modello DI, provvedimento del 27 febbraio 2020).
  :func:`intent_usage` tiene il conto di quanto è stato fatturato su una
  dichiarazione.

    from einvoice.intent import IntentDeclaration, attach_intent, intent_usage

    di = IntentDeclaration("08060120341234567-000001", date(2026, 1, 12),
                           amount=Decimal("50000"), year=2026)
    invoice = attach_intent(invoice, di)          # le righe N3.5 citano la DI
    intent_usage(di, emitted_invoices).remaining  # quanto resta

Rilievi di :meth:`~einvoice.models.Invoice.check` (mai bloccanti):
``intent_missing`` (riga N3.5 senza dichiarazione), ``intent_protocol_format``,
``intent_no_date``, ``intent_after_invoice`` (ricevuta successiva alla
fattura), ``intent_not_n35`` (riferimento su una riga che non è N3.5),
``intent_simplified``. L'anno di riferimento non sta in fattura (una
dichiarazione per il 2027 si presenta spesso a dicembre 2026): lo confronta
:func:`intent_usage`, che conosce la dichiarazione.
"""
from __future__ import annotations

import copy
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

from .enums import VatNature
from .models import ManagementData
from .money import D, q2

if TYPE_CHECKING:  # pragma: no cover
    from .models import Advisory, Invoice, LineItem

__all__ = [
    "INTENT_DATA_TYPE", "INTENT_VERIFIED_AS_OF", "IntentDeclaration", "IntentUsage",
    "attach_intent", "intent_references", "intent_usage", "intent_advisories",
]

#: Il ``TipoDato`` che SdI riconosce (specifiche tecniche 1.9.1, 2.2.1.16.1).
INTENT_DATA_TYPE = "INTENTO"
#: Quando le regole sono state rilette sulle fonti.
INTENT_VERIFIED_AS_OF = date(2026, 12, 8)

#: Protocollo di ricezione (17 cifre), separatore, progressivo (6 cifre): la
#: forma dell'esempio delle specifiche. Una forma diversa è un rilievo, non un
#: errore: SdI confronta il protocollo con l'archivio, non con un modello.
_PROTOCOL = re.compile(r"^(\d{17})[-/](\d{6})$")


def _normalize_protocol(value: str) -> str:
    """Il protocollo senza spazi, con «-» come separatore: «/» e «-» sono
    entrambi ammessi, e la stessa dichiarazione va riconosciuta in tutte e due."""
    return "".join((value or "").split()).replace("/", "-")


@dataclass(frozen=True)
class IntentDeclaration:
    """Una dichiarazione d'intento ricevuta da un cliente esportatore abituale.

    ``protocol`` è il protocollo della ricevuta col suo progressivo, come si
    scrive in fattura; ``receipt_date`` la data della ricevuta telematica.
    ``amount`` e ``single_operation`` sono i campi 1 e 2 del modello: l'importo
    di una sola operazione, o il tetto di più operazioni. ``year`` è l'anno di
    riferimento.
    """

    protocol: str
    #: ``None`` solo quando la si rilegge da una fattura che non la porta.
    receipt_date: date | None
    amount: Decimal | None = None
    single_operation: bool = False
    year: int | None = None

    def __post_init__(self) -> None:
        if not (self.protocol or "").strip():
            raise ValueError("Dichiarazione d'intento senza protocollo")
        if self.amount is not None:
            amount = D(self.amount)
            if amount <= 0:
                raise ValueError(f"Dichiarazione d'intento: importo {amount} non positivo")
            object.__setattr__(self, "amount", amount)

    @property
    def normalized_protocol(self) -> str:
        return _normalize_protocol(self.protocol)

    @property
    def well_formed(self) -> bool:
        """Il protocollo ha la forma dell'esempio delle specifiche."""
        return _PROTOCOL.fullmatch(self.normalized_protocol) is not None

    def as_management_data(self) -> ManagementData:
        """Il blocco ``AltriDatiGestionali`` che la cita in fattura."""
        return ManagementData(INTENT_DATA_TYPE, text=self.protocol.strip(),
                              date=self.receipt_date)

    @classmethod
    def from_management_data(cls, data: ManagementData) -> IntentDeclaration | None:
        """La dichiarazione citata da un blocco ``INTENTO``, ``None`` per gli altri.

        Importo e anno non stanno in fattura: tornano ``None``.
        """
        if data.kind.strip().upper() != INTENT_DATA_TYPE or not (data.text or "").strip():
            return None
        return cls(protocol=(data.text or "").strip(), receipt_date=data.date)


def _intent_entries(line: LineItem) -> list[ManagementData]:
    return [d for d in line.management_data if d.kind.strip().upper() == INTENT_DATA_TYPE]


def intent_references(invoice: Invoice) -> list[IntentDeclaration]:
    """Le dichiarazioni d'intento citate dalla fattura, una per protocollo."""
    seen: dict[str, IntentDeclaration] = {}
    for line in invoice.lines:
        for data in _intent_entries(line):
            found = IntentDeclaration.from_management_data(data)
            if found is not None:
                seen.setdefault(found.normalized_protocol, found)
    return list(seen.values())


def attach_intent(invoice: Invoice, declaration: IntentDeclaration, *,
                  lines: Iterable[int] | None = None) -> Invoice:
    """Una copia di ``invoice`` le cui righe N3.5 citano ``declaration``.

    ``lines`` (numeri di riga da 1) sceglie le righe quando un cliente ha più
    dichiarazioni aperte; senza, sono tutte le righe N3.5 che non citano già
    una dichiarazione. Solleva ``ValueError`` se una riga scelta non è N3.5 o
    se non ce n'è nessuna: la dichiarazione serve a fatturare senza IVA, e su
    una riga con l'IVA non significa niente.
    """
    out = copy.deepcopy(invoice)
    if lines is None:
        targets = [i for i, ln in enumerate(out.lines, start=1)
                   if ln.nature is VatNature.NOT_TAXABLE_DECLARATION_INTENT
                   and not _intent_entries(ln)]
    else:
        targets = list(lines)
    if not targets:
        raise ValueError(
            "Nessuna riga N3.5 a cui collegare la dichiarazione d'intento: le operazioni "
            "verso un esportatore abituale si fatturano con aliquota 0 e natura N3.5")
    for number in targets:
        if not 1 <= number <= len(out.lines):
            raise ValueError(f"La riga {number} non esiste (il documento ha "
                             f"{len(out.lines)} righe)")
        line = out.lines[number - 1]
        if line.nature is not VatNature.NOT_TAXABLE_DECLARATION_INTENT:
            raise ValueError(
                f"Riga {number} '{line.description}': non è N3.5, la dichiarazione "
                "d'intento non la riguarda")
        if any(_normalize_protocol(d.text or "") == declaration.normalized_protocol
               for d in _intent_entries(line)):
            continue
        line.management_data.append(declaration.as_management_data())
    return out


@dataclass(frozen=True)
class IntentUsage:
    """Quanto è stato fatturato su una dichiarazione d'intento.

    ``used`` è l'imponibile N3.5 delle righe che citano il protocollo, al netto
    delle note di credito. ``remaining`` e ``exceeded`` hanno senso solo se la
    dichiarazione porta un importo.
    """

    declaration: IntentDeclaration
    used: Decimal
    documents: tuple[str, ...]
    #: I documenti datati prima della ricevuta della dichiarazione.
    before_receipt: tuple[str, ...] = ()
    #: I documenti di un anno diverso da quello della dichiarazione.
    other_year: tuple[str, ...] = ()

    @property
    def remaining(self) -> Decimal | None:
        if self.declaration.amount is None:
            return None
        return q2(self.declaration.amount - self.used)

    @property
    def exceeded(self) -> bool:
        return self.declaration.amount is not None and self.used > self.declaration.amount

    @property
    def reused(self) -> bool:
        """Una dichiarazione per «una sola operazione» citata da più fatture."""
        return self.declaration.single_operation and len(self.documents) > 1


def _taxable_on(invoice: Invoice, protocol: str) -> Decimal:
    """L'imponibile N3.5 di ``invoice`` che cita ``protocol``.

    Uno sconto di documento sul riepilogo N3.5 riduce l'imponibile: si ripartisce
    sulle righe in proporzione, così due dichiarazioni sulla stessa fattura
    restano separate e una sola lo prende per intero.
    """
    n35 = VatNature.NOT_TAXABLE_DECLARATION_INTENT
    matching = Decimal("0")
    all_n35 = Decimal("0")
    for line in invoice.lines:
        if line.nature is not n35:
            continue
        all_n35 += line.total
        if any(_normalize_protocol(d.text or "") == protocol for d in _intent_entries(line)):
            matching += line.total
    if not matching:
        return Decimal("0")
    adjustment = sum((ac.signed for ac in invoice.allowances_charges
                      if invoice.allowance_bucket(ac)[1] is n35), Decimal("0"))
    if adjustment and all_n35:
        matching += adjustment * matching / all_n35
    return q2(matching)


def intent_usage(declaration: IntentDeclaration,
                 documents: Iterable[Invoice]) -> IntentUsage:
    """Il conto di una dichiarazione d'intento sui documenti emessi.

    Conta le fatture (e le note di debito) che la citano, e sottrae le note di
    credito che la citano: una nota di credito su un'operazione N3.5 restituisce
    plafond. I documenti senza righe che citano il protocollo non contano —
    anche se sono N3.5 verso lo stesso cliente, perché potrebbero riferirsi a
    un'altra dichiarazione.
    """
    protocol = declaration.normalized_protocol
    used = Decimal("0")
    cited: list[str] = []
    early: list[str] = []
    other_year: list[str] = []
    for doc in documents:
        amount = _taxable_on(doc, protocol)
        if not amount:
            continue
        if doc.document_type.is_credit_note:
            used -= amount
            continue
        used += amount
        cited.append(doc.number)
        if declaration.receipt_date is not None and doc.date < declaration.receipt_date:
            early.append(doc.number)
        if declaration.year is not None and doc.date.year != declaration.year:
            other_year.append(doc.number)
    return IntentUsage(declaration, q2(used), tuple(cited), tuple(early), tuple(other_year))


def intent_advisories(invoice: Invoice) -> list[Advisory]:
    """I rilievi sulla dichiarazione d'intento di un documento italiano."""
    from .models import Advisory

    n35 = VatNature.NOT_TAXABLE_DECLARATION_INTENT
    out: list[Advisory] = []
    if invoice.document_type.is_simplified:
        if any(ln.nature is n35 for ln in invoice.lines):
            out.append(Advisory(
                "intent_simplified",
                "Fattura semplificata con righe N3.5: il tracciato semplificato non ha "
                "AltriDatiGestionali e non può citare la dichiarazione d'intento, che va "
                "indicata in fattura. Emettere una fattura ordinaria."))
        return out
    for number, line in enumerate(invoice.lines, start=1):
        entries = _intent_entries(line)
        where = f"Riga {number} '{line.description}'"
        if line.nature is n35 and not entries and not invoice.issued_by_buyer:
            out.append(Advisory(
                "intent_missing",
                f"{where}: operazione N3.5 senza gli estremi della dichiarazione d'intento. "
                "Vanno indicati in fattura (art. 1 c.1 lett. c DL 746/1983) in "
                "AltriDatiGestionali, TipoDato INTENTO: usare attach_intent()."))
        if entries and line.nature is not n35:
            out.append(Advisory(
                "intent_not_n35",
                f"{where}: cita una dichiarazione d'intento ma non è N3.5. Le operazioni "
                "verso un esportatore abituale che usa il plafond sono non imponibili N3.5."))
        for data in entries:
            protocol = (data.text or "").strip()
            if not _PROTOCOL.fullmatch(_normalize_protocol(protocol)):
                out.append(Advisory(
                    "intent_protocol_format",
                    f"{where}: protocollo della dichiarazione d'intento «{protocol}» non nella "
                    "forma delle specifiche: protocollo di ricezione e progressivo separati da "
                    "«-» o «/» (es. 08060120341234567-000001)."))
            if data.date is None:
                out.append(Advisory(
                    "intent_no_date",
                    f"{where}: dichiarazione d'intento senza la data della ricevuta "
                    "telematica (RiferimentoData), che le specifiche chiedono."))
            elif data.date > invoice.date:
                out.append(Advisory(
                    "intent_after_invoice",
                    f"{where}: la ricevuta della dichiarazione d'intento ({data.date:%d/%m/%Y}) "
                    f"è successiva alla fattura ({invoice.date:%d/%m/%Y}): la fattura si emette "
                    "senza IVA in base a una dichiarazione già presentata."))
    return out
