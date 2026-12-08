"""Scadenzario, incassi e interessi di mora.

Il pacchetto sapeva scrivere che una fattura si paga in tre rate, ma non sapeva
dire se è stata pagata. Questo modulo risponde alle domande che vengono dopo
l'emissione::

    rate ────────► installment_plan(fattura, [date])      TP01, al centesimo
    quanto manca ► invoice_balance(fattura, incassi, …)   pagata / parziale / scaduta
    a chi va ────► reconcile(partite aperte, incassi)      art. 1193-1194 c.c.
    ritardo ─────► late_interest(…) / balance.late_interest()
    addebito ────► late_interest_note(fattura, interessi)  TD05 fuori campo IVA

Tre regole attraversano tutto il modulo.

* **Ciò che il cliente deve non è il totale del documento.** Con la ritenuta
  d'acconto il cliente versa all'Erario una parte del prezzo; con la scissione
  dei pagamenti (art. 17-ter DPR 633/72, dal 2027 art. 65 del testo unico IVA)
  l'IVA la versa lui e al fornitore paga solo il resto. :func:`amount_due` è
  l'unico punto in cui questa sottrazione si fa.
* **Le note di credito e di debito appartengono alla fattura che rettificano.**
  Una fattura da 1.220 euro con una nota di credito da 220 è saldata da un
  bonifico di 1.000: guardarle separate la farebbe sembrare scaduta.
* **I tassi si leggono da una tabella datata, mai da un'ipotesi.** Il tasso
  di mora cambia ogni semestre, quello legale ogni anno: un semestre che la
  tabella non contiene è un errore che chiede il tasso al chiamante, non un
  valore preso dal semestre accanto. Ogni valore porta il comunicato o il
  decreto in Gazzetta Ufficiale da cui viene (:data:`RATE_SOURCES`).

Fonti verificate l'8 dicembre 2026 (:data:`PAYMENTS_VERIFIED_AS_OF`); l'elenco
completo con gli indirizzi è in ``docs/PAYMENTS.md``.
"""
from __future__ import annotations

import calendar
import copy
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_FLOOR, Decimal
from enum import Enum
from itertools import pairwise

from .commerce import debit_note_for
from .enums import PaymentMeans, VatNature
from .errors import ValidationError
from .i18n import locale_for_country, translate
from .models import Advisory, BankAccount, Invoice, LineItem, Payment
from .money import CENTS, D, q2

__all__ = [
    "PAYMENTS_VERIFIED_AS_OF",
    "ECB_REFERENCE_RATES",
    "LATE_PAYMENT_SPREAD",
    "LEGAL_INTEREST_RATES",
    "RATE_SOURCES",
    "RECOVERY_COSTS_FLAT",
    "InterestBasis",
    "late_payment_rate",
    "InterestPeriod",
    "LateInterest",
    "late_interest",
    "amount_due",
    "due_dates",
    "installment_plan",
    "Collection",
    "PaymentStatus",
    "InstallmentStatus",
    "InvoiceBalance",
    "invoice_balance",
    "OpenItem",
    "Allocation",
    "Reconciliation",
    "open_items",
    "declared_documents",
    "reconcile",
    "late_interest_note",
    "interest_rates_reference",
]

#: Quando tassi e regole di questo modulo sono stati riletti sulle fonti.
PAYMENTS_VERIFIED_AS_OF = date(2026, 12, 8)

#: Tasso di riferimento della BCE per semestre, ``(anno, semestre)`` → percento.
#:
#: È il tasso «applicato dalla Banca centrale europea alle sue più recenti
#: operazioni di rifinanziamento principali» (art. 2 c.1 lett. f D.Lgs. 231/2002)
#: in vigore il 1° gennaio per il primo semestre e il 1° luglio per il secondo
#: (art. 5 c.2), come lo pubblica il Ministero dell'economia in Gazzetta
#: Ufficiale (art. 5 c.3). Un semestre che manca qui non si indovina.
ECB_REFERENCE_RATES: dict[tuple[int, int], Decimal] = {
    (2024, 1): Decimal("4.50"),
    (2024, 2): Decimal("4.25"),
    (2025, 1): Decimal("3.15"),
    (2025, 2): Decimal("2.15"),
    (2026, 1): Decimal("2.15"),
    (2026, 2): Decimal("2.40"),
}

#: I punti che il D.Lgs. 231/2002 aggiunge al tasso di riferimento (art. 2 c.1
#: lett. e: «tasso di riferimento maggiorato di otto punti percentuali»), per le
#: transazioni concluse dal 1° gennaio 2013 (art. 3 c.1 D.Lgs. 192/2012).
LATE_PAYMENT_SPREAD = Decimal("8")

#: Saggio degli interessi legali (art. 1284 c.c.) per anno solare, percento.
#: Lo fissa ogni anno un decreto del Ministro; se entro il 15 dicembre non ne
#: esce uno nuovo, quello in vigore resta (art. 1284 c.1): finché quella data non
#: è passata l'anno successivo non è in tabella.
LEGAL_INTEREST_RATES: dict[int, Decimal] = {
    2024: Decimal("2.50"),
    2025: Decimal("2.00"),
    2026: Decimal("1.60"),
}

