"""Avalara E-Invoicing and Live Reporting: la UBL parte com'è, e Avalara la converte per il paese.

Invio, ricezione e avvisi sono le chiamate del preset. Qui c'è ciò che ha una forma sua:

* il formato del documento per chi riceve si sceglie con ``extra["output_data_format"]`` e, se serve,
  ``extra["output_data_format_version"]``: in Francia ci vuole. Gli obblighi di un paese, coi formati di ognuno,
  li dà :meth:`AvalaraTransport.mandates`;
* un invio ripetuto mentre il primo è ancora in lavorazione riceve un 409, che non è un rifiuto;
* la risposta di chi compra può stare accanto allo stato (``businessStatus``), e l'identificativo di
  SdI sta fra gli eventi;
* i file scritti da Avalara e dall'autorità si chiedono uno alla volta, ognuno col suo tipo.

Le pagine, lette il 2026-12-26: https://developer.avalara.com/products/e-invoicing/api/ (1.6) e, in
https://developer.avalara.com/products/e-invoicing/integration-guides/elr/, enf3558404166902,
getmandates_1, pse9014344707594, rkz5197923133334 e xzy0852591847769.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace
from typing import Any
from urllib.parse import quote, urlencode

from ..._notice import notice
from ...enums import NotificationType
from ...errors import DocumentRejected, OutcomeUnknown, ProviderError
from ...formats.base import RenderedDocument
from ...lifecycle import Notification
from ...models import Invoice
from ...naming import safe_filename
from .._fields import identifier, merged, read_path
from .._http import require_api
from .._hub_inbound import _suffix
from .._legacy import is_legacy
from ..base import STATUS_DELIVERED, STATUS_REJECTED, SubmissionResult, TransportConfig, TransportStatus
from ..generic_hub import GenericHubTransport
from ..inbound import Evidence
from ..presets.facts import EvidenceShape
from ._replies import file_bytes, require_identifier

__all__ = ["AvalaraTransport"]

#: Le opzioni di ``extra`` che scelgono il documento per chi riceve → il campo dei metadati che scrivono.
_OUTPUT = {"output_data_format": "outputDataFormat", "output_data_format_version": "outputDataFormatVersion"}
#: Dove quel formato va scelto. La specifica nomina solo la Francia.
_MUST_CHOOSE = "FR"
_MANDATES = "/mandates"
#: Lo stato con l'elenco dei file, che senza ``$include`` non c'è: la chiamata della scheda.
_FILES = "/documents/{id}/status?$include=availableMediaTypes,errorAnalysis"
#: «A payload supplied by the caller»: ciò che è partito da qui.
_SUPPLIED = "INPUT"
#: Un tipo di file che può andare in ``Accept``: caratteri ASCII, su una riga.
_MEDIA_TYPE = re.compile(r"[!-~]+/[ -~]+")
#: I formati che la guida nomina oltre a XML, PDF e ZIP, riconosciuti dal contenuto. Una pagina può essere un file.
_SUFFIXES = {"application/json": ".json", "image/png": ".png", "text/html": ".html"}
#: Le risposte di chi compra: «Approved by buyer(C4)», «Payment transmitted to Seller fully from Buyer».
_BY_BUYER = frozenset({"Approved", "Fully Paid"})
#: Come un evento chiama l'identificativo dato da SdI (``responseKey``).
_SDI_KEY = "IdentificativoSdI"


class AvalaraTransport(GenericHubTransport):
    """L'API E-Invoicing di Avalara, con la risposta di chi compra e i file scritti lungo la strada."""

    def __init__(self, config: TransportConfig):
        super().__init__(_completed(config))

    async def mandates(self, country: str = "") -> list[dict[str, Any]]:
        """Gli obblighi che Avalara serve, come li descrive; con ``country`` (``"FR"``) quelli di un paese.

        Di ognuno ``countryMandate`` è il valore di ``country_mandate``. ``outputDataFormats`` elenca i formati fra
        cui scegliere ``output_data_format``: è vuoto dove la scelta non serve. ``supportedDocumentStatuses`` spiega
        le parole dello stato.

        :raises ProviderError: la risposta non porta l'elenco, o non lo porta tutto.
        """
        chosen = {"$filter": f"countryCode eq {country.upper()}"} if country else {}
        found: list[dict[str, Any]] = []
        while True:
            query = urlencode({**chosen, **({"$skip": len(found)} if found else {})}, quote_via=quote)
            told = require_api(self.name, await self._call("GET", f"{_MANDATES}?{query}" if query else _MANDATES))
            listed = told.get("value")
            if not isinstance(listed, list):
                raise ProviderError(f"{self.name}: la risposta non porta l'elenco degli obblighi.", raw=told)
            fresh = [one for one in listed if isinstance(one, dict) and one not in found]
            found += fresh
            if not told.get("@nextLink"):
                return found
            if not fresh:
                raise ProviderError(f"{self.name}: l'elenco degli obblighi si ripete, e il resto non arriva.", raw=told)

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Manda la UBL.

        :raises OutcomeUnknown: la risposta non porta l'``id``, o lo stesso documento è già in lavorazione
            («A previous submission with the same Idempotency-Key is still being processed»).
        """
        invoice.validate()
        self._late.tell()
        self._warn_without_format()
        try:
            result = await super().transmit(rendered, invoice)
        except DocumentRejected as exc:
            if exc.raw.get("status_code") != 409:
                raise
            raise OutcomeUnknown(f"{self.name}: lo stesso documento è già in lavorazione. Rimandarlo fra poco non ne "
                                 "crea un secondo, e ridà l'identificativo del primo.", raw=exc.raw) from exc
        return require_identifier(result, legacy=self._gate.legacy)

    def _warn_without_format(self) -> None:
        metadata = self._added_fields("invoice").get("metadata")
        told = metadata if isinstance(metadata, dict) else {}
        if str(told.get("countryCode")).upper() == _MUST_CHOOSE and not told.get("outputDataFormat"):
            notice(f"{self.name}: in Francia va scelto anche il formato del documento per chi riceve, con "
                   "extra['output_data_format']. Quelli ammessi sono in outputDataFormats, obbligo per obbligo: li dà "
                   "mandates('FR').")

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """Lo stato. A destinazione raggiunta conta la risposta di chi compra, quando Avalara la dà; un rifiuto
        vale da chiunque venga. Il messaggio porta tutti gli eventi, e se non ce ne sono l'analisi automatica di un
        errore: per intero sta in ``raw["errorAnalysis"]``."""
        told = await super().fetch_status(provider_id)
        answer = str(told.raw.get("businessStatus") or "")
        meaning = self._normalize(answer)
        if told.status == STATUS_DELIVERED and (answer in _BY_BUYER or meaning == STATUS_REJECTED):
            told = replace(told, status=meaning or told.status, sdi_status=answer)
        return replace(told, sdi_id=told.sdi_id or _given_by_sdi(told.raw),
                       message=told.message or identifier(read_path(told.raw, "errorAnalysis.summary")))

    def parse_notification(self, payload: dict) -> Notification | None:
        """L'esito di un documento mandato. Un rifiuto dopo «Complete» è di chi compra: la fattura c'è."""
        told = super().parse_notification(payload)
        answer = str(read_path(payload, "items.0.message.businessStatus") or "")
        if told is None or told.type != NotificationType.DELIVERED or self._normalize(answer) != STATUS_REJECTED:
            return told
        return replace(told, type=NotificationType.CUSTOMER_OUTCOME, positive=False)

    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """I file che Avalara e l'autorità hanno scritto di un documento, mandato o ricevuto: l'XML del paese, il
        PDF, le ricevute. La guida chiede di conservarli tutti. ``raw`` dice il tipo di ognuno. Ciò che è partito
        da qui non c'è; vuoto finché non c'è altro."""
        shape = self._required("evidence", EvidenceShape, "evidence")
        told = require_api(self.name, await self._call("GET", self._path("", _FILES, id=provider_id)))
        return [await self._file_kept(shape, provider_id, nth, kind)
                for nth, kind in enumerate(self._written_types(told), 1)]

    def _written_types(self, told: dict[str, Any]) -> list[str]:
        """I tipi dei file scritti dopo l'invio.

        :raises ProviderError: l'elenco manca, o nomina un tipo che non si legge.
        """
        listed = told.get("availableMediaTypes")
        kinds = [(str(read_path(one, "mediaType")), read_path(one, "context")) for one in (
            listed if isinstance(listed, list) else [None])]
        if not all(_MEDIA_TYPE.fullmatch(kind) for kind, _context in kinds):
            raise ProviderError(f"{self.name}: la risposta non porta l'elenco dei file, o non si legge.", raw=told)
        return list(dict.fromkeys(kind for kind, context in kinds if context != _SUPPLIED))

    async def _file_kept(self, shape: EvidenceShape, provider_id: str, nth: int, media_type: str) -> Evidence:
        """Il file di un tipo. Il nome lo mette il pacchetto: Avalara non ne pubblica uno."""
        answer = await self._file(self._at(shape.path, provider_id), "", media_type)
        suffix = _SUFFIXES.get(media_type.partition(";")[0].strip().lower(), "")
        content = file_bytes(self.name, answer, suffix)
        return Evidence(self.name, provider_id, shape.kind, content, raw={"mediaType": media_type},
                        filename=safe_filename(provider_id, str(nth), suffix=suffix or _suffix(content)))


def _completed(config: TransportConfig) -> TransportConfig:
    """La configurazione col formato scelto fra i metadati. Avalara li vuole tutti: quelli che chi chiama non dà in
    ``extra_fields`` restano quelli della scheda. Nella forma della 0.12 ciò che ha scritto viaggia com'è."""
    from ..presets import PROVIDER_PRESETS

    extra = config.extra or {}
    chosen = {field: str(extra[option]) for option, field in _OUTPUT.items() if extra.get(option)}
    given = extra.get("extra_fields")
    if not chosen and (not given or is_legacy(config)):
        return config
    fields = merged(PROVIDER_PRESETS["avalara"].extra["extra_fields"], {"metadata": chosen})
    return replace(config, extra={
        **extra, "extra_fields": merged(fields, given if isinstance(given, Mapping) else {})})


def _given_by_sdi(answer: dict[str, Any]) -> str | None:
    """L'identificativo di SdI: la coppia ``responseKey`` e ``responseValue`` di un evento."""
    events = answer.get("events")
    given = (identifier(one.get("responseValue")) for one in (events if isinstance(events, list) else [])
             if isinstance(one, dict) and one.get("responseKey") == _SDI_KEY)
    return next(filter(None, given), None)
