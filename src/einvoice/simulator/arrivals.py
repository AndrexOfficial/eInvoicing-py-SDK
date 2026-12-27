"""Le fatture che arrivano a un fornitore simulato.

Un'azienda riceve fatture anche quando non ne manda: qui ne arriva una per ogni giorno
lavorativo dell'ultima settimana, alle 8:30, da un fornitore che non esiste, nel formato
della piattaforma. Il ciclo passivo si prova senza preparare niente, e
:meth:`Arrivals.add` fa arrivare i file che si vogliono.

Una fattura d'esempio porta il giorno nell'identificativo (``SIM-IN-20261224``): un altro
processo che lo riceve la riscrive uguale. Che sia già stata presa, invece, lo ricorda solo
il filo che l'ha consegnata.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import cached_property
from typing import TYPE_CHECKING, Any

from .._clock import european_time
from ..countries import renderer_for_country, supported_countries, validate_tax_id
from ..errors import EInvoiceError
from ..formats.ksef import KsefDetails
from ..mock.sdi import sdi_identifier, unwrap_p7m
from ..models import BankAccount, LineItem, Payment
from ..parsing import parse_invoice
from ..transport.presets import PROVIDER_PRESETS
from ..transport.providers import renderer_for_provider
from ..transport.rehearsal import example_company, specimen_invoice
from .ids import TEXT_MARK
from .network import standard_of

if TYPE_CHECKING:
    from ..models import Invoice, Party
    from .network import SimulatedNetwork
    from .services.base import Settings

__all__ = ["ARRIVAL_MARK", "Arrivals", "SimulatedArrival"]

#: Come comincia l'identificativo di un documento ricevuto.
ARRIVAL_MARK = f"{TEXT_MARK}IN-"
_SAMPLE = re.compile(rf"{ARRIVAL_MARK}(\d{{4}})(\d{{2}})(\d{{2}})")
#: Quanti giorni indietro vanno le fatture d'esempio.
_DAYS = 7
_AT = time(8, 30)
#: Un IBAN d'esempio: quello delle istruzioni, col controllo giusto.
_ACCOUNT = BankAccount("IT60X0542811101000000123456", holder="Fornitore d'esempio")
#: Di quante ore sono avanti su UTC, d'inverno, gli orologi dei paesi che non hanno l'ora
#: dell'Europa centrale.
_WINTER = {**dict.fromkeys(("GB", "IE", "PT"), 0),
           **dict.fromkeys(("BG", "CY", "EE", "FI", "GR", "LT", "LV", "RO"), 2)}


@dataclass
class SimulatedArrival:
    """Un documento arrivato al fornitore simulato."""

    #: L'identificativo che il fornitore gli ha dato.
    key: str
    content: bytes = field(repr=False)
    filename: str
    at: datetime
    #: Chi lo ha ricevuto ha detto di averlo preso.
    confirmed: bool = False
    #: Le risposte mandate, nell'ordine: ``word`` è la parola del fornitore, il resto ciò
    #: che l'accompagnava (``reason``, ``amount``…).
    responses: list[dict[str, str]] = field(default_factory=list)

    @cached_property
    def invoice(self) -> Invoice | None:
        """La fattura, o ``None`` se il file non si legge."""
        try:
            return parse_invoice(unwrap_p7m(self.content))
        except (EInvoiceError, ValueError):
            return None

    @property
    def sdi_id(self) -> str:
        """L'identificativo che le ha dato SdI; vuoto se non è passata di lì."""
        if standard_of(self.content) != "fatturapa":
            return ""
        return sdi_identifier(self.content, self.filename)

    def facts(self) -> dict[str, Any]:
        """Ciò che un fornitore racconta di lei in un elenco: chi l'ha emessa, il numero,
        la data."""
        invoice = self.invoice
        if invoice is None:
            return {}
        seller = invoice.seller
        return {"sender": seller.vat_number or seller.tax_code or seller.name, "number": invoice.number,
                "date": invoice.date.isoformat()}