#: Da dove viene ogni valore delle due tabelle, così che un controllo possa
#: rileggerlo senza cercarlo.
RATE_SOURCES: dict[str, str] = {
    "ecb:2024-1": "Comunicato MEF, GU Serie generale n. 12 del 16/01/2024 (24A00193)",
    "ecb:2024-2": "Comunicato MEF, GU Serie generale n. 176 del 29/07/2024 (24A03951)",
    "ecb:2025-1": "Comunicato MEF, GU Serie generale n. 63 del 17/03/2025 (25A01696)",
    "ecb:2025-2": "Comunicato MEF, GU Serie generale n. 161 del 14/07/2025 (25A03971)",
    "ecb:2026-1": "Comunicato MEF, GU Serie generale n. 15 del 20/01/2026 (26A00172)",
    "ecb:2026-2": "Comunicato MEF, GU Serie generale n. 163 del 16/07/2026 (26A03514)",
    "legal:2024": "DM 29/11/2023, GU n. 288 dell'11/12/2023 (richiamato nel DM 10/12/2024)",
    "legal:2025": "DM 10/12/2024, GU Serie generale n. 294 del 16/12/2024 (24A06721)",
    "legal:2026": "DM 10/12/2025, GU Serie generale n. 289 del 13/12/2025 (25A06705)",
}

#: Il risarcimento forfettario delle spese di recupero (art. 6 c.2 D.Lgs.
#: 231/2002): spetta «senza che sia necessaria la costituzione in mora». Il
#: pacchetto non lo aggiunge da sé alla nota degli interessi: il trattamento IVA
#: di un risarcimento lo decide chi addebita (vedi :func:`late_interest_note`).
RECOVERY_COSTS_FLAT = Decimal("40.00")

_HUNDRED = Decimal("100")


# ── tassi ─────────────────────────────────────────────────────────────────


class InterestBasis(str, Enum):
    """Quale legge dà il tasso di mora.

    * ``COMMERCIAL``: transazioni commerciali fra imprese, o fra imprese e
      pubblica amministrazione (art. 2 c.1 lett. a D.Lgs. 231/2002): tasso BCE
      del semestre più otto punti.
    * ``LEGAL``: tutto il resto, per esempio un consumatore: il saggio legale
      dell'anno (art. 1284 c.c.).

    Un tasso concordato fra imprese (art. 5 c.1, nei limiti dell'art. 7) non è
    una base: si passa come ``rate=`` a :func:`late_interest`.
    """

    COMMERCIAL = "commercial"
    LEGAL = "legal"


def _semester(day: date) -> tuple[int, int]:
    return day.year, 1 if day.month <= 6 else 2


def late_payment_rate(day: date, basis: InterestBasis = InterestBasis.COMMERCIAL) -> Decimal:
    """Il tasso annuo di mora, in percento, che vale il giorno ``day``.

    :raises ValidationError: il semestre o l'anno non sono in tabella. Il tasso
        si chiede al chiamante (``rate=``), non si prende dal periodo vicino.
    """
    basis = InterestBasis(basis)
    if basis is InterestBasis.COMMERCIAL:
        key = _semester(day)
        if key not in ECB_REFERENCE_RATES:
            raise ValidationError(
                f"Tasso di riferimento BCE del {key[1]}° semestre {key[0]} non in tabella "
                f"(verificata il {PAYMENTS_VERIFIED_AS_OF:%d/%m/%Y}): passare il tasso con rate=")
        return ECB_REFERENCE_RATES[key] + LATE_PAYMENT_SPREAD
    if day.year not in LEGAL_INTEREST_RATES:
        raise ValidationError(
            f"Saggio degli interessi legali del {day.year} non in tabella (verificata il "
            f"{PAYMENTS_VERIFIED_AS_OF:%d/%m/%Y}): passare il tasso con rate=")
    return LEGAL_INTEREST_RATES[day.year]


def _rate_boundaries(start: date, end: date, basis: InterestBasis | None) -> list[date]:
    """I giorni, dentro ``(start, end]``, da cui il tasso può cambiare: il 1° gennaio
    per entrambe le basi, anche il 1° luglio per la mora commerciale, nessuno
    per un tasso concordato (``basis=None``)."""
    if basis is None:
        return []
    out: list[date] = []
    for year in range(start.year, end.year + 1):
        starts = [date(year, 1, 1)]
        if basis is InterestBasis.COMMERCIAL:
            starts.append(date(year, 7, 1))
        out.extend(d for d in starts if start < d <= end)
    return out


# ── interessi di mora ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class InterestPeriod:
    """Un tratto di mora a capitale e tasso costanti, estremi inclusi."""

    start: date
    end: date
    principal: Decimal
    #: Tasso annuo in percento.
    rate: Decimal
    days: int
    #: Interessi del tratto, al centesimo.
    amount: Decimal


@dataclass(frozen=True)
class LateInterest:
    """Gli interessi di mora maturati, tratto per tratto.

    Il totale è la **somma dei tratti già arrotondati**: è ciò che si scrive in
    una nota di debito che li elenca, e un totale che non è la somma delle righe
    sopra viene contestato. La differenza con l'arrotondamento del solo totale
    è al più mezzo centesimo per tratto.
    """

    periods: tuple[InterestPeriod, ...]
    #: ``None`` quando il tasso è stato concordato e passato dal chiamante.
    basis: InterestBasis | None
    #: Il divisore dei giorni: 365, oppure ``None`` per i giorni effettivi
    #: dell'anno (366 negli anni bisestili).
    days_in_year: int | None = 365

    @property
    def total(self) -> Decimal:
        return q2(sum((p.amount for p in self.periods), Decimal("0")))

    @property
    def start(self) -> date | None:
        return min((p.start for p in self.periods), default=None)

    @property
    def end(self) -> date | None:
        return max((p.end for p in self.periods), default=None)

    def __add__(self, other: LateInterest) -> LateInterest:
        return LateInterest(tuple(sorted(self.periods + other.periods,
                                         key=lambda p: (p.start, p.end))),
                            self.basis if self.basis == other.basis else None,
                            self.days_in_year)

    def to_dict(self) -> dict[str, object]:
        return {
            "basis": self.basis.value if self.basis else None,
            "days_in_year": self.days_in_year,
            "total": f"{self.total:.2f}",
            "periods": [{"start": p.start.isoformat(), "end": p.end.isoformat(),
                         "principal": f"{p.principal:.2f}", "rate": f"{p.rate}",
                         "days": p.days, "amount": f"{p.amount:.2f}"} for p in self.periods],
        }


