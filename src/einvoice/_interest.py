"""I tassi di mora, ognuno con la sua fonte, e il conto degli interessi.

È la parte di :mod:`einvoice.payments` che legge le tabelle: i nomi pubblici si
importano da lì.
"""
from __future__ import annotations

import calendar
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from enum import Enum

from ._messages import shown
from .errors import ValidationError
from .money import D, q2

#: Quando tassi e regole di questo modulo sono stati riletti sulle fonti.
PAYMENTS_VERIFIED_AS_OF = date(2026, 12, 25)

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
    2027: Decimal("3.40"),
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
    "legal:2027": "DM 14/12/2026, GU Serie generale n. 291 del 15/12/2026 (26A06595)",
}

#: Il risarcimento forfettario delle spese di recupero (art. 6 c.2 D.Lgs.
#: 231/2002): spetta «senza che sia necessaria la costituzione in mora». Il
#: pacchetto non lo aggiunge da sé alla nota degli interessi: il trattamento IVA
#: di un risarcimento lo decide chi addebita (vedi :func:`late_interest_note`).
RECOVERY_COSTS_FLAT = Decimal("40.00")
_HUNDRED = Decimal("100")

#: Le chiavi di :data:`RATE_SOURCES`: ``ecb:2027-1`` è un semestre, ``legal:2028`` un anno.
_RATE_KEY = re.compile(r"ecb:[0-9]{4}-[12]|legal:[0-9]{4}")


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

def _rate_key(day: date, basis: InterestBasis) -> str:
    if basis is InterestBasis.COMMERCIAL:
        return f"ecb:{day.year:04d}-{1 if day.month <= 6 else 2}"
    return f"legal:{day.year:04d}"


def _last_day(day: date, basis: InterestBasis) -> date:
    """L'ultimo giorno in cui vale il tasso di ``day``: fine semestre o fine anno."""
    if basis is InterestBasis.COMMERCIAL and day.month <= 6:
        return date(day.year, 6, 30)
    return date(day.year, 12, 31)


def _table_span(basis: InterestBasis) -> tuple[date, date]:
    """Il primo e l'ultimo giorno che la tabella del pacchetto conosce."""
    if basis is InterestBasis.COMMERCIAL:
        first, last = (date(year, 1 if half == 1 else 7, 1)
                       for year, half in (min(ECB_REFERENCE_RATES), max(ECB_REFERENCE_RATES)))
    else:
        first, last = (date(year, 1, 1)
                       for year in (min(LEGAL_INTEREST_RATES), max(LEGAL_INTEREST_RATES)))
    return first, _last_day(last, basis)


def _published_rate(key: str, value: Decimal | int | str) -> Decimal:
    """Un tasso passato da chi chiama, dopo i controlli che un refuso non supera."""
    if not isinstance(key, str) or not _RATE_KEY.fullmatch(key):
        raise ValidationError(
            f"Tasso pubblicato: chiave {shown(key)} non riconosciuta. Si scrivono come in "
            "RATE_SOURCES: «ecb:AAAA-S» il tasso BCE di un semestre, «legal:AAAA» il saggio "
            "legale di un anno")
    try:
        rate = D(value)
    except ValidationError as exc:
        raise ValidationError(f"Tasso pubblicato {key}: {exc}") from exc
    if not 0 <= rate <= _HUNDRED:
        raise ValidationError(f"Tasso pubblicato {key}: {rate} non è una percentuale")
    if key.startswith("ecb:") and rate >= LATE_PAYMENT_SPREAD:
        raise ValidationError(
            f"Tasso pubblicato {key}: {rate} sembra già maggiorato degli {LATE_PAYMENT_SPREAD} "
            "punti di mora. Qui va il solo tasso di riferimento BCE; un tasso di mora già "
            "calcolato si passa con rate=")
    return rate


def _known_rates(published: Mapping[str, Decimal | int | str] | None) -> dict[str, Decimal]:
    """La tabella del pacchetto più i valori usciti dopo, con le chiavi di RATE_SOURCES."""
    known = {f"ecb:{year:04d}-{half}": rate for (year, half), rate in ECB_REFERENCE_RATES.items()}
    known |= {f"legal:{year:04d}": rate for year, rate in LEGAL_INTEREST_RATES.items()}
    for key, value in (published or {}).items():
        rate = _published_rate(key, value)
        if known.setdefault(key, rate) != rate:
            raise ValidationError(
                f"Tasso pubblicato {key}: {rate} è diverso dal {known[key]} in tabella "
                f"({RATE_SOURCES.get(key, 'senza fonte')})")
    return known