class Arrivals:
    """I documenti arrivati a un fornitore, dal più vecchio.

    ``named`` dà a un documento l'identificativo del fornitore, dove ha una forma sua:
    riceve il nostro, il file e l'istante.
    """

    def __init__(self, settings: Settings, network: SimulatedNetwork,
                 named: Callable[[str, bytes, datetime], str] | None = None) -> None:
        self._settings = settings
        self._network = network
        self._named = named or (lambda key, _content, _at: key)
        #: Sotto il nostro identificativo.
        self._known: dict[str, SimulatedArrival] = {}

    def __iter__(self) -> Any:
        return iter(self.all())

    def all(self) -> list[SimulatedArrival]:
        """Tutto ciò che è arrivato fin qui."""
        today = self._network.now().date()
        for back in range(_DAYS, -1, -1):
            self._sample(today - timedelta(days=back))
        return sorted(self._known.values(), key=lambda arrival: (arrival.at, arrival.key))

    def find(self, key: str) -> SimulatedArrival | None:
        """Il documento dietro un identificativo, anche d'esempio e anche di un altro processo."""
        found = _SAMPLE.fullmatch(key)
        if found is None or key in self._known:
            return self._known.get(key) or next((one for one in self.all() if one.key == key), None)
        try:
            return self._sample(date(*map(int, found.groups())))
        except ValueError:
            return None

    def add(self, content: bytes, filename: str = "", at: datetime | None = None) -> SimulatedArrival:
        """Fa arrivare un file, adesso o quando si vuole."""
        key = ARRIVAL_MARK + self._network.ids.text()[len(TEXT_MARK):]
        content, at = bytes(content), at or self._network.now()
        name = self._named(key, content, at)
        self._known[key] = SimulatedArrival(name, content, filename or f"{name}.xml", at)
        return self._known[key]

    # ── le fatture d'esempio ──────────────────────────────────────────
    def _sample(self, day: date) -> SimulatedArrival | None:
        """La fattura d'esempio di quel giorno; ``None`` se non ne è arrivata una."""
        if not self._settings.samples or day.weekday() >= 5:
            return None
        key = f"{ARRIVAL_MARK}{day:%Y%m%d}"
        if key not in self._known:
            at = european_time(datetime.combine(day, _AT), _WINTER.get(self._country, 1))
            if at > self._network.now():
                return None
            content, filename = self._written(day)
            name = self._named(key, content, at)
            self._known[key] = SimulatedArrival(name, content, filename, at.astimezone(UTC))
        return self._known[key]

    @cached_property
    def _country(self) -> str:
        """Il paese di chi riceve: quello della sua partita IVA, o del fornitore."""
        prefix = self._settings.company_id[:2].upper()
        served = self._settings.preset.countries if self._settings.preset else ()
        return next((code for code in (prefix, *served) if code in supported_countries()), "IT")

    @cached_property
    def _buyer(self) -> Party:
        """L'azienda di chi prova, se ha detto chi è."""
        country, tax_id = self._country, self._settings.company_id
        company = example_company("Cliente d'esempio", country)
        return replace(company, vat_number=tax_id) if tax_id and validate_tax_id(country, tax_id) else company

    def _written(self, day: date) -> tuple[bytes, str]:
        """Il file di quel giorno. Lo stesso giorno dà sempre lo stesso file."""
        seller = example_company("Fornitore d'esempio", self._country, nth=1)
        model = specimen_invoice(seller, buyer=self._buyer, number=f"{day:%m%d}/{day:%Y}", on=day)
        line = LineItem("Merce d'esempio", Decimal(1 + day.day % 5), Decimal(40 + 3 * day.month + day.day),
                        model.lines[0].vat_rate, unit_of_measure="PZ")
        invoice = replace(model, lines=[line], payments=[
            Payment(due_date=day + timedelta(days=30), account=_ACCOUNT)])
        preset = self._settings.preset
        if preset is None or preset.key not in PROVIDER_PRESETS:
            standard = renderer_for_country(self._country).standard
            rendered = renderer_for_country(self._country, **self._dated(standard, day)).render(invoice)
        else:
            rendered = renderer_for_provider(preset.key, invoice, **self._dated(preset.renderer, day)).render(invoice)
        return rendered.content, rendered.filename

    @staticmethod
    def _dated(renderer: str, day: date) -> dict[str, Any]:
        """Le opzioni che fissano ciò che il renderer prenderebbe da adesso."""
        if renderer == "fatturapa":
            return {"transmission_date": day, "progressivo_invio": day.toordinal()}
        if renderer == "ksef":
            return {"details": KsefDetails(created_at=datetime.combine(day, _AT, UTC))}
        return {}