def _year_length(year: int, days_in_year: int | None) -> int:
    if days_in_year is not None:
        return days_in_year
    return 366 if calendar.isleap(year) else 365


def late_interest(principal: Decimal | int | str, due: date, until: date, *,
                  basis: InterestBasis = InterestBasis.COMMERCIAL,
                  rate: Decimal | int | str | None = None,
                  payments: Iterable[tuple[date, Decimal | int | str]] = (),
                  days_in_year: int | None = 365) -> LateInterest:
    """Gli interessi di mora su ``principal`` scaduto il ``due``, fino a ``until`` incluso.

    La mora decorre **dal giorno successivo alla scadenza**, senza bisogno di
    mettere in mora il debitore (art. 4 c.1 D.Lgs. 231/2002): una fattura
    scaduta il 31 gennaio e pagata il 10 febbraio ha dieci giorni di ritardo.
    Gli interessi sono **semplici, su base giornaliera** (art. 2 c.1 lett. e):
    ``capitale × tasso × giorni / 365``.

    * ``basis`` sceglie la legge del tasso (:class:`InterestBasis`); il tasso
      cambia il 1° gennaio e, per la mora commerciale, il 1° luglio, e ogni
      tratto usa il suo.
    * ``rate`` è un tasso annuo concordato fra le parti: vale per tutto il
      periodo e sostituisce la tabella.
    * ``payments`` sono gli incassi ``(giorno, importo)``: dal giorno dopo
      ciascuno il capitale scende. Il giorno del pagamento conta ancora col
      capitale di prima.
    * ``days_in_year`` è il divisore: 365 per convenzione (la norma dice «su
      base giornaliera» senza fissarlo), ``None`` per i giorni effettivi
      dell'anno.

    :raises ValidationError: capitale non positivo, o un tasso che la tabella
        non contiene e che non è stato passato.
    """
    capital = q2(D(principal))
    if capital <= 0:
        raise ValidationError("Interessi di mora: il capitale scaduto deve essere positivo")
    if days_in_year is not None and days_in_year not in (360, 365, 366):
        raise ValidationError(f"Divisore dei giorni non valido: {days_in_year}")
    fixed = D(rate) if rate is not None else None
    if fixed is not None and fixed < 0:
        raise ValidationError("Il tasso di mora non può essere negativo")
    events: dict[date, Decimal] = {}
    for day, amount in payments:
        value = q2(D(amount))
        if value <= 0:
            raise ValidationError("Un pagamento deve avere un importo positivo")
        events[day] = events.get(day, Decimal("0")) + value
    # Ciò che è stato pagato entro la scadenza non è mai stato in ritardo.
    for day in [d for d in events if d <= due]:
        capital -= events.pop(day)
    periods: list[InterestPeriod] = []
    if capital <= 0 or until <= due:
        return LateInterest((), None if fixed is not None else InterestBasis(basis), days_in_year)

    resolved_basis = None if fixed is not None else InterestBasis(basis)
    cuts = set(_rate_boundaries(due, until, resolved_basis))
    if days_in_year is None:
        cuts |= {date(y, 1, 1) for y in range(due.year + 1, until.year + 1)}
    # Il capitale cambia il giorno DOPO ogni pagamento.
    cuts |= {d + timedelta(days=1) for d in events if due < d < until}
    start = due + timedelta(days=1)
    for cut in [*sorted(c for c in cuts if c > start), until + timedelta(days=1)]:
        end = cut - timedelta(days=1)
        if capital > 0 and end >= start:
            pct = fixed if fixed is not None else late_payment_rate(start, InterestBasis(basis))
            days = (end - start).days + 1
            amount = q2(capital * pct / _HUNDRED * days / _year_length(start.year, days_in_year))
            periods.append(InterestPeriod(start, end, capital, pct, days, amount))
        paid = events.get(end, Decimal("0"))
        capital -= paid
        start = cut
    return LateInterest(tuple(periods), resolved_basis, days_in_year)


# ── ciò che il cliente deve ───────────────────────────────────────────────


def amount_due(invoice: Invoice) -> Decimal:
    """Ciò che il cliente versa **al fornitore** per questo documento.

    Il totale del documento, meno le ritenute (che il cliente trattiene e versa
    all'Erario), meno l'IVA quando il documento è in scissione dei pagamenti:
    in quel caso l'imposta la versa il cliente pubblico (art. 17-ter DPR 633/72,
    dal 2027 art. 65 D.Lgs. 10/2026) e al fornitore arriva solo il resto.

    Sempre positivo per una nota di credito: il verso lo dà il tipo documento.
    """
    due = invoice.total_document() - invoice.withholding_total()
    if invoice.resolved_exigibility() == "S":
        due -= invoice.tax_total()
    return q2(due)


