"""Registri IVA e liquidazione periodica.

Il pacchetto produceva i documenti ma non sapeva dire quanta IVA si deve
versare. Questo modulo fa i conti che un'attività fa coi documenti emessi e
ricevuti::

    fatture emesse ───┐
    corrispettivi ────┼─► build_ledger(…) ─► registri + movimenti IVA
    fatture ricevute ─┘                         │
                                                ├─► settle(ledger, periodo)   VP2…VP14
                                                ├─► settle_year(ledger, anno)  la catena dei riporti
                                                └─► analytical_advance(…)      acconto di dicembre

**Un documento non è un movimento.** Il registro dice *che cosa* è stato
emesso o ricevuto; la liquidazione chiede *quando* ogni euro di imposta conta.
Le due date divergono per costruzione: una fattura in IVA per cassa sta nel
registro di marzo e la sua imposta arriva quando il cliente paga, in parte o
dopo un anno; una fattura in scissione dei pagamenti sta nel registro ma la sua
imposta non arriva mai, perché la versa il cliente pubblico; un'integrazione
TD16-TD19 sta in due registri e pesa sia a debito sia a credito. Per questo
:func:`build_ledger` produce le righe dei registri **e** i movimenti
(:class:`VatMovement`, ognuno con la sua data e la riga della comunicazione
LIPE in cui finisce), e :func:`settle` somma solo i movimenti.

Le regole e le loro fonti, verificate il 26 dicembre 2026
(:data:`LEDGER_VERIFIED_AS_OF`), con gli indirizzi in ``docs/LEDGER.md``:

* liquidazione mensile entro il 16, detrazione dei documenti ricevuti e
  annotati entro il 15 del mese dopo l'operazione nel mese dell'operazione,
  salvo il cambio d'anno: art. 1 c.1 DPR 100/1998; vale anche per i trimestrali
  (circolare 14/E del 17 giugno 2019, § 3.4);
* versamento non dovuto fino a **100 euro**, che si somma al periodo dopo e va
  comunque versato entro il 16 dicembre (mensili) o il 16 novembre
  (trimestrali): art. 1 c.4 DPR 100/1998 e art. 7 c.1 lett. a DPR 542/1999 come
  modificati dall'art. 9 D.Lgs. 1/2024 (circolare 9/E del 2 maggio 2024);
* interessi dell'**1%** per chi liquida trimestralmente per opzione, quarto
  trimestre con la dichiarazione annuale: art. 7 c.1 lett. b e c.3 DPR
  542/1999;
* righi, formule e arrotondamento della comunicazione LIPE: istruzioni del
  modello in vigore («IVA period_2024»);
* acconto di dicembre all'88% (storico, previsionale), al 100% sulle operazioni
  dall'1 al 20 dicembre (analitico), non dovuto sotto 103,29 euro: art. 6
  L. 405/1990 e art. 15 c.1 DL 155/1993;
* IVA per cassa: art. 32-bis DL 83/2012 e pieghevole dell'Agenzia sul regime;
  scissione dei pagamenti: art. 17-ter DPR 633/72 e art. 2 c.2 DM 23/01/2015
  (circolare 15/E del 2015); integrazioni: art. 17 c.5 DPR 633/72 e art. 47
  DL 331/1993; corrispettivi poi fatturati scorporati dal giorno: FAQ n. 45
  dell'Agenzia sulla fatturazione elettronica e risposta n. 7 del 2019.

Dal **1° gennaio 2027** le stesse regole stanno in tre testi unici. Il testo
unico IVA (D.Lgs. 19 gennaio 2026 n. 10) abroga il DPR 633/72, la L. 405/1990 e i
commi del D.Lgs. 127/2015 sui corrispettivi: effettuazione ed esigibilità art. 24,
detrazione art. 56, inversione contabile art. 64, scissione art. 65, corrispettivi
telematici art. 82, registri artt. 86-88, scorporo art. 109, acconto art. 111,
IVA per cassa art. 132. La LIPE passa all'art. 51 del D.Lgs. 141/2026, i termini
di versamento agli artt. 8 e 11 del D.Lgs. 33/2025. Il DPR 100/1998 e il DPR
542/1999 restano. I numeri cambiano, le regole usate qui no.

Ciò che la legge lascia al contribuente (mensile o trimestrale, metodo
dell'acconto, quanto credito dell'anno prima usare, percentuale di
detraibilità) è sempre un parametro: il modulo non sceglie al posto suo.
"""
from __future__ import annotations

import calendar
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import Enum

from ._fields import member
from .commerce import Takings
from .deadlines import fifteenth_of_next_month
from .enums import DocumentType, VatNature
from .errors import ValidationError
from .i18n import translate
from .models import Advisory, Invoice, Party
from .money import D, q2
from .payments import Collection, _split_cents, amount_due
from .receipt import CommercialDocument

__all__ = [
    "LEDGER_VERIFIED_AS_OF",
    "MINIMUM_PAYMENT",
    "QUARTERLY_INTEREST",
    "ADVANCE_PERCENT",
    "ADVANCE_MINIMUM",
    "LIPE_ROWS",
    "Frequency",
    "Register",
    "Chargeability",
    "LedgerRow",
    "AdvanceMethod",
    "VatPeriod",
    "Sale",
    "Purchase",
    "TakingsDay",
    "takings_days",
    "RegisterLine",
    "RegisterEntry",
    "VatMovement",
    "VatLedger",
    "build_ledger",
    "scorporo",
    "VatAdvance",
    "december_advance",
    "historical_advance_base",
    "analytical_advance",
    "VatSettlement",
    "settle",
    "settle_year",
    "lipe_label",
]

#: Quando le regole di questo modulo sono state rilette sulle fonti.
LEDGER_VERIFIED_AS_OF = date(2026, 12, 26)

#: Sotto questa soglia (inclusa) il versamento periodico non si fa e si somma
#: al periodo successivo (art. 1 c.4 DPR 100/1998; art. 7 c.1 lett. a DPR
#: 542/1999; entrambi così dal 2024, art. 9 D.Lgs. 1/2024). Era 25,82 euro.
MINIMUM_PAYMENT = Decimal("100.00")

#: Maggiorazione per chi liquida trimestralmente per opzione (art. 7 c.3 DPR
#: 542/1999; rigo VP12 della comunicazione LIPE), in percento.
QUARTERLY_INTEREST = Decimal("1")

#: Acconto con i metodi storico e previsionale, in percento (art. 6 c.2 L.
#: 405/1990, misura portata all'88% dall'art. 15 c.1 DL 155/1993; dal 2027 art.
#: 111 c.1 D.Lgs. 10/2026).
ADVANCE_PERCENT = Decimal("88")

#: Un acconto inferiore non si versa (art. 6 c.4 L. 405/1990, «lire 200.000»;
#: art. 111 c.4 D.Lgs. 10/2026; istruzioni LIPE, rigo VP13).
ADVANCE_MINIMUM = Decimal("103.29")

#: Acconto dei soggetti dei settori di telecomunicazioni, acqua, energia e
#: rifiuti sopra i 2 milioni di versamenti (art. 1 c.471 L. 311/2004; art. 111
#: c.7 D.Lgs. 10/2026): 97% della media dei versamenti trimestrali dell'anno.
UTILITIES_ADVANCE_PERCENT = Decimal("97")

#: I righi della comunicazione LIPE che portano importi.
LIPE_ROWS: tuple[str, ...] = ("VP2", "VP3", "VP4", "VP5", "VP6", "VP7", "VP8", "VP9", "VP10",
                              "VP11", "VP12", "VP13", "VP14")

_HUNDRED = Decimal("100")
_ZERO = Decimal("0")

_INTEGRATIONS = frozenset({DocumentType.REVERSE_CHARGE_INTERNAL,
                           DocumentType.SELF_INVOICE_FOREIGN_SERVICES,
                           DocumentType.INTRA_EU_GOODS, DocumentType.SELF_INVOICE_ART17})
#: Tipi di cui il pacchetto non sa dire con certezza come pesano nella
#: liquidazione (versamento con F24 a parte, depositi IVA, San Marino) o che
#: non sono fatture (TD29 è una comunicazione): restano fuori, con un rilievo.
_NOT_MODELLED = frozenset({DocumentType.SELF_INVOICE_REGULARIZATION,
                           DocumentType.SELF_INVOICE_PLAFOND,
                           DocumentType.VAT_WAREHOUSE_EXTRACTION,
                           DocumentType.VAT_WAREHOUSE_EXTRACTION_VAT,
                           DocumentType.SAN_MARINO_PURCHASE,
                           DocumentType.OMITTED_INVOICE_REPORT})
#: Importi che non sono operazioni rilevanti ai fini IVA e non entrano nel
#: totale delle operazioni attive (VP2): gli esclusi dall'art. 15 e i «non
#: soggetti, altri casi». I non soggetti per territorialità (N2.1) sì: le
#: istruzioni LIPE li vogliono quando la fattura è obbligatoria.
_OUTSIDE_VOLUME = frozenset({VatNature.EXCLUDED, VatNature.NOT_SUBJECT})
#: Negli acquisti (VP3) restano fuori solo le somme escluse dall'art. 15.
_OUTSIDE_PURCHASES = frozenset({VatNature.EXCLUDED})


# ── periodi ───────────────────────────────────────────────────────────────


class Frequency(str, Enum):
    """Ogni quanto si liquida. Il trimestre è un'opzione del contribuente (art.
    7 DPR 542/1999) con limiti di volume d'affari che il pacchetto non giudica."""

    MONTHLY = "monthly"
    QUARTERLY = "quarterly"


