"""DATEV: la piattaforma delle fatture elettroniche, con la TRAFFIQX® Invoice API.

Il contratto sta sotto https://developer.datev.de/de/product-detail/traffiqx-invoice/1.0.0/, letto il
2026-12-26: ``reference`` (``traffiqx:invoice`` 1.0.2) per le chiamate, le pagine di ``documentation`` per il
resto (``interface-requirements``, ``versand-von-eminusrechnungen``, ``sandbox-details``, ``fehlerhandling``).

* Un PDF ZUGFeRD parte da solo; col profilo Extended DATEV non lo spedisce, gli altri provider TRAFFIQX sì.
  Una UBL o una CII vuole accanto la sua copia leggibile, un PDF/A-3 senza allegati: la scrive
  ``extra["view_pdf"]``.
* La fattura che arriva al cliente la scrive DATEV, nel formato che il cliente preferisce. È quella da
  conservare, e si scarica solo dopo lo stato «sent», in un archivio ZIP. Un 202 vuol dire che non è pronto.
* L'elenco degli invii non porta il numero della fattura. Sta nei metadati, che DATEV lascia chiedere solo
  dopo «sent».
"""
from __future__ import annotations

import inspect
import re
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

from ...errors import ProviderConfigError, ProviderError, ValidationError
from ...formats.base import RenderedDocument
from ...models import Invoice
from ...parsing import detect_standard
from .._document import document_in
from .._fields import identifier, read_path
from .._http import json_answer, json_bytes, require_api, require_list, require_receipt
from .._hub_inbound import _file_answer, moment, on_day
from ..base import STATUS_UNKNOWN, Recovery, SubmissionResult, TransportConfig, TransportStatus
from ..environment import Environment
from ..generic_hub import GenericHubTransport, require_identifier
from ..inbound import Evidence, ReceivedDocument, invoices_in

__all__ = ["DatevTransport"]

_CLIENT = "/traffiqx-clients/{company_id}"
_SENT, _DELETED = "sent", "deleted"
#: Ciò che uno stato non dice da sé.
_MEANS = {"userAction": "DATEV aspetta che una persona intervenga sulla sua piattaforma.",
          _DELETED: "La fattura è stata cancellata dalla piattaforma di DATEV."}
_FORMATS = ("XRechnung", "ZUGFeRD")
_PDF = b"%PDF"
_EXTENDED = re.compile(rb"#urn:(?:factur-x\.eu|zugferd\.de):\dp\d:extended\b")
_FILE_MAX, _VIEW_MAX = 104_857_600, 20 * 1024 * 1024
#: La copia leggibile di chi prova col simulatore e non ne ha una.
_SAMPLE_VIEW = _PDF + b"-1.7\n%%EOF\n"
#: Di quante fatture spedite si leggono i metadati per ritrovarne una.
_READ_MAX = 30
_ACCEPTED = 202


