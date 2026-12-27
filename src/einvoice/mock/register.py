"""Un registratore di cassa simulato: scontrini, resi, annulli, chiusura.

Chi vende al banco in Italia emette il documento commerciale da un registratore
telematico, che lo numera, lo tiene in memoria e a fine giornata trasmette i
corrispettivi. Provare quel giro con un dispositivo vero vuol dire avere il
dispositivo: :class:`MockRegister` ne fa le veci.

    from einvoice.mock import MockRegister

    rt = MockRegister(country="IT")
    scontrino = rt.sale(lines, payments=[ReceiptPayment("card", "24.00")])
    reso = rt.return_goods(scontrino, lines={0: 1})
    chiusura = rt.close_day()          # corrispettivi, e l'esito della trasmissione

Numera come un registratore vero — ``NNNN-NNNN``, numero di chiusura e numero
del documento nella giornata — rifiuta ciò che un registratore rifiuta (un reso
oltre il venduto, un annullo di un documento già annullato, una vendita a
dispositivo chiuso) e sa guastarsi a comando, perché è sul guasto che si vede
se un'applicazione perde uno scontrino.

Per gli altri paesi segue il regime di :mod:`einvoice.devices`: dove ogni
scontrino va confermato in tempo reale restituisce un codice di conferma per
ciascuno, dove serve una chiusura la trasmette, dove non serve un dispositivo
numera e basta. **Non riproduce il protocollo di nessun dispositivo**: è il
comportamento, non il filo.
"""
from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal

from ..commerce import Takings, daily_takings
from ..devices import FiscalDeviceRegime, device_regime
from ..errors import ProviderError, ValidationError
from ..models import LineItem
from ..receipt import CommercialDocument, ReceiptKind, ReceiptPayment
from .days import fiscal_day

__all__ = ["MockRegister", "RegisterClosure", "REGISTER_FAULTS"]

#: I guasti che il registratore sa simulare.
REGISTER_FAULTS: dict[str, str] = {
    "paper_out": "Carta esaurita",
    "offline": "Dispositivo non raggiungibile",
    "out_of_service": "Dispositivo fuori servizio",
    "transmission_failed": "Trasmissione dei corrispettivi non riuscita",
}


@dataclass
class RegisterClosure:
    """Una chiusura giornaliera: ciò che il registratore ha trasmesso."""

    number: int
    day: date
    takings: Takings
    documents: int
    #: La trasmissione dei corrispettivi è andata a buon fine.
    transmitted: bool
    #: L'identificativo che il fisco restituisce, quando il regime ne prevede uno.
    confirmation: str | None = None
    message: str = ""

    def to_dict(self) -> dict:
        return {"number": self.number, "day": self.day.isoformat(),
                "documents": self.documents, "transmitted": self.transmitted,
                "confirmation": self.confirmation, "message": self.message,
                "takings": self.takings.to_dict()}