def _rate_on(day: date, basis: InterestBasis, known: Mapping[str, Decimal]) -> Decimal | None:
    rate = known.get(_rate_key(day, basis))
    if rate is None or basis is InterestBasis.LEGAL:
        return rate
    return rate + LATE_PAYMENT_SPREAD


def _last_known(basis: InterestBasis, known: Mapping[str, Decimal]) -> date:
    _, last = _table_span(basis)
    while _rate_key(after := last + timedelta(days=1), basis) in known:
        last = _last_day(after, basis)
    return last


def _missing_rate(day: date, basis: InterestBasis, known: Mapping[str, Decimal]) -> ValidationError:
    """Che cosa manca e che cosa può fare chi non può aspettare la prossima versione."""
    key = _rate_key(day, basis)
    if basis is InterestBasis.COMMERCIAL:
        what = f"Tasso di riferimento BCE del {key[-1]}° semestre {day.year}"
        value = f"il tasso BCE, senza gli {LATE_PAYMENT_SPREAD} punti"
    else:
        what, value = f"Saggio degli interessi legali del {day.year}", "il saggio legale"
    message = (
        f"{what} non in tabella (verificata il {PAYMENTS_VERIFIED_AS_OF:%d/%m/%Y}). Se è uscito in "
        f'Gazzetta Ufficiale si passa con published_rates={{"{key}": …}} ({value}); un tasso '
        "concordato fra le parti si passa con rate=")
    if day >= _table_span(basis)[0]:
        message += (f". late_interest può anche fermarsi al {_last_known(basis, known):%d/%m/%Y}, "
                    "con stop_at_last_rate=True")
    return ValidationError(message)


def late_payment_rate(day: date, basis: InterestBasis = InterestBasis.COMMERCIAL, *,
                      published_rates: Mapping[str, Decimal | int | str] | None = None) -> Decimal:
    """Il tasso annuo di mora, in percento, che vale il giorno ``day``.

    ``published_rates`` aggiunge alla tabella i valori usciti in Gazzetta dopo
    questa versione del pacchetto, con le chiavi di :data:`RATE_SOURCES`:
    ``{"ecb:2027-1": "2.90"}`` è il tasso di riferimento BCE di un semestre
    (gli otto punti li aggiunge la funzione), ``{"legal:2028": "3"}`` il saggio
    legale di un anno. Un valore diverso da quello in tabella è un errore.

    :raises ValidationError: il semestre o l'anno non sono in tabella né in
        ``published_rates``. Il tasso non si prende dal periodo vicino.
    """
    basis = InterestBasis(basis)
    known = _known_rates(published_rates)
    rate = _rate_on(day, basis, known)
    if rate is None:
        raise _missing_rate(day, basis, known)
    return rate


def rates_known_until(
        basis: InterestBasis = InterestBasis.COMMERCIAL, *,
        published_rates: Mapping[str, Decimal | int | str] | None = None) -> date:
    """L'ultimo giorno di cui si conosce il tasso, senza buchi prima.

    È il giorno a cui si ferma ``late_interest(…, stop_at_last_rate=True)``, e
    quello da confrontare con oggi per accorgersi che un tasso va aggiunto.
    """
    return _last_known(InterestBasis(basis), _known_rates(published_rates))