def _add_months(day: date, months: int) -> date:
    month_index = day.month - 1 + months
    year, month = day.year + month_index // 12, month_index % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def due_dates(start: date, *, days: Sequence[int] = (), months: Sequence[int] = (),
              end_of_month: bool = False) -> list[date]:
    """Le scadenze di un piano a rate a partire da ``start`` (di solito la data
    della fattura): ``days=(30, 60, 90)`` oppure ``months=(1, 2, 3)``.

    ``end_of_month=True`` porta ogni scadenza all'**ultimo giorno del mese** in
    cui cade, che è il modo in cui si legge di solito «30/60/90 giorni fine
    mese». È una convenzione commerciale, non una regola di legge: un contratto
    che dice altro va seguito, passando le date a :func:`installment_plan`.
    """
    if bool(days) == bool(months):
        raise ValidationError("Scadenze: indicare i giorni OPPURE i mesi")
    steps = list(days) or list(months)
    if any(s < 0 for s in steps) or steps != sorted(steps) or len(set(steps)) != len(steps):
        raise ValidationError("Scadenze: intervalli non negativi e crescenti")
    out = [start + timedelta(days=s) for s in days] or [_add_months(start, m) for m in months]
    if end_of_month:
        out = [date(d.year, d.month, calendar.monthrange(d.year, d.month)[1]) for d in out]
        if len(set(out)) != len(out):
            raise ValidationError("Scadenze: due rate finiscono nello stesso fine mese")
    return out


def _split_cents(amount: Decimal, weights: Sequence[Decimal]) -> list[Decimal]:
    """``amount`` diviso in proporzione a ``weights``, al centesimo, esatto.

    Resto maggiore; a parità di resto il centesimo va alla quota che viene
    prima. Le quote risommano sempre ad ``amount``.
    """
    total = sum(weights, Decimal("0"))
    if total <= 0:
        raise ValidationError("Ripartizione: pesi non positivi")
    sign = Decimal("-1") if amount < 0 else Decimal("1")
    absolute = abs(amount)
    raw = [absolute * w / total for w in weights]
    floors = [r.quantize(CENTS, rounding=ROUND_FLOOR) for r in raw]
    leftover = int(((absolute - sum(floors, Decimal("0"))) / CENTS).to_integral_value())
    order = sorted(range(len(raw)), key=lambda i: (-(raw[i] - floors[i]), i))
    for i in order[:leftover]:
        floors[i] += CENTS
    return [sign * f for f in floors]


def installment_plan(amount: Invoice | Decimal | int | str, dates: Sequence[date], *,
                     weights: Sequence[Decimal | int | str] | None = None,
                     means: PaymentMeans = PaymentMeans.BANK_TRANSFER,
                     account: BankAccount | None = None) -> list[Payment]:
    """Il piano di pagamento a rate, pronto per ``Invoice.payments``.

    ``amount`` è l'importo da dividere, oppure una fattura: allora si divide
    :func:`amount_due` (con la ritenuta o la scissione, il cliente non paga il
    totale del documento). Le rate **risommano all'importo al centesimo**:
    pesi uguali di default, oppure ``weights`` (per esempio ``(30, 70)``), col
    centesimo che avanza alla rata che viene prima.

    Più di una rata porta ``CondizioniPagamento`` TP01 («pagamento a rate»),
    una sola TP02 («pagamento completo»): sono i codici dello schema FatturaPA
    1.2.3 (``CondizioniPagamentoType``).

    :raises ValidationError: nessuna data, date non crescenti, importo non
        positivo o pesi di lunghezza diversa.
    """
    total = amount_due(amount) if isinstance(amount, Invoice) else q2(D(amount))
    if total <= 0:
        raise ValidationError("Piano di pagamento: l'importo deve essere positivo")
    if not dates:
        raise ValidationError("Piano di pagamento: almeno una scadenza")
    if any(b <= a for a, b in pairwise(dates)):
        raise ValidationError("Piano di pagamento: le scadenze devono essere crescenti")
    if weights is not None and len(weights) != len(dates):
        raise ValidationError("Piano di pagamento: un peso per ogni scadenza")
    shares = _split_cents(total, [D(w) for w in weights] if weights is not None
                          else [Decimal("1")] * len(dates))
    if any(s <= 0 for s in shares):
        raise ValidationError("Piano di pagamento: una rata risulterebbe di zero centesimi")
    condition = "TP01" if len(dates) > 1 else "TP02"
    return [Payment(means=means, amount=share, due_date=day,
                    account=copy.deepcopy(account), condition=condition)
            for share, day in zip(shares, dates, strict=True)]


# ── incassi e stato della fattura ─────────────────────────────────────────


@dataclass(frozen=True)
class Collection:
    """Un incasso (o un pagamento fatto, dal lato acquisti).

    ``declared`` sono i documenti che chi paga ha indicato: il numero nella
    causale del bonifico. Per l'art. 1193 c.c. quella dichiarazione decide
    l'imputazione prima di ogni altro criterio (vedi :func:`reconcile` e
    :func:`declared_documents` per ricavarla dalla causale).
    """

    on: date
    amount: Decimal
    means: PaymentMeans | None = None
    reference: str | None = None
    declared: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        value = q2(D(self.amount))
        if value <= 0:
            raise ValidationError("Un incasso deve avere un importo positivo")
        object.__setattr__(self, "amount", value)
        object.__setattr__(self, "declared", tuple(self.declared))


class PaymentStatus(str, Enum):
    """Dove sta una fattura rispetto ai soldi."""

    OPEN = "open"            # niente incassato, niente scaduto
    PARTIAL = "partial"      # incassata in parte, nessuna rata scaduta
    OVERDUE = "overdue"      # una rata scaduta non è stata pagata (anche in parte)
    PAID = "paid"
    OVERPAID = "overpaid"    # incassato più del dovuto: è un credito del cliente
    CANCELLED = "cancelled"  # stornata per intero da note di credito, niente incassato

    def label(self, locale: str = "it") -> str:
        return translate(f"payments.status.{self.value}", locale)