@dataclass(frozen=True)
class VatPeriod:
    """Un mese o un trimestre di liquidazione."""

    year: int
    index: int
    frequency: Frequency = Frequency.MONTHLY

    def __post_init__(self) -> None:
        object.__setattr__(self, "frequency", Frequency(self.frequency))
        if not 1 <= self.index <= self._count:
            raise ValidationError(
                f"Periodo {self.index} fuori intervallo (1-{self._count})")

    @property
    def _count(self) -> int:
        return 12 if self.frequency is Frequency.MONTHLY else 4

    @classmethod
    def month(cls, year: int, month: int) -> VatPeriod:
        return cls(year, month, Frequency.MONTHLY)

    @classmethod
    def quarter(cls, year: int, quarter: int) -> VatPeriod:
        return cls(year, quarter, Frequency.QUARTERLY)

    @classmethod
    def containing(cls, day: date, frequency: Frequency = Frequency.MONTHLY) -> VatPeriod:
        if Frequency(frequency) is Frequency.MONTHLY:
            return cls(day.year, day.month, Frequency.MONTHLY)
        return cls(day.year, (day.month - 1) // 3 + 1, Frequency.QUARTERLY)

    @property
    def start(self) -> date:
        first = self.index if self.frequency is Frequency.MONTHLY else 3 * (self.index - 1) + 1
        return date(self.year, first, 1)

    @property
    def end(self) -> date:
        last = self.index if self.frequency is Frequency.MONTHLY else 3 * self.index
        return date(self.year, last, calendar.monthrange(self.year, last)[1])

    def contains(self, day: date) -> bool:
        return self.start <= day <= self.end

    @property
    def is_last_of_year(self) -> bool:
        return self.index == self._count

    def next(self) -> VatPeriod:
        if self.is_last_of_year:
            return VatPeriod(self.year + 1, 1, self.frequency)
        return VatPeriod(self.year, self.index + 1, self.frequency)

    def previous(self) -> VatPeriod:
        if self.index == 1:
            return VatPeriod(self.year - 1, self._count, self.frequency)
        return VatPeriod(self.year, self.index - 1, self.frequency)

    @property
    def label(self) -> str:
        if self.frequency is Frequency.MONTHLY:
            return f"{self.year}-{self.index:02d}"
        return f"{self.year}-T{self.index}"

    def payment_due(self, *, q4_with_annual_return: bool = True) -> date:
        """La scadenza **nominale** del versamento.

        Il 16 del mese dopo (art. 1 c.1 e c.4 DPR 100/1998); per i trimestri il
        16 del secondo mese dopo (art. 7 c.1 lett. a DPR 542/1999) e il quarto
        col saldo annuale, entro il 16 marzo (lett. b). Chi liquida a trimestre
        per legge (art. 74 c.4 DPR 633/72) versa il quarto entro il 16 febbraio
        (istruzioni LIPE): ``q4_with_annual_return=False``.

        Nominale: un termine che cade di sabato o in un festivo slitta al primo
        giorno lavorativo (art. 18 c.1 D.Lgs. 241/1997; dal 2027 art. 8 c.1 D.Lgs.
        33/2025), e quelli fra l'1 e il 20 agosto al 20 agosto (art. 37 c.11-bis
        DL 223/2006, richiamato nella circolare 9/E del 2024; dal 2027 art. 11
        D.Lgs. 33/2025). Il calendario dei festivi lo conosce chi incorpora il
        pacchetto.
        """
        if self.frequency is Frequency.MONTHLY:
            nxt = self.next()
            return date(nxt.year, nxt.index, 16)
        if self.index == 4:
            return date(self.year + 1, 3 if q4_with_annual_return else 2, 16)
        return date(self.year, 3 * self.index + 2, 16)


# ── registri ──────────────────────────────────────────────────────────────


class Register(str, Enum):
    """I tre registri IVA."""

    #: Registro delle fatture emesse (art. 23 DPR 633/72; dal 2027 art. 86).
    SALES = "sales"
    #: Registro dei corrispettivi (art. 24; dal 2027 art. 87). Con il
    #: registratore telematico la trasmissione sostituisce l'annotazione (art. 2
    #: c.1 D.Lgs. 127/2015; dal 2027 art. 82 c.1 D.Lgs. 10/2026), ma la
    #: liquidazione resta fatta su quei numeri.
    TAKINGS = "takings"
    #: Registro degli acquisti (art. 25; dal 2027 art. 88).
    PURCHASES = "purchases"

    def label(self, locale: str = "it") -> str:
        return translate(f"ledger.register.{self.value}", locale)


class Chargeability(str, Enum):
    """Come l'imposta di un documento arriva alla liquidazione."""

    #: Nel periodo dell'operazione (art. 6 c.5 primo periodo DPR 633/72; dal
    #: 2027 art. 24 c.5 D.Lgs. 10/2026).
    IMMEDIATE = "immediate"
    #: IVA per cassa: all'incasso, in proporzione, o dopo un anno (art.
    #: 32-bis DL 83/2012).
    CASH_ACCOUNTING = "cash_accounting"
    #: Esigibilità differita senza termine annuale (art. 6 c.5 secondo
    #: periodo DPR 633/72: farmacie verso enti, soci, autotrasportatori).
    DEFERRED = "deferred"
    #: Scissione dei pagamenti: nel registro, mai nella liquidazione del
    #: fornitore (art. 2 c.2 DM 23/01/2015).
    SPLIT_PAYMENT = "split_payment"
    #: Integrazione o autofattura TD16-TD19: a debito e a credito.
    REVERSE_CHARGE = "reverse_charge"


class LedgerRow(str, Enum):
    """Dove finisce un movimento nella comunicazione LIPE."""

    VP2 = "VP2"      # operazioni attive, imponibile
    VP3 = "VP3"      # operazioni passive, imponibile
    VP4 = "VP4"      # IVA esigibile
    VP5 = "VP5"      # IVA detratta
    #: Corrispettivi lordi: imponibile (VP2) e imposta (VP4) si ricavano per
    #: scorporo sul totale del periodo, non giorno per giorno.
    TAKINGS = "takings"


@dataclass(frozen=True)
class RegisterLine:
    """Una riga di registro: un'aliquota (o una natura) di un documento.

    Importi col **segno**: negativi per le note di credito. ``gross`` è il
    corrispettivo lordo (per le fatture ``taxable + tax``); per i corrispettivi
    imponibile e imposta sono lo scorporo del giorno, solo informativo: la
    liquidazione scorpora il totale del periodo (vedi :func:`scorporo`).
    """

    vat_rate: Decimal
    nature: VatNature | None
    taxable: Decimal
    tax: Decimal
    gross: Decimal
    #: Solo acquisti: la parte di ``tax`` che si detrae.
    deductible: Decimal = _ZERO
    deductible_percent: Decimal | None = None
    exemption_reason: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {"vat_rate": f"{self.vat_rate:.2f}",
                "nature": self.nature.value if self.nature else None,
                "taxable": f"{self.taxable:.2f}", "tax": f"{self.tax:.2f}",
                "gross": f"{self.gross:.2f}", "deductible": f"{self.deductible:.2f}",
                "deductible_percent": (f"{self.deductible_percent}"
                                       if self.deductible_percent is not None else None),
                "exemption_reason": self.exemption_reason}


@dataclass(frozen=True)
class RegisterEntry:
    """Un documento annotato in un registro."""

    register: Register
    #: Numero progressivo nel registro, per anno.
    protocol: int
    number: str
    #: La data del documento.
    issued: date
    #: Il giorno a cui l'annotazione si riferisce: l'operazione per le vendite
    #: (art. 23: «con riferimento allo stesso mese di effettuazione»), l'annotazione
    #: per gli acquisti, il giorno per i corrispettivi.
    recorded: date
    document_type: DocumentType | None
    counterparty: str
    counterparty_id: str | None
    lines: tuple[RegisterLine, ...]
    chargeability: Chargeability
    #: ``False`` quando l'imposta non entra nella liquidazione (scissione dei
    #: pagamenti, fattura del fornitore già integrata da un TD16).
    in_settlement: bool = True
    received: date | None = None
    note: str | None = None

    @property
    def taxable(self) -> Decimal:
        return q2(sum((ln.taxable for ln in self.lines), _ZERO))

    @property
    def tax(self) -> Decimal:
        return q2(sum((ln.tax for ln in self.lines), _ZERO))

    @property
    def deductible(self) -> Decimal:
        return q2(sum((ln.deductible for ln in self.lines), _ZERO))

    @property
    def gross(self) -> Decimal:
        return q2(sum((ln.gross for ln in self.lines), _ZERO))

    def to_dict(self) -> dict[str, object]:
        return {"register": self.register.value, "protocol": self.protocol,
                "number": self.number, "issued": self.issued.isoformat(),
                "recorded": self.recorded.isoformat(),
                "document_type": self.document_type.value if self.document_type else None,
                "counterparty": self.counterparty, "counterparty_id": self.counterparty_id,
                "chargeability": self.chargeability.value, "in_settlement": self.in_settlement,
                "received": self.received.isoformat() if self.received else None,
                "note": self.note, "taxable": f"{self.taxable:.2f}", "tax": f"{self.tax:.2f}",
                "deductible": f"{self.deductible:.2f}",
                "lines": [ln.to_dict() for ln in self.lines]}


@dataclass(frozen=True)
class VatMovement:
    """Un importo che entra in una liquidazione, il giorno in cui conta."""

    on: date
    row: LedgerRow
    amount: Decimal
    register: Register
    document: str
    #: Il giorno di annotazione (per l'acconto analitico, che guarda le
    #: annotazioni dall'1 al 20 dicembre).
    recorded: date
    vat_rate: Decimal | None = None
    nature: VatNature | None = None
    reason: str = ""
    #: Solo per la detrazione di una fattura ricevuta: il giorno dell'operazione,
    #: da cui si conta il termine per detrarre nel mese prima.
    operation: date | None = None


# ── ciò che il chiamante sa e il documento no ─────────────────────────────


@dataclass
class Sale:
    """Una fattura emessa, con ciò che il registro non legge dal documento.

    * ``collections``: gli incassi: servono solo alle fatture ad esigibilità
      differita (``EsigibilitaIVA`` D), la cui imposta arriva con l'incasso.
    * ``operation_date``: la data di effettuazione quando non è quella del
      documento (per una differita TD24 si prende da sé l'ultimo DDT).
    * ``no_time_limit``: il cessionario è stato assoggettato a una procedura
      concorsuale prima dell'anno: per l'IVA per cassa il limite annuale non si
      applica (art. 32-bis c.1 DL 83/2012).
    * ``protocol``: il numero che la fattura ha già nel registro, per chi lo ha
      stampato. Senza, lo assegna :func:`build_ledger`.
    """

    invoice: Invoice
    collections: Sequence[Collection] = ()
    operation_date: date | None = None
    no_time_limit: bool = False
    protocol: int | None = None


@dataclass
class Purchase:
    """Una fattura ricevuta, col giorno in cui è arrivata e quanto se ne detrae.

    * ``received``: il giorno di ricezione (da SdI); ``recorded`` quello di
      annotazione nel registro, predefinito uguale.
    * ``deductible_percent``: la detraibilità del documento (per esempio 40
      per le autovetture, art. 19-bis1 DPR 633/72); ``line_deductible``
      ``{indice riga: percento}`` la cambia riga per riga (indici da 0).
    * ``payments``: i pagamenti al fornitore: contano solo per chi è in IVA
      per cassa, che detrae quando paga.
    * ``deduct_on``: il giorno in cui si esercita la detrazione, quando non è
      quello che il pacchetto ricava (vedi :func:`build_ledger`). Il diritto si
      può esercitare anche dopo, fino alla dichiarazione del secondo anno
      successivo (art. 19 c.1 DPR 633/72): è una scelta, quindi un parametro.
    * ``protocol``: il numero che la fattura ha già nel registro.
    * ``operation_date``: il giorno dell'operazione quando non è la data della
      fattura. Per una differita TD24 si prende da sé l'ultimo DDT che cita, e la
      detrazione può andare nel mese delle consegne (art. 1 c.1 DPR 100/1998).
    """

    invoice: Invoice
    received: date
    recorded: date | None = None
    deductible_percent: Decimal | int | str = Decimal("100")
    line_deductible: Mapping[int, Decimal | int | str] = field(default_factory=dict)
    payments: Sequence[Collection] = ()
    deduct_on: date | None = None
    protocol: int | None = None
    operation_date: date | None = None


@dataclass
class TakingsDay:
    """I corrispettivi di un giorno, **lordi**, per aliquota e natura.

    Netti di resi e annulli, e già senza le vendite poi fatturate: «l'ammontare
    dei corrispettivi oggetto di fatturazione andrà scorporato dal totale dei
    corrispettivi giornalieri» (Agenzia delle Entrate, FAQ n. 45 sulla
    fatturazione elettronica, aggiornata il 23/04/2021). ``invoiced`` sono i
    numeri dei documenti commerciali tolti per quel motivo.
    """

    on: date
    gross: Mapping[tuple[Decimal, VatNature | None], Decimal]
    invoiced: tuple[str, ...] = ()

    @classmethod
    def from_takings(cls, on: date, takings: Takings,
                     invoiced: Sequence[CommercialDocument] = ()) -> TakingsDay:
        """Il giorno dagli incassi di :func:`~einvoice.commerce.daily_takings`.

        Il lordo di ogni aliquota è imponibile più imposta del riepilogo, già al
        netto di resi e annulli; le mance restano fuori, come nel corrispettivo.
        ``invoiced`` sono le vendite del giorno poi fatturate, da togliere.
        """
        gross: dict[tuple[Decimal, VatNature | None], Decimal] = {}
        for summary in takings.vat:
            key = (summary.vat_rate, summary.nature)
            gross[key] = gross.get(key, _ZERO) + summary.taxable + summary.tax
        for doc in invoiced:
            if doc.date != on or doc.kind.reverses:
                raise ValidationError(
                    f"Il documento {doc.number} non è una vendita del {on:%d/%m/%Y}")
            for summary in doc.vat_summary():
                key = (summary.vat_rate, summary.nature)
                gross[key] = gross.get(key, _ZERO) - (summary.taxable + summary.tax)
        return cls(on, {k: q2(v) for k, v in gross.items()}, tuple(d.number for d in invoiced))


def takings_days(documents: Iterable[CommercialDocument], *,
                 invoiced: Iterable[CommercialDocument] = ()) -> list[TakingsDay]:
    """I corrispettivi giorno per giorno dai documenti commerciali.

    Il lordo di ogni aliquota è quello di ogni scontrino (imponibile più
    imposta del suo scorporo, che risomma esattamente al lordo stampato),
    sommato; resi e annulli tolgono. ``invoiced`` sono i documenti di vendita
    per cui poi è stata emessa una fattura: il loro lordo si toglie dal loro
    giorno, perché quell'incasso entra nella liquidazione con la fattura.

    :raises ValidationError: un documento fatturato che non è fra quelli del
        giorno, o che non è una vendita.
    """
    docs = list(documents)
    known = {(d.number, d.date) for d in docs}
    days: dict[date, dict[tuple[Decimal, VatNature | None], Decimal]] = {}
    removed: dict[date, list[str]] = {}
    for doc in docs:
        sign = Decimal("-1") if doc.kind.reverses else Decimal("1")
        bucket = days.setdefault(doc.date, {})
        for summary in doc.vat_summary():
            key = (summary.vat_rate, summary.nature)
            bucket[key] = bucket.get(key, _ZERO) + sign * (summary.taxable + summary.tax)
    for doc in invoiced:
        if (doc.number, doc.date) not in known:
            raise ValidationError(
                f"Il documento commerciale {doc.number} del {doc.date:%d/%m/%Y} è indicato "
                "come fatturato ma non è fra i corrispettivi passati")
        if doc.kind.reverses:
            raise ValidationError(f"Si fattura una vendita, non il reso {doc.number}")
        bucket = days[doc.date]
        for summary in doc.vat_summary():
            key = (summary.vat_rate, summary.nature)
            bucket[key] = bucket.get(key, _ZERO) - (summary.taxable + summary.tax)
        removed.setdefault(doc.date, []).append(doc.number)
    return [TakingsDay(day, {k: q2(v) for k, v in days[day].items()},
                       tuple(removed.get(day, ()))) for day in sorted(days)]


def scorporo(gross: Decimal | int | str, rate: Decimal | int | str) -> tuple[Decimal, Decimal]:
    """Imponibile e imposta di un corrispettivo lordo, come la legge li calcola.

    «Quota imponibile ottenuta dividendo i corrispettivi stessi per 122 [...],
    moltiplicando il quoziente per cento ed arrotondando il prodotto [...] al
    centesimo di euro», e l'imposta «calcolata su» quella quota (art. 27 DPR
    633/72; dal 2027 art. 109 c.2 D.Lgs. 10/2026). Quindi
    ``imposta = imponibile × aliquota``: su qualche lordo la somma differisce
    di un centesimo dal lordo stesso, ed è la regola, non un errore.
    """
    amount, pct = D(gross), D(rate)
    taxable = q2(amount * _HUNDRED / (_HUNDRED + pct))
    return taxable, q2(taxable * pct / _HUNDRED)


# ── il registro costruito ─────────────────────────────────────────────────


@dataclass(frozen=True)
class VatLedger:
    """I tre registri di un insieme di documenti, e i movimenti che ne vengono."""

    sales: tuple[RegisterEntry, ...]
    takings: tuple[RegisterEntry, ...]
    purchases: tuple[RegisterEntry, ...]
    movements: tuple[VatMovement, ...]
    cash_accounting: bool = False
    advisories: tuple[Advisory, ...] = ()

    def entries(self, register: Register, period: VatPeriod | None = None) -> tuple[RegisterEntry, ...]:
        """Le righe di un registro, eventualmente solo quelle riferite a un periodo."""
        rows = {Register.SALES: self.sales, Register.TAKINGS: self.takings,
                Register.PURCHASES: self.purchases}[Register(register)]
        if period is None:
            return rows
        return tuple(e for e in rows if period.contains(e.recorded))

    def summary(self, register: Register, period: VatPeriod) -> list[RegisterLine]:
        """Il riepilogo del registro nel periodo, per aliquota e natura."""
        totals: dict[tuple[Decimal, VatNature | None], list[Decimal]] = {}
        for entry in self.entries(register, period):
            for ln in entry.lines:
                row = totals.setdefault((ln.vat_rate, ln.nature), [_ZERO] * 4)
                row[0] += ln.taxable
                row[1] += ln.tax
                row[2] += ln.gross
                row[3] += ln.deductible
        return [RegisterLine(rate, nature, q2(t[0]), q2(t[1]), q2(t[2]), q2(t[3]))
                for (rate, nature), t in sorted(totals.items(),
                                                key=lambda kv: (kv[0][0], kv[0][1] or ""))]

    def movements_in(self, start: date, end: date) -> tuple[VatMovement, ...]:
        return tuple(m for m in self.movements if start <= m.on <= end)

    def to_dict(self) -> dict[str, object]:
        return {"cash_accounting": self.cash_accounting,
                "sales": [e.to_dict() for e in self.sales],
                "takings": [e.to_dict() for e in self.takings],
                "purchases": [e.to_dict() for e in self.purchases],
                "advisories": [{"code": a.code, "message": a.message} for a in self.advisories]}


def _tax_id(party: Party) -> str | None:
    if party.vat_number:
        return f"{party.country_code}{party.normalized_vat()}"
    return party.normalized_tax_code() or None


def _key(invoice: Invoice) -> tuple[str, str, date, str | None]:
    return (invoice.document_type.value, invoice.number, invoice.date, _tax_id(invoice.seller))


def _passed_twice(invoices: Iterable[Invoice], where: str) -> list[Advisory]:
    """Lo stesso documento più volte nello stesso elenco: l'imposta conterebbe doppia."""
    times = Counter((*_key(invoice), invoice.seller.display_name()) for invoice in invoices
                    if invoice.document_type not in _INTEGRATIONS)
    return [Advisory(
        "ledger_duplicate_document",
        f"Il documento {number} del {day:%d/%m/%Y} compare {count} volte fra {where}: "
        "passarlo una volta sola, o i registri e la liquidazione lo contano più volte.")
        for (_, number, day, *_seller), count in times.items() if count > 1]


def _cites(note: Invoice, invoice: Invoice) -> bool:
    return any(ref.kind == "invoice" and ref.doc_id == invoice.number
               and (ref.date is None or ref.date == invoice.date) for ref in note.references)


def _operation_date(document: Sale | Purchase) -> date:
    if document.operation_date is not None:
        return document.operation_date
    invoice = document.invoice
    if invoice.document_type is DocumentType.DEFERRED_INVOICE:
        ddts = [r.date for r in invoice.references if r.kind == "ddt" and r.date]
        if ddts:
            # Le consegne di una differita sono di un solo mese: la fattura
            # si annota «con riferimento allo stesso mese di effettuazione».
            return min(max(ddts), invoice.date)
    return invoice.date


def _add_year(day: date) -> date:
    """Lo stesso giorno l'anno dopo; il 29 febbraio diventa il 28 (art. 2963 c.c.,
    computo secondo il calendario comune)."""
    try:
        return day.replace(year=day.year + 1)
    except ValueError:
        return day.replace(year=day.year + 1, day=28)


def _default_deduction(operation: date, available: date) -> date:
    """Il giorno in cui la detrazione si esercita, se il chiamante non lo dice.

    Nel mese in cui il documento è ricevuto e annotato; ma un documento
    «ricevuto e annotato entro il 15 del mese successivo a quello di
    effettuazione dell'operazione» si detrae già nel mese dell'operazione,
    «fatta eccezione per i documenti di acquisto relativi ad operazioni
    effettuate nell'anno precedente» (art. 1 c.1 DPR 100/1998; anche per i
    trimestrali, circolare 14/E del 2019, § 3.4). Il più presto che la legge
    consente.
    """
    return operation if _in_time(operation, available) else available


def _in_time(operation: date, available: date) -> bool:
    """Ricevuto e annotato in tempo per detrarre nel mese dell'operazione."""
    return available <= fifteenth_of_next_month(operation) and available.year == operation.year


def _refuse_unlawful_deduction(purchase: Purchase, operation: date, recorded: date) -> None:
    """Una ``deduct_on`` che nessuna liquidazione ammette. Quelle che dipendono
    dalla cadenza le segnala :func:`settle`, che la conosce."""
    chosen, number = purchase.deduct_on, purchase.invoice.number
    if chosen is None:
        return
    if chosen < operation:
        raise ValidationError(
            f"Acquisto {number}: detrazione il {chosen:%d/%m/%Y}, prima "
            f"dell'operazione ({operation:%d/%m/%Y})")
    if chosen.year < purchase.received.year:
        raise ValidationError(
            f"Acquisto {number}: detrazione il {chosen:%d/%m/%Y}, ma il documento è stato ricevuto "
            f"nel {purchase.received.year}. Un'operazione dell'anno prima si detrae da quando è "
            f"annotata, il {recorded:%d/%m/%Y} (art. 1 c.1 DPR 100/1998)")


def _lines(invoice: Invoice, sign: Decimal) -> list[RegisterLine]:
    return [RegisterLine(s.vat_rate, s.nature, sign * s.taxable, sign * s.tax,
                         sign * (s.taxable + s.tax), exemption_reason=s.exemption_reason)
            for s in invoice.vat_summary()]


def _percent(value: Decimal | int | str, where: str) -> Decimal:
    pct = D(value)
    if not _ZERO <= pct <= _HUNDRED:
        raise ValidationError(f"{where}: detraibilità {pct}% fuori da 0-100")
    return pct


def _purchase_lines(purchase: Purchase, sign: Decimal) -> list[RegisterLine]:
    """Le righe del registro acquisti, una per aliquota, natura e detraibilità.

    Con una sola percentuale per documento si applica al riepilogo di ogni
    aliquota. Con percentuali per riga, imponibile e imposta di ogni aliquota
    si dividono fra le percentuali in proporzione ai totali di riga, al
    centesimo (l'imposta in fattura esiste per aliquota, non per riga).
    """
    invoice = purchase.invoice
    where = f"Acquisto {invoice.number}"
    default = _percent(purchase.deductible_percent, where)
    overrides = {int(i): _percent(p, where) for i, p in purchase.line_deductible.items()}
    for i in overrides:
        if not 0 <= i < len(invoice.lines):
            raise ValidationError(f"{where}: la riga {i} non esiste")
    out: list[RegisterLine] = []
    for summary in invoice.vat_summary():
        shares: dict[Decimal, Decimal] = {}
        for i, line in enumerate(invoice.lines):
            if line.vat_rate == summary.vat_rate and line.nature == summary.nature:
                pct = overrides.get(i, default)
                shares[pct] = shares.get(pct, _ZERO) + line.total
        if not shares or len(shares) == 1:
            pcts = list(shares) or [default]
            splits = [(pcts[0], summary.taxable, summary.tax)]
        else:
            pcts = sorted(shares, reverse=True)
            weights = [abs(shares[p]) or Decimal("0.01") for p in pcts]
            taxables = _split_cents(summary.taxable, weights)
            taxes = _split_cents(summary.tax, weights)
            splits = list(zip(pcts, taxables, taxes, strict=True))
        for pct, taxable, tax in splits:
            deductible = q2(tax * pct / _HUNDRED)
            out.append(RegisterLine(summary.vat_rate, summary.nature, sign * taxable, sign * tax,
                                    sign * (taxable + tax), sign * deductible, pct,
                                    summary.exemption_reason))
    return out


def _staged(*, on: Sequence[tuple[date, dict[tuple[Decimal, VatNature | None], Decimal], Decimal]],
            paid: Sequence[tuple[date, Decimal]], cap: date | None
            ) -> list[tuple[date, tuple[Decimal, VatNature | None], Decimal, str]]:
    """L'imposta di una posizione ad esigibilità differita, man mano che diventa esigibile.

    ``on`` sono i documenti della posizione (fattura e note) come ``(giorno,
    imposta per aliquota, dovuto dal cliente)``, già col segno; ``paid`` gli
    incassi. A ogni evento l'imposta esigibile in totale è l'imposta della
    posizione per la quota incassata («in proporzione al rapporto tra la somma
    incassata e il corrispettivo totale», pieghevole dell'Agenzia sull'IVA per
    cassa) o tutta, passato ``cap``; il movimento è la differenza con ciò che
    era già esigibile. Mai retroattivo: una nota arrivata dopo un incasso
    corregge da quel giorno in avanti.
    """
    days = sorted({d for d, _, _ in on} | {d for d, _ in paid} | ({cap} if cap else set()))
    tax: dict[tuple[Decimal, VatNature | None], Decimal] = {}
    recognised: dict[tuple[Decimal, VatNature | None], Decimal] = {}
    due = collected = _ZERO
    out: list[tuple[date, tuple[Decimal, VatNature | None], Decimal, str]] = []
    for day in days:
        reasons = []
        for when, buckets, owed in on:
            if when == day:
                for key, value in buckets.items():
                    tax[key] = tax.get(key, _ZERO) + value
                due += owed
                reasons.append("documento")
        for when, amount in paid:
            if when == day:
                collected += amount
                reasons.append("incasso")
        if cap is not None and day >= cap:
            fraction = Decimal("1")
            if day == cap:
                reasons.append("decorso un anno")
        elif due > 0:
            fraction = min(Decimal("1"), collected / due)
        else:
            fraction = Decimal("1") if collected > 0 else _ZERO
        for key, value in tax.items():
            target = q2(value * fraction)
            delta = target - recognised.get(key, _ZERO)
            if delta:
                out.append((day, key, delta, ", ".join(reasons)))
                recognised[key] = target
    return out


def build_ledger(*, issued: Iterable[Invoice | Sale] = (),
                 received: Iterable[Invoice | Purchase] = (),
                 takings: Iterable[TakingsDay] = (),
                 cash_accounting: bool = False,
                 first_protocol: Mapping[Register | str, int] | None = None) -> VatLedger:
    """I registri IVA e i movimenti di liquidazione dei documenti dati.

    * ``issued``: le fatture emesse (anche come :class:`Sale`, per gli incassi):
      fatture, note di credito e di debito col loro verso, parcelle, acconti,
      differite, autoconsumo.
    * ``received``: le fatture ricevute, lette con :func:`~einvoice.parse_invoice`
      (anche come :class:`Purchase`, per data di ricezione e detraibilità; una
      fattura nuda vale come ricevuta il giorno della sua data e detraibile al
      100%).
    * ``takings``: i corrispettivi giorno per giorno (:func:`takings_days`).
    * ``cash_accounting``: il contribuente ha optato per l'IVA per cassa (art.
      32-bis DL 83/2012). Decide come si leggono le fatture emesse con
      ``EsigibilitaIVA`` D (per cassa, con il limite di un anno, invece che
      differite senza limite) e rinvia la detrazione degli acquisti al pagamento.
    * ``first_protocol``: da che numero parte ogni registro, per chi ne stampa un
      mese per volta: ``{Register.SALES: 213}``. Vale per l'anno del primo
      documento, gli anni dopo ripartono da 1; un registro non nominato parte da 1.
      I corrispettivi di due anni passati insieme continuano la numerazione.

    Le integrazioni TD16-TD19 vanno **in tutti e due i registri** (art. 17 c.5
    DPR 633/72, art. 47 DL 331/1993): l'imposta a debito nelle vendite e la
    stessa, per la parte detraibile, negli acquisti. Si possono passare fra le
    emesse, fra le ricevute o in entrambe (SdI le consegna anche a chi le
    emette): contano una volta sola, con la detraibilità della :class:`Purchase`
    se c'è.

    Non solleva sui documenti sospetti: li annota in ``advisories``.
    """
    first = _first_numbers(first_protocol or {})
    advisories: list[Advisory] = []
    movements: list[VatMovement] = []
    sales_drafts: list[tuple[date, int, dict[str, object]]] = []
    purchase_drafts: list[tuple[date, int, dict[str, object]]] = []
    sales = [s if isinstance(s, Sale) else Sale(s) for s in issued]
    purchases = [p if isinstance(p, Purchase) else Purchase(p, received=p.date) for p in received]
    advisories.extend(_passed_twice((s.invoice for s in sales), "gli emessi"))
    advisories.extend(_passed_twice((p.invoice for p in purchases), "i ricevuti"))

    def move(on: date, row: LedgerRow, amount: Decimal, register: Register, document: str,
             recorded: date, rate: Decimal | None = None, nature: VatNature | None = None,
             reason: str = "", operation: date | None = None) -> None:
        if amount:
            movements.append(VatMovement(on, row, q2(amount), register, document, recorded,
                                         rate, nature, reason, operation))

    # ── integrazioni: una volta sola, nei due registri ────────────────
    integrations: dict[tuple[str, str, date, str | None], tuple[Purchase, date]] = {}
    sale_protocols = {_key(s.invoice): s.protocol for s in sales}
    for p in purchases:
        if p.invoice.document_type in _INTEGRATIONS:
            integrations.setdefault(_key(p.invoice), (p, p.invoice.date))
    for s in sales:
        if s.invoice.document_type in _INTEGRATIONS and _key(s.invoice) not in integrations:
            integrations[_key(s.invoice)] = (
                Purchase(s.invoice, received=s.operation_date or s.invoice.date),
                s.operation_date or s.invoice.date)
    integrated: set[tuple[str, date | None, str | None]] = set()
    for p, vat_day in integrations.values():
        inv = p.invoice
        for ref in inv.references:
            if ref.kind == "invoice":
                integrated.add((ref.doc_id, ref.date, _tax_id(inv.seller)))
        lines = _purchase_lines(p, Decimal("1"))
        debit_lines = _lines(inv, Decimal("1"))
        recorded = p.recorded or p.received
        deduct = p.deduct_on or vat_day
        # Nelle vendite la controparte è il fornitore: «ovvero, nelle ipotesi di
        # cui al secondo comma dell'art. 17, del cedente o del prestatore» (art. 23).
        sales_drafts.append((vat_day, len(sales_drafts), {
            "register": Register.SALES, "number": inv.number, "issued": inv.date, "recorded": vat_day,
            "document_type": inv.document_type, "counterparty": inv.seller.display_name(),
            "counterparty_id": _tax_id(inv.seller), "lines": tuple(debit_lines),
            "chargeability": Chargeability.REVERSE_CHARGE, "note": "integrazione",
            "protocol": sale_protocols.get(_key(inv))}))
        purchase_drafts.append((recorded, len(purchase_drafts), {
            "register": Register.PURCHASES, "number": inv.number, "issued": inv.date, "recorded": recorded,
            "document_type": inv.document_type, "counterparty": inv.seller.display_name(),
            "counterparty_id": _tax_id(inv.seller), "lines": tuple(lines),
            "chargeability": Chargeability.REVERSE_CHARGE, "received": p.received,
            "note": "integrazione", "protocol": p.protocol}))
        for ln in debit_lines:
            move(vat_day, LedgerRow.VP4, ln.tax, Register.SALES, inv.number, vat_day,
                 ln.vat_rate, ln.nature, "integrazione")
        for ln in lines:
            if ln.nature not in _OUTSIDE_PURCHASES:
                move(recorded, LedgerRow.VP3, ln.taxable, Register.PURCHASES, inv.number,
                     recorded, ln.vat_rate, ln.nature, "integrazione")
            move(deduct, LedgerRow.VP5, ln.deductible, Register.PURCHASES, inv.number,
                 recorded, ln.vat_rate, ln.nature, "integrazione")

    # ── fatture emesse ────────────────────────────────────────────────
    deferred_invoices = {
        _key(s.invoice): s for s in sales
        if s.invoice.resolved_exigibility() == "D"
        and not s.invoice.document_type.corrects_an_earlier_document
        and s.invoice.document_type not in _INTEGRATIONS}
    linked: dict[tuple[str, str, date, str | None], list[Sale]] = {k: [] for k in deferred_invoices}
    for s in sales:
        inv = s.invoice
        kind = inv.document_type
        if kind in _INTEGRATIONS:
            continue
        if kind in _NOT_MODELLED:
            advisories.append(Advisory(
                "ledger_type_not_modelled",
                f"Documento {inv.number} di tipo {kind.value}: il pacchetto non sa come pesa "
                "nella liquidazione e non lo ha registrato. Annotarlo a mano."))
            continue
        sign = Decimal("-1") if kind.is_credit_note else Decimal("1")
        exigibility = inv.resolved_exigibility()
        if exigibility == "S":
            chargeability = Chargeability.SPLIT_PAYMENT
        elif exigibility == "D":
            chargeability = (Chargeability.CASH_ACCOUNTING if cash_accounting
                             else Chargeability.DEFERRED)
        else:
            chargeability = Chargeability.IMMEDIATE
        operation = _operation_date(s)
        lines = _lines(inv, sign)
        if kind is DocumentType.DEFERRED_INVOICE_TRIANGULAR and s.operation_date is None:
            advisories.append(Advisory(
                "ledger_td25_month",
                f"Fattura {inv.number} TD25: l'imposta è esigibile nel mese successivo a quello "
                "della cessione (art. 6 c.5 DPR 633/72). Indicare la data con "
                "Sale(operation_date=…); qui conta la data del documento."))
        if (chargeability is Chargeability.CASH_ACCOUNTING
                and not (inv.buyer.vat_number or "").strip()):
            advisories.append(Advisory(
                "ledger_cash_accounting_consumer",
                f"Fattura {inv.number} per cassa verso un cliente senza partita IVA: l'IVA per "
                "cassa vale solo verso chi agisce nell'esercizio d'impresa, arte o professione "
                "(art. 32-bis c.1 DL 83/2012)."))
        sales_drafts.append((operation, len(sales_drafts), {
            "register": Register.SALES, "number": inv.number, "issued": inv.date, "recorded": operation,
            "document_type": kind, "counterparty": inv.buyer.display_name(),
            "counterparty_id": _tax_id(inv.buyer), "lines": tuple(lines),
            "chargeability": chargeability,
            "in_settlement": chargeability is not Chargeability.SPLIT_PAYMENT,
            "note": "scissione dei pagamenti" if chargeability is Chargeability.SPLIT_PAYMENT
            else None, "protocol": s.protocol}))
        for ln in lines:
            if ln.nature not in _OUTSIDE_VOLUME:
                move(operation, LedgerRow.VP2, ln.taxable, Register.SALES, inv.number, operation,
                     ln.vat_rate, ln.nature)
        if chargeability is Chargeability.IMMEDIATE:
            for ln in lines:
                move(operation, LedgerRow.VP4, ln.tax, Register.SALES, inv.number, operation,
                     ln.vat_rate, ln.nature)
        elif chargeability in (Chargeability.CASH_ACCOUNTING, Chargeability.DEFERRED):
            if _key(inv) in deferred_invoices:
                continue                      # la posizione si calcola più sotto
            parent = next((k for k, d in deferred_invoices.items() if _cites(inv, d.invoice)), None)
            if parent is not None:
                linked[parent].append(s)
            elif kind.is_credit_note:
                advisories.append(Advisory(
                    "ledger_deferred_note_unlinked",
                    f"Nota di credito {inv.number} ad esigibilità differita senza la fattura che "
                    "rettifica fra quelle passate: la sua imposta è stata stornata subito."))
                for ln in lines:
                    move(operation, LedgerRow.VP4, ln.tax, Register.SALES, inv.number,
                         operation, ln.vat_rate, ln.nature, "nota senza fattura")
            else:
                deferred_invoices[_key(inv)] = s
                linked[_key(inv)] = []

    for key, s in deferred_invoices.items():
        inv = s.invoice
        cap = None
        if cash_accounting and not s.no_time_limit:
            cap = _add_year(_operation_date(s))
        documents = []
        paid = [(c.on, c.amount) for c in s.collections]
        for part in [s, *linked[key]]:
            doc = part.invoice
            sign = Decimal("-1") if doc.document_type.is_credit_note else Decimal("1")
            buckets: dict[tuple[Decimal, VatNature | None], Decimal] = {}
            for summary in doc.vat_summary():
                k = (summary.vat_rate, summary.nature)
                buckets[k] = buckets.get(k, _ZERO) + sign * summary.tax
            documents.append((_operation_date(part), buckets, sign * amount_due(doc)))
            if part is not s:
                paid.extend((c.on, c.amount) for c in part.collections)
        if linked[key]:
            advisories.append(Advisory(
                "ledger_deferred_notes_netted",
                f"Fattura {inv.number} ad esigibilità differita con note di variazione: l'imposta "
                "delle note è stata compensata con quella non ancora esigibile della fattura, in "
                "proporzione agli incassi (scelta del pacchetto, vedi docs/LEDGER.md)."))
        for day, (rate, nature), delta, reason in _staged(on=documents, paid=paid, cap=cap):
            move(day, LedgerRow.VP4, delta, Register.SALES, inv.number, day, rate, nature,
                 reason)

    # ── fatture ricevute ──────────────────────────────────────────────
    for p in purchases:
        inv = p.invoice
        kind = inv.document_type
        if kind in _INTEGRATIONS:
            continue
        if kind in _NOT_MODELLED:
            advisories.append(Advisory(
                "ledger_type_not_modelled",
                f"Documento ricevuto {inv.number} di tipo {kind.value}: il pacchetto non sa come "
                "pesa nella liquidazione e non lo ha registrato. Annotarlo a mano."))
            continue
        recorded = p.recorded or p.received
        if recorded < p.received:
            raise ValidationError(
                f"Acquisto {inv.number}: annotato il {recorded:%d/%m/%Y}, prima di riceverlo "
                f"({p.received:%d/%m/%Y})")
        operation = _operation_date(p)
        _refuse_unlawful_deduction(p, operation, recorded)
        sign = Decimal("-1") if kind.is_credit_note else Decimal("1")
        lines = _purchase_lines(p, sign)
        exigibility = inv.resolved_exigibility()
        is_integrated = (inv.number, inv.date, _tax_id(inv.seller)) in integrated or (
            inv.number, None, _tax_id(inv.seller)) in integrated
        reverse = any(ln.nature is not None and ln.nature.value.startswith("N6") for ln in lines)
        if reverse and not is_integrated:
            advisories.append(Advisory(
                "ledger_reverse_charge_not_integrated",
                f"Fattura ricevuta {inv.number} in inversione contabile senza l'integrazione TD16 "
                "fra i documenti: l'imposta va integrata e annotata nei due registri (art. 17 "
                "c.5 DPR 633/72)."))
        chargeability = Chargeability.IMMEDIATE
        in_settlement = not is_integrated
        note = "integrata" if is_integrated else None
        if exigibility == "S":
            chargeability, in_settlement, note = Chargeability.SPLIT_PAYMENT, False, "scissione"
            lines = [RegisterLine(ln.vat_rate, ln.nature, ln.taxable, ln.tax, ln.gross, _ZERO,
                                  ln.deductible_percent, ln.exemption_reason) for ln in lines]
            advisories.append(Advisory(
                "ledger_split_payment_purchase",
                f"Fattura ricevuta {inv.number} in scissione dei pagamenti: l'IVA la versa il "
                "cessionario pubblico all'Erario, non passa da questa liquidazione e non è stata "
                "detratta."))
        elif cash_accounting and not kind.is_credit_note:
            chargeability = Chargeability.CASH_ACCOUNTING
        elif exigibility == "D":
            advisories.append(Advisory(
                "ledger_deferred_purchase",
                f"Fattura ricevuta {inv.number} ad esigibilità differita: letta come IVA per cassa "
                "del fornitore, che il cessionario detrae all'operazione (art. 32-bis c.1 DL "
                "83/2012). Se è un caso dell'art. 6 c.5 DPR 633/72, la detrazione aspetta il "
                "pagamento: indicarla con Purchase(deduct_on=…)."))
        purchase_drafts.append((recorded, len(purchase_drafts), {
            "register": Register.PURCHASES, "number": inv.number, "issued": inv.date, "recorded": recorded,
            "document_type": kind, "counterparty": inv.seller.display_name(),
            "counterparty_id": _tax_id(inv.seller), "lines": tuple(lines), "chargeability": chargeability,
            "in_settlement": in_settlement, "received": p.received, "note": note, "protocol": p.protocol}))
        if is_integrated:
            continue
        if p.deduct_on is not None:
            deduct = p.deduct_on
        elif kind.is_credit_note:
            deduct = recorded
        else:
            deduct = _default_deduction(operation, recorded)
        # Un documento la cui detrazione torna al mese dell'operazione è annotato
        # con riferimento a quel mese: lì va anche il suo imponibile (VP3). Una
        # detrazione rinviata, invece, non sposta l'annotazione, e per chi è in IVA
        # per cassa l'imponibile sta nel periodo di registrazione (istruzioni LIPE,
        # rigo VP5).
        volume_day = (recorded if chargeability is Chargeability.CASH_ACCOUNTING
                      else min(recorded, deduct))
        for ln in lines:
            if ln.nature not in _OUTSIDE_PURCHASES:
                move(volume_day, LedgerRow.VP3, ln.taxable, Register.PURCHASES, inv.number,
                     recorded, ln.vat_rate, ln.nature)
        if chargeability is Chargeability.SPLIT_PAYMENT:
            continue
        if chargeability is Chargeability.CASH_ACCOUNTING and p.deduct_on is None:
            cap = _add_year(operation)
            deductible: dict[tuple[Decimal, VatNature | None], Decimal] = {}
            for ln in lines:
                k = (ln.vat_rate, ln.nature)
                deductible[k] = deductible.get(k, _ZERO) + ln.deductible
            staged = _staged(on=[(operation, deductible, amount_due(inv))],
                             paid=[(c.on, c.amount) for c in p.payments], cap=cap)
            for day, (rate, nature), delta, reason in staged:
                move(max(day, recorded), LedgerRow.VP5, delta, Register.PURCHASES, inv.number,
                     recorded, rate, nature, reason)
            continue
        for ln in lines:
            move(deduct, LedgerRow.VP5, ln.deductible, Register.PURCHASES, inv.number, recorded,
                 ln.vat_rate, ln.nature, operation=None if kind.is_credit_note else operation)

    # ── corrispettivi ─────────────────────────────────────────────────
    takings_entries: list[RegisterEntry] = []
    takings_list = sorted(takings, key=lambda t: t.on)
    by_day: dict[date, TakingsDay] = {}
    for n, td in enumerate(takings_list, start=first[Register.TAKINGS]):
        if td.on in by_day:
            raise ValidationError(f"Corrispettivi del {td.on:%d/%m/%Y} passati due volte")
        by_day[td.on] = td
        rows: list[RegisterLine] = []
        for (rate, nature), gross in sorted(td.gross.items(), key=lambda kv: (kv[0][0], kv[0][1] or "")):
            value = q2(D(gross))
            taxable, tax = scorporo(value, rate) if not nature else (value, _ZERO)
            rows.append(RegisterLine(D(rate), nature, taxable, tax, value))
            move(td.on, LedgerRow.TAKINGS, value, Register.TAKINGS, f"{td.on:%d/%m/%Y}", td.on,
                 D(rate), nature)
        takings_entries.append(RegisterEntry(
            Register.TAKINGS, n, f"{td.on:%d/%m/%Y}", td.on, td.on, None, "", None, tuple(rows),
            Chargeability.IMMEDIATE,
            note=f"scorporate le fatture dei documenti {', '.join(td.invoiced)}"
            if td.invoiced else None))

    # Una fattura che cita uno scontrino di un giorno i cui corrispettivi sono
    # fra quelli passati, senza che lo scontrino ne sia stato tolto: lo stesso
    # incasso conterebbe due volte.
    for s in sales:
        for label, progressive, day in _cited_receipts(s.invoice):
            cited = by_day.get(day)
            if cited is not None and not any(_same_receipt(n, label, progressive)
                                             for n in cited.invoiced):
                advisories.append(Advisory(
                    "ledger_receipt_counted_twice",
                    f"La fattura {s.invoice.number} cita il documento commerciale "
                    f"{label or progressive} del {day:%d/%m/%Y}, che è ancora nei corrispettivi di "
                    "quel giorno: va scorporato (takings_days(…, invoiced=[…])), o lo stesso "
                    "incasso conta due volte."))

    return VatLedger(_numbered(sales_drafts, first[Register.SALES]), tuple(takings_entries),
                     _numbered(purchase_drafts, first[Register.PURCHASES]),
                     tuple(sorted(movements, key=lambda m: (m.on, m.register.value))),
                     cash_accounting, tuple(advisories))


#: La forma con cui :meth:`einvoice.pos.ReceiptReference.to_causale` cita uno
#: scontrino nella causale di una fattura.
_CITED_RECEIPT = re.compile(r"Documento commerciale n\. (\S+) del (\d{2}/\d{2}/\d{4})")
#: I ``TipoDato`` con cui la FAQ n. 45 dell'Agenzia vuole citato in
#: ``AltriDatiGestionali`` il documento che precede la fattura.
_RECEIPT_KINDS = frozenset({"N.DOC.COMM", "N.RICEVUTA", "N.SCONTRIN"})


def _cited_receipts(invoice: Invoice) -> list[tuple[str | None, Decimal | None, date]]:
    """Gli scontrini che una fattura dice di documentare: ``(identificativo,
    progressivo, giorno)``, dalla causale o dagli ``AltriDatiGestionali``
    («RiferimentoTesto» l'identificativo, «RiferimentoNumero» il progressivo,
    «RiferimentoData» la data: FAQ n. 45, aggiornata il 23/04/2021)."""
    out: list[tuple[str | None, Decimal | None, date]] = []
    for number, day_text in _CITED_RECEIPT.findall(invoice.causale or ""):
        d, m, y = (int(x) for x in day_text.split("/"))
        # Testo libero: una data che non esiste non indica nessuno scontrino.
        with suppress(ValueError):
            out.append((number, None, date(y, m, d)))
    for line in invoice.lines:
        for item in getattr(line, "management_data", None) or ():
            if item.kind in _RECEIPT_KINDS and item.date is not None:
                out.append((item.text, item.number, item.date))
    return out


def _same_receipt(number: str, label: str | None, progressive: Decimal | None) -> bool:
    """Lo scontrino ``number`` è quello citato? Per identificativo intero, o per
    progressivo (l'ultimo gruppo di cifre del numero, «0001-0007» → 7)."""
    if label and label == number:
        return True
    digits = re.findall(r"\d+", number)
    return progressive is not None and bool(digits) and int(digits[-1]) == progressive


def _first_numbers(given: Mapping[Register | str, int]) -> dict[Register, int]:
    """Da che numero parte ogni registro."""
    first = dict.fromkeys(Register, 1)
    for name, number in given.items():
        register = member(Register, name, "Registro IVA in first_protocol")
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise ValidationError(f"Registro {register.value}: il primo protocollo è un intero da 1 in su, "
                                  f"non {number!r}")
        first[register] = number
    return first


def _numbered(drafts: list[tuple[date, int, dict[str, object]]], first: int) -> tuple[RegisterEntry, ...]:
    """Le righe in ordine di annotazione, col progressivo che riparte ogni anno."""
    out: list[RegisterEntry] = []
    ordered = sorted(drafts, key=lambda d: (d[0], d[1]))
    counters = {ordered[0][0].year: first - 1} if ordered else {}
    for day, _, values in ordered:
        counters[day.year] = counters.get(day.year, 0) + 1
        given = values.pop("protocol", None)
        protocol = given if isinstance(given, int) else counters[day.year]
        out.append(RegisterEntry(protocol=protocol, **values))  # type: ignore[arg-type]
    return tuple(out)


# ── acconto di dicembre ───────────────────────────────────────────────────


class AdvanceMethod(str, Enum):
    """Il metodo dell'acconto, coi codici della casella «Metodo» del rigo VP13."""

    HISTORICAL = "1"   # storico: 88% del versamento di dicembre (o del 4° trimestre) dell'anno prima
    FORECAST = "2"     # previsionale: 88% di quanto si prevede di versare per dicembre
    ANALYTICAL = "3"   # analitico: 100% dell'IVA delle operazioni dall'1 al 20 dicembre
    UTILITIES = "4"    # telecomunicazioni, acqua, energia, rifiuti: 97% della media


@dataclass(frozen=True)
class VatAdvance:
    """L'acconto IVA dell'anno, da versare entro il 27 dicembre (art. 6 c.2 L. 405/1990)."""

    year: int
    method: AdvanceMethod
    base: Decimal
    percent: Decimal

    @property
    def computed(self) -> Decimal:
        return q2(max(self.base, _ZERO) * self.percent / _HUNDRED)

    @property
    def amount(self) -> Decimal:
        """L'acconto dovuto: zero se inferiore a 103,29 euro, che non si versa."""
        return self.computed if self.computed >= ADVANCE_MINIMUM else Decimal("0.00")

    @property
    def due(self) -> bool:
        return self.amount > 0

    @property
    def due_date(self) -> date:
        """Nominale: il 27 dicembre, che slitta se cade in un festivo."""
        return date(self.year, 12, 27)

    def to_dict(self) -> dict[str, object]:
        return {"year": self.year, "method": self.method.value, "base": f"{self.base:.2f}",
                "percent": f"{self.percent}", "computed": f"{self.computed:.2f}",
                "amount": f"{self.amount:.2f}", "due_date": self.due_date.isoformat()}


def december_advance(year: int, method: AdvanceMethod, base: Decimal | int | str, *,
                     percent: Decimal | int | str | None = None) -> VatAdvance:
    """L'acconto di dicembre con il metodo scelto, su una base data.

    * **storico**: ``base`` è il versamento fatto (o dovuto) per dicembre
      dell'anno prima, prima di togliere l'acconto di allora
      (:func:`historical_advance_base`), o per chi liquida a trimestre per
      opzione il versamento con la dichiarazione annuale; con il cambio di
      cadenza fra un anno e l'altro, la base dell'art. 6 c.3 L. 405/1990. 88%.
    * **previsionale**: ``base`` è ciò che si prevede di versare per dicembre
      (o col saldo annuale). 88%. Se la previsione si rivela bassa si paga la
      differenza come sanzione: la previsione è del contribuente.
    * **analitico**: ``base`` è l'IVA delle operazioni dall'1 al 20 dicembre
      (:func:`analytical_advance` la calcola dai registri). 100%.
    * **settori speciali**: ``base`` è la media dei versamenti trimestrali
      dell'anno. 97%.
    """
    method = AdvanceMethod(method)
    default = {AdvanceMethod.HISTORICAL: ADVANCE_PERCENT, AdvanceMethod.FORECAST: ADVANCE_PERCENT,
               AdvanceMethod.ANALYTICAL: _HUNDRED,
               AdvanceMethod.UTILITIES: UTILITIES_ADVANCE_PERCENT}[method]
    return VatAdvance(year, method, q2(D(base)), D(percent) if percent is not None else default)


def historical_advance_base(december: VatSettlement) -> Decimal:
    """La base del metodo storico da una liquidazione mensile di dicembre.

    È «il versamento effettuato o che avrebbero dovuto effettuare per il mese di
    dicembre dell'anno precedente» (art. 6 c.2 L. 405/1990): il risultato di
    quella liquidazione **prima** di togliere l'acconto versato allora, perché
    l'acconto è un anticipo di quel versamento, non una sua riduzione. Zero se
    dicembre era a credito.
    """
    if december.period.frequency is not Frequency.MONTHLY or december.period.index != 12:
        raise ValidationError("La base storica si prende dalla liquidazione di dicembre")
    return q2(max(december.vp14_debit - december.vp14_credit + december.vp13, _ZERO))


def analytical_advance(ledger: VatLedger, year: int,
                       frequency: Frequency = Frequency.MONTHLY) -> VatAdvance:
    """L'acconto col metodo analitico, dai registri.

    L'IVA delle operazioni annotate (o da annotare) dall'1 al 20 dicembre, o dal
    1° ottobre al 20 dicembre per chi liquida a trimestre, meno quella
    detraibile degli acquisti annotati nello stesso intervallo (art. 6 c.3-bis
    L. 405/1990; dal 2027 art. 111 c.3 D.Lgs. 10/2026). Il registro sa solo ciò
    che gli è stato passato: le operazioni effettuate dal 1° novembre al 20
    dicembre ma non ancora fatturate vanno aggiunte dal chiamante fra i
    documenti emessi.
    """
    start = date(year, 12, 1) if Frequency(frequency) is Frequency.MONTHLY else date(year, 10, 1)
    end = date(year, 12, 20)
    output = sum((m.amount for m in ledger.movements
                  if m.row is LedgerRow.VP4 and start <= m.on <= end), _ZERO)
    output += sum((tax for _, tax in _takings_totals(
        [m for m in ledger.movements if m.row is LedgerRow.TAKINGS and start <= m.on <= end]
    ).values()), _ZERO)
    deductible = sum((m.amount for m in ledger.movements
                      if m.row is LedgerRow.VP5 and start <= m.recorded <= end), _ZERO)
    return december_advance(year, AdvanceMethod.ANALYTICAL, q2(max(output - deductible, _ZERO)))


# ── liquidazione ──────────────────────────────────────────────────────────


def _takings_totals(moves: Iterable[VatMovement]
                    ) -> dict[tuple[Decimal, VatNature | None], tuple[Decimal, Decimal]]:
    """Imponibile e imposta dei corrispettivi del periodo, scorporati sul totale."""
    gross: dict[tuple[Decimal, VatNature | None], Decimal] = {}
    for m in moves:
        assert m.vat_rate is not None
        key = (m.vat_rate, m.nature)
        gross[key] = gross.get(key, _ZERO) + m.amount
    out: dict[tuple[Decimal, VatNature | None], tuple[Decimal, Decimal]] = {}
    for (rate, nature), value in gross.items():
        out[(rate, nature)] = scorporo(value, rate) if not nature else (q2(value), _ZERO)
    return out


@dataclass(frozen=True)
class VatSettlement:
    """Una liquidazione periodica, nei righi della comunicazione LIPE.

    Gli importi sono **in centesimi di euro**, arrotondati al secondo decimale
    per eccesso dal 5 (istruzioni LIPE, «Liquidazione dell'imposta»).
    """

    period: VatPeriod
    vp2: Decimal
    vp3: Decimal
    vp4: Decimal
    vp5: Decimal
    vp7: Decimal
    vp8: Decimal
    vp9: Decimal
    vp10: Decimal
    vp11: Decimal
    vp12: Decimal
    vp13: Decimal
    advance_method: AdvanceMethod | None
    #: Ciò che si versa entro la scadenza: zero se il debito non supera 100
    #: euro e si può sommare al periodo dopo.
    payable: Decimal
    #: Il debito non versato che diventa il VP7 del periodo dopo.
    carried_debit: Decimal
    #: Il credito che diventa il VP8 del periodo dopo (nello stesso anno).
    carried_credit: Decimal
    #: Il credito dell'ultimo periodo: va alla dichiarazione annuale.
    annual_credit: Decimal
    #: Quarto trimestre di chi liquida a trimestre per opzione: si versa col
    #: saldo annuale e la LIPE non porta VP11, VP12, VP14.
    with_annual_return: bool
    payment_due: date
    movements: tuple[VatMovement, ...] = ()
    advisories: tuple[Advisory, ...] = ()

    @property
    def vp6_debit(self) -> Decimal:
        return max(self.vp4 - self.vp5, _ZERO)

    @property
    def vp6_credit(self) -> Decimal:
        return max(self.vp5 - self.vp4, _ZERO)

    @property
    def _vp14(self) -> Decimal:
        return (self.vp6_debit + self.vp7 + self.vp12) - (
            self.vp6_credit + self.vp8 + self.vp9 + self.vp10 + self.vp11 + self.vp13)

    @property
    def vp14_debit(self) -> Decimal:
        """IVA da versare (anche se non versata perché non supera 100 euro)."""
        return max(self._vp14, _ZERO)

    @property
    def vp14_credit(self) -> Decimal:
        return max(-self._vp14, _ZERO)

    def lipe(self) -> dict[str, object]:
        """I righi del quadro VP, con importi come stringhe a due decimali.

        VP1 porta il mese o il trimestre (il quarto trimestre di chi liquida per
        opzione è «5»). I righi che le istruzioni dicono di non compilare non
        ci sono.
        """
        def money(value: Decimal) -> str:
            return f"{q2(value):.2f}"

        quarter = self.period.index if self.period.frequency is Frequency.QUARTERLY else None
        if quarter == 4 and self.with_annual_return:
            quarter = 5
        rows: dict[str, object] = {
            "VP1": {"month": self.period.index if quarter is None else None, "quarter": quarter},
            "VP2": money(self.vp2), "VP3": money(self.vp3), "VP4": money(self.vp4),
            "VP5": money(self.vp5),
            "VP6": {"debit": money(self.vp6_debit), "credit": money(self.vp6_credit)},
            "VP7": money(self.vp7), "VP8": money(self.vp8), "VP9": money(self.vp9),
            "VP10": money(self.vp10), "VP11": money(self.vp11), "VP12": money(self.vp12),
            "VP13": {"method": self.advance_method.value if self.advance_method else None,
                     "amount": money(self.vp13)},
            "VP14": {"debit": money(self.vp14_debit), "credit": money(self.vp14_credit)},
        }
        if self.with_annual_return:
            for row in ("VP11", "VP12", "VP14"):
                rows.pop(row)
        return rows

    def to_dict(self) -> dict[str, object]:
        return {"period": self.period.label, "lipe": self.lipe(),
                "payable": f"{self.payable:.2f}", "carried_debit": f"{self.carried_debit:.2f}",
                "carried_credit": f"{self.carried_credit:.2f}",
                "annual_credit": f"{self.annual_credit:.2f}",
                "payment_due": self.payment_due.isoformat(),
                "advisories": [{"code": a.code, "message": a.message} for a in self.advisories]}


def lipe_label(row: str, locale: str = "it") -> str:
    """Il titolo di un rigo del quadro VP (``"VP4"`` → «IVA esigibile»)."""
    if row not in LIPE_ROWS:
        raise ValidationError(f"Rigo LIPE sconosciuto: {row}")
    return translate(f"lipe.{row.lower()}", locale)


def settle(ledger: VatLedger, period: VatPeriod, *, previous: VatSettlement | None = None,
           prior_year_credit: Decimal | int | str = 0,
           car_payments: Decimal | int | str = 0,
           tax_credits: Decimal | int | str = 0,
           advance: VatAdvance | None = None,
           quarterly_interest: Decimal | int | str | None = None,
           q4_with_annual_return: bool = True) -> VatSettlement:
    """La liquidazione IVA di un periodo.

    * VP2/VP4: operazioni attive e IVA esigibile: i movimenti delle vendite
      del periodo, più i corrispettivi del periodo **scorporati sul totale per
      aliquota** (art. 27 DPR 633/72, :func:`scorporo`).
    * VP3/VP5: acquisti annotati e IVA detratta nel periodo.
    * VP7/VP8: debito non versato (fino a 100 euro) e credito del periodo
      precedente, da ``previous``. Il credito non passa da un anno all'altro:
      quello di dicembre va alla dichiarazione annuale, e ciò che se ne usa
      l'anno dopo è ``prior_year_credit`` (VP9), una scelta del contribuente.
    * VP10/VP11: versamenti per auto UE e crediti d'imposta usati, dal chiamante.
    * VP12: per i trimestrali, ``quarterly_interest`` (1% di default) sul saldo
      del trimestre al netto dei crediti (istruzioni LIPE: «calcolati sugli
      importi da versare ... relativamente alla liquidazione del trimestre»).
      Il debito riportato da un trimestre prima (VP7) ha già i suoi interessi e
      non li paga due volte. ``0`` per chi liquida a trimestre senza
      maggiorazione (art. 74 c.4 DPR 633/72; associazioni della L. 398/1991).
    * VP13: l'acconto, solo nell'ultimo periodo dell'anno.
    * VP14: ``(VP6c1 + VP7 + VP12) − (VP6c2 + VP8 + VP9 + VP10 + VP11 + VP13)``.

    Fino a 100 euro il debito non si versa e passa al periodo dopo, **ma non
    oltre** novembre per i mensili (scadenza 16 dicembre) e il terzo trimestre
    per i trimestrali (16 novembre); dicembre e il quarto trimestre si versano
    sempre (art. 1 c.4 DPR 100/1998; art. 7 c.1 lett. a DPR 542/1999).

    :raises ValidationError: ``previous`` che non è il periodo precedente, o
        un acconto fuori dall'ultimo periodo dell'anno.
    """
    advisories: list[Advisory] = []
    vp7 = vp8 = _ZERO
    if previous is not None:
        if previous.period != period.previous():
            raise ValidationError(
                f"La liquidazione precedente è {previous.period.label}, non "
                f"{period.previous().label}")
        if previous.period.year == period.year:
            vp7, vp8 = previous.carried_debit, previous.carried_credit
    if advance is not None and not period.is_last_of_year:
        raise ValidationError("L'acconto si scomputa nella liquidazione di dicembre o del quarto "
                              "trimestre")
    moves = ledger.movements_in(period.start, period.end)
    total = dict.fromkeys(LedgerRow, _ZERO)
    for m in moves:
        total[m.row] += m.amount
    for (_, nature), (taxable, tax) in _takings_totals(
            m for m in moves if m.row is LedgerRow.TAKINGS).items():
        if nature not in _OUTSIDE_VOLUME:
            total[LedgerRow.VP2] += taxable
        total[LedgerRow.VP4] += tax
    vp2, vp3 = q2(total[LedgerRow.VP2]), q2(total[LedgerRow.VP3])
    vp4, vp5 = q2(total[LedgerRow.VP4]), q2(total[LedgerRow.VP5])
    vp9, vp10, vp11 = q2(D(prior_year_credit)), q2(D(car_payments)), q2(D(tax_credits))
    vp13 = advance.amount if advance is not None else _ZERO
    quarterly = period.frequency is Frequency.QUARTERLY
    annual = quarterly and period.index == 4 and q4_with_annual_return
    vp12 = _ZERO
    if quarterly:
        rate = D(quarterly_interest) if quarterly_interest is not None else QUARTERLY_INTEREST
        base = (max(vp4 - vp5, _ZERO) - max(vp5 - vp4, _ZERO) - vp8 - vp9 - vp10 - vp11
                - (vp13 if annual else _ZERO))
        vp12 = q2(base * rate / _HUNDRED) if base > 0 else _ZERO
    elif quarterly_interest:
        raise ValidationError("Gli interessi trimestrali valgono solo per le liquidazioni trimestrali")
    draft = VatSettlement(period, vp2, vp3, vp4, vp5, vp7, vp8, vp9, vp10, vp11, vp12, vp13,
                          advance.method if advance is not None and advance.due else None,
                          _ZERO, _ZERO, _ZERO, _ZERO, annual,
                          period.payment_due(q4_with_annual_return=q4_with_annual_return),
                          moves, ())
    debit, credit = draft.vp14_debit, draft.vp14_credit
    carryable = (period.index <= 10) if not quarterly else (period.index <= 2)
    payable = carried_debit = carried_credit = annual_credit = _ZERO
    if debit > 0:
        if debit <= MINIMUM_PAYMENT and carryable:
            carried_debit = debit
        else:
            payable = debit
    if credit > 0:
        if period.is_last_of_year:
            annual_credit = credit
        else:
            carried_credit = credit
    advisories.extend(_early_deductions(moves, period))
    if previous is None and period.index > 1:
        advisories.append(Advisory(
            "settlement_without_previous",
            f"Liquidazione {period.label} senza quella del periodo precedente: debito non versato "
            "(VP7) e credito (VP8) da riportare sono stati presi a zero."))
    return VatSettlement(period, vp2, vp3, vp4, vp5, vp7, vp8, vp9, vp10, vp11, vp12, vp13,
                         draft.advance_method, q2(payable), q2(carried_debit), q2(carried_credit),
                         q2(annual_credit), annual, draft.payment_due, moves, tuple(advisories))


def _early_deductions(moves: Iterable[VatMovement], period: VatPeriod) -> list[Advisory]:
    """Le fatture detratte nel periodo ma annotate dopo, senza le condizioni di legge."""
    early = dict.fromkeys(
        (m.document, m.recorded) for m in moves
        if m.operation is not None and m.recorded > period.end
        and not (period.contains(m.operation) and _in_time(m.operation, m.recorded)))
    return [Advisory(
        "settlement_early_deduction",
        f"Acquisto {number}: detratto in {period.label} ma annotato il {recorded:%d/%m/%Y}. Si torna al "
        "mese dell'operazione solo con un documento ricevuto e annotato entro il 15 del mese dopo, nello "
        "stesso anno (art. 1 c.1 DPR 100/1998). Fra un anno e l'altro la detrazione passa dalla "
        "dichiarazione annuale.") for number, recorded in early]


def settle_year(ledger: VatLedger, year: int, frequency: Frequency = Frequency.MONTHLY, *,
                prior_year_credit: Mapping[int, Decimal | int | str] | None = None,
                car_payments: Mapping[int, Decimal | int | str] | None = None,
                tax_credits: Mapping[int, Decimal | int | str] | None = None,
                advance: VatAdvance | None = None,
                quarterly_interest: Decimal | int | str | None = None,
                q4_with_annual_return: bool = True) -> list[VatSettlement]:
    """Le liquidazioni di un anno, in catena: ogni debito non versato e ogni credito
    passano al periodo dopo come la legge li fa passare.

    Le mappe sono per indice di periodo (mese o trimestre): per esempio
    ``prior_year_credit={1: 500}`` usa 500 euro di credito dell'anno prima a
    gennaio.
    """
    frequency = Frequency(frequency)
    count = 12 if frequency is Frequency.MONTHLY else 4
    out: list[VatSettlement] = []
    previous: VatSettlement | None = None
    for index in range(1, count + 1):
        period = VatPeriod(year, index, frequency)
        previous = settle(
            ledger, period, previous=previous,
            prior_year_credit=(prior_year_credit or {}).get(index, 0),
            car_payments=(car_payments or {}).get(index, 0),
            tax_credits=(tax_credits or {}).get(index, 0),
            advance=advance if period.is_last_of_year else None,
            quarterly_interest=quarterly_interest, q4_with_annual_return=q4_with_annual_return)
        out.append(previous)
    return out