def _rate_boundaries(start: date, end: date, basis: InterestBasis | None) -> set[date]:
    """I giorni, dentro ``(start, end]``, da cui il tasso può cambiare: il 1° gennaio
    per entrambe le basi, anche il 1° luglio per la mora commerciale, nessuno
    per un tasso concordato (``basis=None``)."""
    if basis is None:
        return set()
    months = (1, 7) if basis is InterestBasis.COMMERCIAL else (1,)
    return {day for year in range(start.year, end.year + 1) for month in months
            if start < (day := date(year, month, 1)) <= end}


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
    #: Il primo giorno di mora **rimasto fuori** perché il suo tasso non è noto
    #: (``stop_at_last_rate=True``); ``None`` quando il conto è completo.
    missing_from: date | None = None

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
        """Gli interessi di due crediti insieme, per esempio due rate. Se uno dei
        due si è fermato, la somma è incompleta dal primo dei due giorni."""
        stops = [day for day in (self.missing_from, other.missing_from) if day is not None]
        return LateInterest(tuple(sorted(self.periods + other.periods,
                                         key=lambda p: (p.start, p.end))),
                            self.basis if self.basis == other.basis else None,
                            self.days_in_year, min(stops, default=None))

    def to_dict(self) -> dict[str, object]:
        return {
            "basis": self.basis.value if self.basis else None,
            "days_in_year": self.days_in_year,
            "total": f"{self.total:.2f}",
            "missing_from": self.missing_from.isoformat() if self.missing_from else None,
            "periods": [{"start": p.start.isoformat(), "end": p.end.isoformat(),
                         "principal": f"{p.principal:.2f}", "rate": f"{p.rate}",
                         "days": p.days, "amount": f"{p.amount:.2f}"} for p in self.periods],
        }


def _year_length(year: int, days_in_year: int | None) -> int:
    if days_in_year is not None:
        return days_in_year
    return 366 if calendar.isleap(year) else 365


def _paid_by_day(payments: Iterable[tuple[date, Decimal | int | str]]) -> dict[date, Decimal]:
    out: dict[date, Decimal] = {}
    for day, amount in payments:
        value = q2(D(amount))
        if value <= 0:
            raise ValidationError("Un pagamento deve avere un importo positivo")
        out[day] = out.get(day, Decimal("0")) + value
    return out


def late_interest(principal: Decimal | int | str, due: date, until: date, *,
                  basis: InterestBasis = InterestBasis.COMMERCIAL,
                  rate: Decimal | int | str | None = None,
                  payments: Iterable[tuple[date, Decimal | int | str]] = (),
                  days_in_year: int | None = 365,
                  published_rates: Mapping[str, Decimal | int | str] | None = None,
                  stop_at_last_rate: bool = False) -> LateInterest:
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

    Il tasso di un semestre esce in Gazzetta a semestre iniziato. Finché manca,
    la funzione solleva, e chi non può aspettare sceglie:

    * ``published_rates``: i valori già usciti che questa versione non ha,
      come in :func:`late_payment_rate`;
    * ``stop_at_last_rate=True``: il conto si ferma all'ultimo giorno di cui si
      conosce il tasso (:func:`rates_known_until`) e lo dice in
      ``missing_from``. Il resto si chiede dopo, con ``due=interessi.end``.
      Prima dell'inizio della tabella il conto non si ferma e solleva: quel tasso
      è uscito da anni.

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
    law = InterestBasis(basis) if fixed is None else None
    known = _known_rates(published_rates)
    paid = _paid_by_day(payments)
    # Ciò che è stato pagato entro la scadenza non è mai stato in ritardo.
    capital -= sum((paid.pop(day) for day in [d for d in paid if d <= due]), Decimal("0"))
    if capital <= 0 or until <= due:
        return LateInterest((), law, days_in_year)

    cuts = _rate_boundaries(due, until, law)
    if days_in_year is None:
        cuts |= {date(y, 1, 1) for y in range(due.year + 1, until.year + 1)}
    # Il capitale cambia il giorno DOPO ogni pagamento.
    cuts |= {d + timedelta(days=1) for d in paid if due < d < until}
    periods: list[InterestPeriod] = []
    start = due + timedelta(days=1)
    for cut in [*sorted(c for c in cuts if c > start), until + timedelta(days=1)]:
        end = cut - timedelta(days=1)
        if capital > 0 and end >= start:
            percent = fixed if law is None else _rate_on(start, law, known)
            if percent is None:
                assert law is not None
                if not stop_at_last_rate or start < _table_span(law)[0]:
                    raise _missing_rate(start, law, known)
                return LateInterest(tuple(periods), law, days_in_year, missing_from=start)
            days = (end - start).days + 1
            amount = q2(capital * percent / _HUNDRED * days / _year_length(start.year, days_in_year))
            periods.append(InterestPeriod(start, end, capital, percent, days, amount))
        capital -= paid.get(end, Decimal("0"))
        start = cut
    return LateInterest(tuple(periods), law, days_in_year)