@dataclass(frozen=True)
class InstallmentStatus:
    """Una rata: quanto valeva, quanto ne è stato incassato, entro quando."""

    due: date | None
    amount: Decimal
    paid: Decimal
    #: Quali incassi l'hanno pagata: ``(giorno, importo)``.
    payments: tuple[tuple[date, Decimal], ...] = ()

    @property
    def outstanding(self) -> Decimal:
        return q2(self.amount - self.paid)

    def is_overdue(self, as_of: date) -> bool:
        """Scaduta: il termine è passato (la mora parte dal giorno dopo) e manca qualcosa."""
        return self.due is not None and as_of > self.due and self.outstanding > 0


@dataclass(frozen=True)
class InvoiceBalance:
    """La posizione di una fattura, con le sue note, a una data.

    Tutti gli importi sono ciò che il **cliente versa al fornitore**
    (:func:`amount_due`): con ritenuta e scissione dei pagamenti non coincidono
    col totale del documento, ed è voluto.
    """

    number: str
    issued: date
    as_of: date
    #: Ciò che la fattura chiedeva.
    invoiced: Decimal
    #: Ciò che le note di credito tolgono e le note di debito aggiungono.
    credited: Decimal
    debited: Decimal
    collected: Decimal
    installments: tuple[InstallmentStatus, ...]
    collections: tuple[Collection, ...]
    status: PaymentStatus
    advisories: tuple[Advisory, ...] = ()

    @property
    def due_total(self) -> Decimal:
        return q2(self.invoiced - self.credited + self.debited)

    @property
    def outstanding(self) -> Decimal:
        """Ciò che manca. Negativo quando il cliente ha versato più del dovuto."""
        return q2(self.due_total - self.collected)

    @property
    def overdue_amount(self) -> Decimal:
        return q2(sum((i.outstanding for i in self.installments if i.is_overdue(self.as_of)),
                      Decimal("0")))

    @property
    def first_overdue(self) -> date | None:
        return min((i.due for i in self.installments
                    if i.is_overdue(self.as_of) and i.due is not None), default=None)

    @property
    def days_overdue(self) -> int:
        first = self.first_overdue
        return (self.as_of - first).days if first is not None else 0

    @property
    def next_due(self) -> date | None:
        return min((i.due for i in self.installments
                    if i.due is not None and i.outstanding > 0 and i.due >= self.as_of),
                   default=None)

    def late_interest(self, until: date | None = None, *,
                      basis: InterestBasis = InterestBasis.COMMERCIAL,
                      rate: Decimal | int | str | None = None,
                      days_in_year: int | None = 365) -> LateInterest:
        """Gli interessi di mora di ogni rata, fino a ``until`` (predefinito: ``as_of``).

        Solo sugli **importi scaduti**, rata per rata (art. 4 c.7 D.Lgs.
        231/2002): una rata non ancora scaduta non produce interessi anche se
        quella prima è in ritardo. Gli incassi tolgono capitale dal giorno dopo.
        """
        end = until or self.as_of
        out = LateInterest((), None if rate is not None else InterestBasis(basis), days_in_year)
        for installment in self.installments:
            if installment.due is None or installment.amount <= 0:
                continue
            out = out + late_interest(installment.amount, installment.due, end, basis=basis,
                                      rate=rate, payments=installment.payments,
                                      days_in_year=days_in_year)
        return out

    def to_dict(self) -> dict[str, object]:
        return {
            "number": self.number, "issued": self.issued.isoformat(),
            "as_of": self.as_of.isoformat(), "status": self.status.value,
            "invoiced": f"{self.invoiced:.2f}", "credited": f"{self.credited:.2f}",
            "debited": f"{self.debited:.2f}", "due_total": f"{self.due_total:.2f}",
            "collected": f"{self.collected:.2f}", "outstanding": f"{self.outstanding:.2f}",
            "overdue_amount": f"{self.overdue_amount:.2f}", "days_overdue": self.days_overdue,
            "installments": [{"due": i.due.isoformat() if i.due else None,
                              "amount": f"{i.amount:.2f}", "paid": f"{i.paid:.2f}",
                              "outstanding": f"{i.outstanding:.2f}"} for i in self.installments],
            "advisories": [{"code": a.code, "message": a.message} for a in self.advisories],
        }


def _references(note: Invoice, invoice: Invoice) -> bool:
    return any(ref.kind == "invoice" and ref.doc_id == invoice.number
               and (ref.date is None or ref.date == invoice.date) for ref in note.references)


@dataclass
class _Row:
    """Una rata mentre la si costruisce: scadenza e importo."""

    due: date | None
    amount: Decimal


def _due_order(row: _Row) -> tuple[bool, date]:
    """Prima le scadenze note, dalla più vicina; quelle ignote per ultime."""
    return (row.due is None, row.due or date.max)