@dataclass
class MockRegister:
    """Un dispositivo fiscale simulato per ``country``."""

    country: str = "IT"
    #: La matricola stampata sui documenti. Comincia per ``MOCK``: un
    #: documento uscito da qui si riconosce a vista.
    serial: str = "MOCK96SRT000001"
    merchant: str = ""
    merchant_details: list[str] = field(default_factory=list)
    #: Da dove prendere la data: di norma oggi, sul calendario italiano.
    today: date | None = None
    #: Il numero dell'ultima chiusura fatta.
    closures_done: int = 0

    regime: FiscalDeviceRegime = field(init=False)
    documents: list[CommercialDocument] = field(default_factory=list, init=False)
    closures: list[RegisterClosure] = field(default_factory=list, init=False)
    #: Il codice di conferma di ogni documento, dove il regime è in tempo reale.
    confirmations: dict[str, str] = field(default_factory=dict, init=False)
    _fault: str | None = field(default=None, init=False)
    _in_day: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        self.country = self.country.upper()
        self.regime = device_regime(self.country)

    # ── guasti ────────────────────────────────────────────────────────
    def fail(self, fault: str | None) -> None:
        """Il prossimo documento (o la prossima chiusura) fallisce così.

        ``None`` ripara. Un guasto resta finché non lo si toglie, come un
        rotolo finito resta finito finché qualcuno non lo cambia.
        """
        if fault is not None and fault not in REGISTER_FAULTS:
            raise ValidationError(
                f"Guasto sconosciuto: {fault!r}. Previsti: {', '.join(REGISTER_FAULTS)}")
        self._fault = fault

    def _guard(self) -> None:
        if self._fault in ("paper_out", "offline", "out_of_service"):
            raise ProviderError(
                f"Mock: {REGISTER_FAULTS[self._fault]} (matricola {self.serial}).",
                raw={"mock": True, "fault": self._fault})

    # ── documenti ─────────────────────────────────────────────────────
    def _day(self) -> date:
        return self.today or fiscal_day(datetime.now(UTC))

    def _number(self) -> str:
        self._in_day += 1
        return f"{self.closures_done + 1:04d}-{self._in_day:04d}"

    def _emit(self, document: CommercialDocument) -> CommercialDocument:
        document.fiscal = self.regime.needs_a_device
        document.rt_serial = self.serial
        document.country = self.country
        self.documents.append(document)
        if self.regime.reporting == "realtime":
            digest = hashlib.sha256(
                f"{self.serial}|{document.number}|{document.total()}".encode()).hexdigest()
            self.confirmations[document.number] = f"MOCK-{digest[:16].upper()}"
        return document

    def sale(self, lines: Sequence[LineItem], *,
             payments: Sequence[ReceiptPayment] = (), lottery_code: str | None = None,
             customer_tax_id: str | None = None) -> CommercialDocument:
        """Un documento commerciale di vendita."""
        self._guard()
        if not lines:
            raise ValidationError("Vendita senza righe: non c'è niente da battere")
        return self._emit(CommercialDocument(
            number=self._number(), date=self._day(), lines=list(lines),
            payments=list(payments), merchant=self.merchant,
            merchant_details=list(self.merchant_details), lottery_code=lottery_code,
            customer_tax_id=customer_tax_id))

    def _sale_named(self, original: CommercialDocument | str) -> CommercialDocument:
        number = original if isinstance(original, str) else original.number
        found = next((d for d in self.documents
                      if d.number == number and d.kind is ReceiptKind.SALE), None)
        if found is None:
            raise ValidationError(
                f"Il documento {number} non è fra quelli di vendita emessi da questo "
                f"dispositivo ({self.serial})")
        return found

    def _reversals(self, sale: CommercialDocument) -> list[CommercialDocument]:
        return [d for d in self.documents if d.kind.reverses and d.refers_to is not None
                and d.refers_to.number == sale.number]

    def return_goods(self, original: CommercialDocument | str, *,
                     lines: Mapping[int, Decimal | int | str] | None = None,
                     payments: Sequence[ReceiptPayment] | None = None) -> CommercialDocument:
        """Un documento di reso per merce di ``original``.

        :raises ValidationError: quantità oltre ciò che resta da rendere, o un
            documento che questo dispositivo non ha emesso.
        """
        self._guard()
        sale = self._sale_named(original)
        document = sale.return_document(
            number="", date=self._day(), lines=lines,
            already_returned=self._reversals(sale), payments=payments)
        document.number = self._number()
        return self._emit(document)

    def void(self, original: CommercialDocument | str) -> CommercialDocument:
        """Un documento di annullo per ``original``, per intero.

        :raises ValidationError: il documento è già stato annullato, o ne è
            già stato reso qualcosa.
        """
        self._guard()
        sale = self._sale_named(original)
        if self._reversals(sale):
            raise ValidationError(
                f"Il documento {sale.number} ha già un reso o un annullo: non si può "
                "annullare")
        document = sale.void_document(number="", date=self._day())
        document.number = self._number()
        return self._emit(document)

    # ── chiusura ──────────────────────────────────────────────────────
    def open_documents(self) -> list[CommercialDocument]:
        """I documenti emessi dall'ultima chiusura."""
        return self.documents[len(self.documents) - self._in_day:] if self._in_day else []

    def close_day(self) -> RegisterClosure:
        """La chiusura giornaliera, con la trasmissione dei corrispettivi.

        Chiude anche se la trasmissione fallisce, come fa un registratore: i
        corrispettivi restano in memoria e ``transmitted`` è ``False`` — è il
        caso che un'applicazione deve saper mostrare, perché da lì partono i
        giorni entro cui il dato va comunque fatto arrivare.
        """
        if self._fault in ("offline", "out_of_service"):
            self._guard()
        day_documents = self.open_documents()
        takings = daily_takings(day_documents)
        number = self.closures_done + 1
        failed = self._fault == "transmission_failed"
        reports = self.regime.reporting in ("daily", "realtime", "periodic")
        transmitted = reports and not failed
        confirmation = None
        if transmitted:
            digest = hashlib.sha256(
                f"{self.serial}|{number}|{takings.total}".encode()).hexdigest()
            confirmation = f"MOCK-{digest[:12].upper()}"
        if failed:
            message = REGISTER_FAULTS["transmission_failed"]
        elif not reports:
            message = "Questo regime non prevede una trasmissione dei corrispettivi."
        else:
            message = "Corrispettivi trasmessi."
        closure = RegisterClosure(
            number=number, day=self._day(), takings=takings, documents=len(day_documents),
            transmitted=transmitted, confirmation=confirmation, message=message)
        self.closures.append(closure)
        self.closures_done = number
        self._in_day = 0
        return closure