class DatevTransport(GenericHubTransport):
    """Il postino della DATEV E-Rechnungsplattform, per l'azienda (l'ID TRAFFIQX) di ``company_id``."""

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        with self._late:
            _check_options(self.config.extra)

    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        return await super()._send(method, path, token, {"explain": _said, **sent})

    # ── l'invio ────────────────────────────────────────────────────────
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Carica la fattura: DATEV la controlla e la spedisce, sulla rete o per posta elettronica.

        :raises ValidationError: il file non è una UBL, una CII o un PDF, o manca la sua copia leggibile.
        """
        invoice.validate()
        self._late.tell()
        if len(rendered.content) > _FILE_MAX:
            raise ValidationError("DATEV prende un file di 100 MB al massimo.")
        place, parts = await self._parts(rendered, invoice)
        answer = await self._call("POST", self._path("", f"{_CLIENT}/outbox/{place}"), files=parts)
        provider_id = require_receipt(self.name, answer, identifier(answer.get("document_id")))
        taken = self._submitted(rendered, provider_id, answer, "Fattura caricata sulla piattaforma di DATEV")
        return require_identifier(taken, legacy=self._gate.legacy)

    async def _parts(self, rendered: RenderedDocument, invoice: Invoice) -> tuple[str, dict[str, Any]]:
        """La chiamata per questo file e le parti del suo modulo."""
        name, content = rendered.filename, rendered.content
        wanted = self.config.extra.get("preferred_format")
        asked = {"delivery_params": (None, json_bytes({"preferred_format": wanted}), "application/json")}
        parts: dict[str, Any] = asked if wanted else {}
        if content.startswith(_PDF):
            self._require_zugferd(content)
            return "zugferd-data", {"data": (name, content, "application/pdf"), **parts}
        _require_en16931(content)
        view = (f"{name.rpartition('.')[0] or name}.pdf", await self._view(rendered, invoice), "application/pdf")
        return "structured-data", {"data": (name, content, "application/xml"), "view_component": view, **parts}

    def _require_zugferd(self, content: bytes) -> None:
        """:raises ValidationError: il PDF non porta una fattura, o qui il suo profilo non parte."""
        try:
            xml = invoices_in(content, "documento.pdf")[0][1]
        except ValidationError:
            raise ValidationError("Il PDF non porta la sua fattura in XML: DATEV prende un PDF ZUGFeRD.") from None
        own = self.preset is not None and _host(self.base) == _host(self.preset.base_url)
        if own and _EXTENDED.search(xml):
            raise ValidationError("La piattaforma di DATEV non spedisce il profilo Extended di ZUGFeRD: serve il "
                                  "profilo EN 16931.")

    async def _view(self, rendered: RenderedDocument, invoice: Invoice) -> bytes:
        """La copia leggibile, scritta dalla funzione di chi chiama."""
        write = self.config.extra.get("view_pdf")
        if write is None and self._gate.environment is Environment.SIMULATOR:
            return _SAMPLE_VIEW
        if write is None:
            raise ValidationError(
                "Accanto a una fattura in XML DATEV vuole la sua copia leggibile, un PDF/A-3 senza allegati. La dà "
                "extra['view_pdf'], una funzione che riceve la fattura e restituisce i byte. Un PDF ZUGFeRD parte "
                "da solo.")
        written = write(_invoice_of(rendered, invoice))
        view = await written if inspect.isawaitable(written) else written
        if not isinstance(view, bytes) or not view.startswith(_PDF):
            raise ValidationError("extra['view_pdf'] non ha restituito i byte di un PDF.")
        if len(view) > _VIEW_MAX:
            raise ValidationError("La copia leggibile supera i 20 MB che DATEV ammette.")
        return view

    # ── un invio dall'esito sconosciuto ────────────────────────────────
    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *, raw: dict | None = None) -> Recovery:
        """Cerca la fattura fra quelle spedite, per numero e data. Di quelle non ancora spedite DATEV non dice il
        numero: se ce n'è una, la risposta è «non si sa»."""
        invoice = _invoice_of(rendered, invoice)
        answer = await self._call("GET", self._path("", f"{_CLIENT}/outbox-documents"))
        listed = require_list(self.name, answer, "data", "document_id")
        # Prima quelle che nessuno ha ancora scaricato: le più recenti.
        sent = sorted((one for one in listed if one.get("status") == _SENT),
                      key=lambda one: one.get("downloaded") is True)
        for one in sent[:_READ_MAX]:
            provider_id = str(one.get("document_id"))
            told = await self._metadata("outbox", provider_id)
            if (told.get("invoice_number"), on_day(told.get("invoice_date"))) == (invoice.number, invoice.date):
                return Recovery.received(self._submitted(rendered, provider_id, {**one, "metadata": told},
                                                         "Trovata fra le fatture spedite da DATEV"))
        if len(sent) <= _READ_MAX and all(one.get("status") in (_SENT, _DELETED) for one in listed):
            return Recovery.not_received(f"{self.name}: la fattura non è fra quelle caricate. Si può ritrasmettere.")
        return Recovery.unknown(
            f"{self.name}: fra le fatture spedite che ho letto non c'è. Ce ne sono altre di cui DATEV non dice il "
            "numero, perché sono in lavorazione, o ferme, o troppe. Riprovare fra qualche minuto, o guardare sulla "
            "piattaforma prima di ritrasmettere.")

    # ── lo stato e i metadati ──────────────────────────────────────────
    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """Lo stato e, di una fattura spedita, il canale: lo sceglie DATEV, che chiede di mostrarlo al cliente. In
        ``raw["metadata"]`` ci sono anche l'indirizzo, il formato e l'istante."""
        found = await super().fetch_status(provider_id)
        word = found.sdi_status or ""
        if word != _SENT:
            return replace(found, message=_MEANS.get(word) or _reason(found.raw))
        try:
            told = await self._metadata("outbox", provider_id)
        except ProviderError:
            return found  # lo stato c'è già
        channel = str(read_path(told, "delivery_channel.name") or "")
        found = replace(found, raw={**found.raw, "metadata": told})
        if channel == "none":
            return replace(found, status=STATUS_UNKNOWN, message="DATEV la dà per spedita e non indica un canale "
                                                                 "(«none»): guardare sulla piattaforma.")
        return replace(found, message=f"Spedita da DATEV, canale {channel}") if channel else found

    async def _metadata(self, box: str, provider_id: str) -> dict[str, Any]:
        path = self._path("", f"{_CLIENT}/{box}-documents/{{id}}/metadata", id=provider_id)
        return require_api(self.name, await self._call("GET", path))

    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """L'archivio ZIP con la fattura com'è partita. DATEV vuole che prima si guardi lo stato, e che i file
        si estraggano per conservarli uno per uno."""
        state = require_api(self.name, await self._call("GET", self._path("status_path", "", id=provider_id)))
        return await super().fetch_evidence(provider_id) if self._words.status(state) == _SENT else []

    async def _file(self, path: str, field: str, accept: str) -> dict[str, Any]:
        """Un archivio. Un 202 porta lo stato al suo posto (``not_yet`` nella scheda)."""
        answer = await self._call("GET", path, read=_archive_answer, headers={"Accept": accept})
        if answer.pop("_status") == _ACCEPTED:
            raise ProviderError(f"{self.name}: l'archivio non è ancora pronto.", raw={"status_code": _ACCEPTED})
        return answer

    # ── ciò che arriva ─────────────────────────────────────────────────
    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        """L'archivio con la fattura e i suoi allegati, e i metadati in ``raw``. Se ``en_16931_compliant`` è falso
        DATEV chiede di avvisare chi la riceve."""
        told = await self._metadata("inbox", provider_id)
        document = await super().fetch_received(provider_id)
        return replace(document, received_at=moment(told.get("date_of_receipt")),
                       number=identifier(told.get("invoice_number")), sender=identifier(told.get("seller_name")),
                       issued_on=on_day(told.get("invoice_date")), raw=told)