def _schedule(document: Invoice, total: Decimal,
              default_term_days: int | None) -> tuple[list[_Row], list[Advisory]]:
    """Le rate di un documento, in ordine di scadenza, che sommano a ``total``."""
    advisories: list[Advisory] = []
    fallback = (document.date + timedelta(days=default_term_days)
                if default_term_days is not None else None)
    if not document.payments:
        return [_Row(fallback, total)], advisories
    rows = [_Row(p.due_date or fallback, q2(p.amount) if p.amount is not None else Decimal("0"))
            for p in document.payments]
    missing = [i for i, p in enumerate(document.payments) if p.amount is None]
    if missing:
        rest = total - sum((r.amount for r in rows), Decimal("0"))
        if rest > 0:
            for i, share in zip(missing, _split_cents(rest, [Decimal("1")] * len(missing)),
                                strict=True):
                rows[i].amount = share
    rows.sort(key=_due_order)
    drift = total - sum((r.amount for r in rows), Decimal("0"))
    if drift:
        advisories.append(Advisory(
            "schedule_mismatch",
            f"Le rate del documento {document.number} sommano a "
            f"{total - drift:.2f} ma il cliente deve {total:.2f} (al netto di ritenute e IVA "
            "in scissione): la differenza è stata portata sulle ultime rate."))
        # Dall'ultima rata all'indietro, senza mai renderne una negativa.
        for row in reversed(rows):
            moved = drift if drift > 0 else max(drift, -row.amount)
            row.amount += moved
            drift -= moved
            if not drift:
                break
    return rows, advisories


def invoice_balance(invoice: Invoice, collections: Iterable[Collection] = (), *,
                    notes: Iterable[Invoice] = (), as_of: date,
                    default_term_days: int | None = None) -> InvoiceBalance:
    """Quanto è stato pagato di ``invoice``, e quanto ne manca, al giorno ``as_of``.

    * ``collections``: gli incassi già attribuiti a questa fattura (per
      dividerli fra più fatture c'è :func:`reconcile`).
    * ``notes``: le note di credito e di debito che la rettificano: si
      riconoscono dal riferimento alla fattura (``DatiFattureCollegate``), e una
      nota che non la cita viene rifiutata invece di essere contata.
    * ``default_term_days``: il termine quando il documento non dice una
      scadenza. Fra imprese la legge lo fissa a trenta giorni dal ricevimento
      della fattura (art. 4 c.2 lett. a D.Lgs. 231/2002): ``30`` lo applica dalla
      data del documento. Senza, una fattura senza scadenza non è mai «scaduta».

    Le regole, dichiarate:

    * le **rate** sono quelle di ``invoice.payments``; se non sommano a ciò che
      il cliente deve (:func:`amount_due`), la differenza va sulle ultime e un
      rilievo ``schedule_mismatch`` lo dice;
    * una **nota di credito** riduce le rate dall'ultima all'indietro: il
      cliente deve meno alla fine, non prima;
    * una **nota di debito** aggiunge le sue rate, con le sue scadenze;
    * gli **incassi** pagano le rate per scadenza, dalla più vecchia (art. 1193
      c.c.: prima il debito scaduto, poi il più antico).

    :raises ValidationError: una nota che non rettifica questa fattura, o una
        fattura passata al posto di una nota.
    """
    if invoice.document_type.corrects_an_earlier_document:
        raise ValidationError("La posizione si calcola su una fattura, non su una nota")
    advisories: list[Advisory] = []
    invoiced = amount_due(invoice)
    rows, found = _schedule(invoice, invoiced, default_term_days)
    advisories.extend(found)
    credited = debited = Decimal("0")
    for note in notes:
        if not note.document_type.corrects_an_earlier_document:
            raise ValidationError(
                f"{note.number} è di tipo {note.document_type.value}: fra le note vanno solo "
                "note di credito e di debito")
        if not _references(note, invoice):
            raise ValidationError(
                f"La nota {note.number} non cita la fattura {invoice.number}: non si può "
                "dire che la rettifichi")
        value = amount_due(note)
        if note.document_type.is_credit_note:
            credited += value
            remaining = value
            for row in sorted(rows, key=_due_order, reverse=True):
                cut = min(row.amount, remaining)
                row.amount -= cut
                remaining -= cut
                if not remaining:
                    break
        else:
            debited += value
            extra, found = _schedule(note, value, default_term_days)
            rows.extend(extra)
            advisories.extend(found)
    rows.sort(key=_due_order)

    received = sorted(collections, key=lambda c: c.on)
    paid = [Decimal("0")] * len(rows)
    trail: list[list[tuple[date, Decimal]]] = [[] for _ in rows]
    for collection in received:
        remaining = collection.amount
        for i, row in enumerate(rows):
            room = row.amount - paid[i]
            if room <= 0:
                continue
            take = min(room, remaining)
            paid[i] += take
            trail[i].append((collection.on, take))
            remaining -= take
            if not remaining:
                break
    installments = tuple(InstallmentStatus(row.due, q2(row.amount), q2(paid[i]), tuple(trail[i]))
                         for i, row in enumerate(rows))
    collected = q2(sum((c.amount for c in received), Decimal("0")))
    due_total = q2(invoiced - credited + debited)

    if due_total <= 0 and collected == 0 and credited > 0:
        status = PaymentStatus.CANCELLED
    elif collected > due_total:
        status = PaymentStatus.OVERPAID
    elif collected == due_total:
        status = PaymentStatus.PAID
    elif any(i.is_overdue(as_of) for i in installments):
        status = PaymentStatus.OVERDUE
    elif collected > 0:
        status = PaymentStatus.PARTIAL
    else:
        status = PaymentStatus.OPEN
    if due_total < 0:
        advisories.append(Advisory(
            "credit_exceeds_invoice",
            f"Le note di credito sulla fattura {invoice.number} superano ciò che il cliente "
            f"doveva ({invoiced:.2f}): la differenza è un debito verso il cliente."))
    return InvoiceBalance(invoice.number, invoice.date, as_of, invoiced, q2(credited),
                          q2(debited), collected, installments, tuple(received), status,
                          tuple(advisories))


# ── abbinamento degli incassi alle partite aperte ─────────────────────────


@dataclass(frozen=True)
class OpenItem:
    """Una partita aperta: un debito del cliente che un incasso può estinguere."""

    document: str
    amount: Decimal
    due: date | None = None
    #: Data del documento: a parità di scadenza decide «il più antico».
    issued: date | None = None
    #: Questa partita sono gli interessi di quel documento: un pagamento su
    #: quel documento va prima agli interessi (art. 1194 c.c.).
    interest_for: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "amount", q2(D(self.amount)))


@dataclass(frozen=True)
class Allocation:
    """Una parte di un incasso imputata a una partita, e la regola che l'ha deciso."""

    #: Posizione dell'incasso nella sequenza passata a :func:`reconcile`.
    collection: int
    document: str
    amount: Decimal
    #: ``declared`` (indicata da chi paga), ``interest_first`` (art. 1194),
    #: ``overdue`` (scaduta, la più vecchia), ``not_yet_due`` (non ancora
    #: scaduta, la più vecchia), ``proportional`` (i criteri non bastano).
    rule: str


@dataclass(frozen=True)
class Reconciliation:
    allocations: tuple[Allocation, ...]
    #: Per ogni incasso, ciò che non ha trovato partite: un anticipo o un
    #: versamento in eccesso, da restituire o da tenere a credito del cliente.
    unallocated: tuple[Decimal, ...]
    #: Le partite dopo gli incassi, con ciò che ne resta.
    remaining: tuple[OpenItem, ...]

    def allocated_to(self, document: str) -> Decimal:
        return q2(sum((a.amount for a in self.allocations if a.document == document),
                      Decimal("0")))

    def to_dict(self) -> dict[str, object]:
        return {
            "allocations": [{"collection": a.collection, "document": a.document,
                             "amount": f"{a.amount:.2f}", "rule": a.rule}
                            for a in self.allocations],
            "unallocated": [f"{u:.2f}" for u in self.unallocated],
            "remaining": [{"document": i.document, "amount": f"{i.amount:.2f}",
                           "due": i.due.isoformat() if i.due else None}
                          for i in self.remaining if i.amount > 0],
        }


def open_items(balances: Iterable[InvoiceBalance]) -> list[OpenItem]:
    """Le partite aperte delle posizioni date: una per rata con qualcosa da incassare."""
    out: list[OpenItem] = []
    for balance in balances:
        for installment in balance.installments:
            if installment.outstanding > 0:
                out.append(OpenItem(balance.number, installment.outstanding,
                                    installment.due, balance.issued))
    return out


def declared_documents(text: str | None, candidates: Iterable[str]) -> tuple[str, ...]:
    """I numeri di documento, fra ``candidates``, citati in una causale.

    Cerca il numero intero, non un pezzo: «12/2026» non si trova dentro
    «112/2026». Restituisce i numeri nell'ordine in cui compaiono nel testo,
    che per l'art. 1193 c.c. è l'ordine in cui chi paga li vuole saldare.
    """
    if not text:
        return ()
    found: list[tuple[int, str]] = []
    for number in set(candidates):
        if not number:
            continue
        match = re.search(rf"(?<![0-9A-Za-z]){re.escape(number)}(?![0-9A-Za-z])", text)
        if match:
            found.append((match.start(), number))
    return tuple(n for _, n in sorted(found))


def _age(item: OpenItem) -> tuple[date, date]:
    return (item.due or date.max, item.issued or date.max)


def reconcile(items: Sequence[OpenItem], collections: Sequence[Collection]) -> Reconciliation:
    """Imputa gli incassi alle partite aperte con le regole del codice civile.

    Per ogni incasso, in ordine di data:

    1. **ciò che chi paga ha dichiarato** (``Collection.declared``), nell'ordine
       dato: «chi ha più debiti … può dichiarare, quando paga, quale debito
       intende soddisfare» (art. 1193 c.1 c.c.);
    2. poi i **debiti scaduti**, dal più vecchio (art. 1193 c.2: prima lo
       scaduto; fra più scaduti il meno garantito, il più oneroso, il più
       antico). Garanzia e onerosità il pacchetto non le conosce: sono
       considerate uguali, e decide la scadenza;
    3. poi quelli **non ancora scaduti**, dal più vecchio: il codice non fissa un
       ordine fra debiti non scaduti, e questa è una scelta del pacchetto;
    4. a parità di scadenza e di data, **in proporzione** («se tali criteri non
       soccorrono, l'imputazione è fatta proporzionalmente»).

    In ognuno dei passi, se un documento ha una partita di **interessi**
    (``OpenItem.interest_for``), il pagamento va prima a quella: il debitore
    non può imputare al capitale prima che agli interessi senza il consenso del
    creditore (art. 1194 c.c.). Una partita «scaduta» è quella la cui scadenza è
    arrivata il giorno dell'incasso o prima.

    Ciò che avanza resta in ``unallocated``: non sparisce e non diventa uno
    sconto.
    """
    remaining = list(items)
    balance = [i.amount for i in remaining]
    allocations: list[Allocation] = []
    leftovers = [Decimal("0")] * len(collections)

    def take(index: int, budget: Decimal, rule: str, collection: int) -> Decimal:
        cut = min(balance[index], budget)
        if cut <= 0:
            return Decimal("0")
        balance[index] -= cut
        allocations.append(Allocation(collection, remaining[index].document, cut, rule))
        return cut

    def interest_of(document: str) -> list[int]:
        return sorted((j for j, item in enumerate(remaining)
                       if item.interest_for == document and balance[j] > 0),
                      key=lambda j: _age(remaining[j]))

    def capital_open(document: str) -> bool:
        return any(item.document == document and item.interest_for is None and balance[j] > 0
                   for j, item in enumerate(remaining))

    for k in sorted(range(len(collections)), key=lambda n: collections[n].on):
        collection = collections[k]
        budget = collection.amount
        for document in collection.declared:
            for j in interest_of(document):
                budget -= take(j, budget, "interest_first", k)
            for j in sorted((j for j, item in enumerate(remaining)
                             if item.document == document and balance[j] > 0),
                            key=lambda j: _age(remaining[j])):
                budget -= take(j, budget, "declared", k)
        for overdue in (True, False):
            if budget <= 0:
                break
            rule = "overdue" if overdue else "not_yet_due"
            # Gli interessi stanno col loro capitale; da soli, se il capitale è
            # già pagato, sono un debito come un altro.
            candidates = [i for i, item in enumerate(remaining) if balance[i] > 0
                          and (item.interest_for is None or not capital_open(item.interest_for))
                          and (item.due is not None and item.due <= collection.on) == overdue]
            groups: dict[tuple[date, date], list[int]] = {}
            for i in candidates:
                groups.setdefault(_age(remaining[i]), []).append(i)
            for age in sorted(groups):
                if budget <= 0:
                    break
                group = groups[age]
                for i in group:
                    for j in interest_of(remaining[i].document):
                        budget -= take(j, budget, "interest_first", k)
                owed = sum((balance[i] for i in group), Decimal("0"))
                if len(group) == 1 or budget >= owed:
                    for i in group:
                        budget -= take(i, budget, rule, k)
                    continue
                # I criteri non soccorrono: in proporzione, al centesimo.
                for i, share in zip(group, _split_cents(budget, [balance[i] for i in group]),
                                    strict=True):
                    budget -= take(i, share, "proportional", k)
        leftovers[k] = q2(budget)
    after = tuple(OpenItem(i.document, balance[n], i.due, i.issued, i.interest_for)
                  for n, i in enumerate(remaining))
    return Reconciliation(tuple(allocations), tuple(leftovers), after)