def _check_options(extra: dict[str, Any]) -> None:
    """:raises ProviderConfigError: un'opzione che DATEV non prenderebbe."""
    name, wanted = str(extra.get("app_name") or ""), extra.get("preferred_format")
    if not name.isascii() or len(name) > 128:
        raise ProviderConfigError("extra['app_name'] viaggia in un'intestazione: 128 caratteri al massimo, senza "
                                  "accenti né dieresi.")
    if wanted not in (None, "", *_FORMATS):
        raise ProviderConfigError(f"extra['preferred_format']: {' o '.join(_FORMATS)}")


def _host(address: str | None) -> str | None:
    return urlsplit(address or "").hostname


def _require_en16931(content: bytes) -> None:
    """:raises ValidationError: il file non è una UBL né una CII."""
    try:
        standard = detect_standard(content)
    except ValidationError:
        standard = ""
    if standard not in ("ubl", "cii"):
        raise ValidationError("DATEV prende una fattura UBL o CII, o un PDF ZUGFeRD, e questo file è altro.")


def _invoice_of(rendered: RenderedDocument, invoice: Any) -> Invoice:
    """La fattura, anche per chi porta solo il file e il file è un PDF."""
    if not isinstance(invoice, Invoice) and rendered.content.startswith(_PDF):
        rendered = replace(rendered, content=invoices_in(rendered.content, rendered.filename)[0][1])
    return document_in(rendered, invoice)


def _archive_answer(resp: Any) -> dict[str, Any]:
    return {**_file_answer(resp), "_status": resp.status_code}


def _reason(answer: dict[str, Any]) -> str | None:
    """Il motivo di uno stato «error»: il codice e che cosa dice."""
    return ": ".join(str(answer[name]) for name in ("error_code", "error_details") if answer.get(name)) or None


def _said(resp: Any) -> str:
    """Il motivo di un rifiuto: il codice di DATEV, che cosa dice e la pagina che lo spiega."""
    told = json_answer(resp) or {}
    said = " ".join(str(told[name]) for name in ("title", "detail", "instance") if told.get(name))
    if said and resp.status_code == 409:
        said += ". Che cosa voglia dire un 409 DATEV non lo scrive: prima di ritrasmettere, recover."
    return said