# ── la nota di debito degli interessi ─────────────────────────────────────


def _exclusion_reference(day: date) -> str:
    """La norma che esclude gli interessi moratori dalla base imponibile, in vigore quel giorno.

    Fino al 31/12/2026 l'art. 15 c.1 n.1 DPR 633/72; dal 1° gennaio 2027 il
    testo unico IVA (D.Lgs. 10/2026, art. 171) lo abroga e la stessa regola è
    l'art. 29 c.1 lett. a.
    """
    if day >= date(2027, 1, 1):
        return "Escluso art. 29 c.1 lett. a D.Lgs. 10/2026 (interessi moratori)"
    return "Escluso art. 15 c.1 n.1 DPR 633/72 (interessi moratori)"


def late_interest_note(invoice: Invoice, interest: LateInterest, *, number: str, date: date,
                       description: str | None = None,
                       extra_lines: Sequence[LineItem] = (),
                       payments: Sequence[Payment] | None = None) -> Invoice:
    """La **nota di debito** che addebita gli interessi di mora su ``invoice``.

    Gli interessi moratori **non concorrono alla base imponibile** (art. 15 c.1
    n.1 DPR 633/72; dal 2027 art. 29 c.1 lett. a del testo unico IVA): la riga è
    ad aliquota zero con natura N1 («escluse ex art. 15») e il riferimento
    normativo in vigore alla data della nota. Nasce da
    :func:`~einvoice.commerce.debit_note_for`, quindi cita la fattura e ne
    eredita destinatario e formato; la scissione dei pagamenti no, perché su
    un importo senza IVA non c'è niente da scindere.

    * ``extra_lines``: altro da addebitare nella stessa nota, per esempio i 40
      euro forfettari dell'art. 6 D.Lgs. 231/2002 (:data:`RECOVERY_COSTS_FLAT`):
      la natura IVA di quel risarcimento la sceglie chi addebita.
    * L'**imposta di bollo** su un documento senza IVA sopra 77,47 euro non è
      decisa qui: la nota si passa a :func:`einvoice.stamp_duty.apply_stamp_duty`,
      che la valuta con le sue regole.

    :raises ValidationError: interessi a zero.
    """
    if interest.total <= 0:
        raise ValidationError("Nota di interessi: non ci sono interessi da addebitare")
    locale = locale_for_country(invoice.seller.country_code)
    start, end = interest.start, interest.end
    assert start is not None and end is not None
    text = (description or "").strip() or translate(
        "payments.late_interest_line", locale, start=f"{start:%d/%m/%Y}",
        end=f"{end:%d/%m/%Y}", number=invoice.number, date=f"{invoice.date:%d/%m/%Y}")
    line = LineItem(description=text, quantity=Decimal("1"), unit_price=interest.total,
                    vat_rate=Decimal("0"), nature=VatNature.EXCLUDED,
                    exemption_reason=_exclusion_reference(date))
    note = debit_note_for(invoice, number=number, date=date, lines=[line, *extra_lines])
    note.split_payment = False
    note.exigibility = None
    if payments is not None:
        note.payments = list(payments)
    return note


def interest_rates_reference() -> dict[str, object]:
    """Le tabelle dei tassi in forma serializzabile (stringhe, mai ``float``),
    con la fonte di ogni valore: per una schermata che le mostra."""
    return {
        "verified_as_of": PAYMENTS_VERIFIED_AS_OF.isoformat(),
        "late_payment_spread": f"{LATE_PAYMENT_SPREAD}",
        "ecb_reference_rates": {f"{y}-{s}": f"{r}" for (y, s), r in ECB_REFERENCE_RATES.items()},
        "legal_interest_rates": {str(y): f"{r}" for y, r in LEGAL_INTEREST_RATES.items()},
        "sources": dict(RATE_SOURCES),
    }
