"""Ciò che arriva a Fatture in Cloud: le fatture registrate e quelle da registrare.

Dalla specifica pubblica (https://github.com/fattureincloud/openapi-fattureincloud, 2.1.8) e
dalle guide https://developers.fattureincloud.it/docs/guides/pending-documents/ e
https://developers.fattureincloud.it/docs/webhooks/notification-types/, lette il 26/12/2026:

* una fattura ricevuta sta in uno di due posti: fra le «Da registrare»
  (``GET /c/{id}/received_documents/pending``) finché una persona non la registra nel pannello,
  poi fra i documenti ricevuti (``GET /c/{id}/received_documents``, un tipo per chiamata). Con
  la registrazione automatica passa subito fra i secondi. Dall'API non si registra;
* il file è in ``attachment_url``, un indirizzo che vale sette giorni
  (https://developers.fattureincloud.it/blog/url-expiration/). Ogni lettura ne dà uno nuovo;
* la data di ricezione è ``ei_reception_date``, che c'è solo nella forma ``fic_view``.

**La stessa fattura cambia identificativo** quando è registrata: prima è ``pending/{id}``, poi
``{id}``. Chi legge le due sezioni la riconosce da chi l'ha emessa, dal numero e dalla data.

Le richieste sono 300 ogni cinque minuti e 1.000 all'ora
(https://developers.fattureincloud.it/docs/basics/limits-and-quotas/), e un file ne prende una o
due. ``received`` aspetta che passi il primo limite; al secondo si ferma con
:class:`~einvoice.errors.RateLimited`. Chi legge un anno intero parte dall'elenco e scarica solo
le fatture che non ha ancora.

Non è pubblicato: se il file di una fattura elettronica è quello di SdI, com'è arrivato; che
altro porta la forma ``fic_view``; con che fuso sono scritte le date, qui lette come ora
italiana. Le ricevute di SdI non si scaricano: l'API ne dà solo lo stato e il motivo.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, ClassVar, Unpack
from urllib.parse import quote, urlsplit

from .._clock import start_of
from ..errors import CredentialsRejected, ProviderConfigError, ProviderError
from ..naming import safe_filename, storable_name
from ._address import is_loopback
from ._fields import identifier, read_path
from ._http import RequestOptions, request, require_list
from ._hub_inbound import _name_in, _suffix, document_bytes, moment, on_day
from ._paced_reading import PacedReading
from .inbound import ReceivedDocument, ReceivedPage

__all__ = ["FicInbox"]

_LARGEST_PAGE = 100
#: Come comincia l'identificativo di una fattura da registrare, e il nome della sua sezione.
_PENDING = "pending/"
#: Le sezioni che si leggono, nell'ordine: una fattura registrata fra una lettura e l'altra
#: compare due volte, invece di mancare.
_SECTIONS = ("pending/agyo", "expense", "passive_credit_note")
#: Tutte quelle che possono portare una fattura elettronica.
_KNOWN = (*_SECTIONS, "self_invoice", "pending/mail", "pending/browser")
#: Gli eventi che annunciano una fattura, e dove la si trova.
_EVENTS = {
    "it.fattureincloud.webhooks.received_documents.e_invoices.receive": _PENDING,
    "it.fattureincloud.webhooks.received_documents.create": ""}
#: Gli attributi di una notifica (CloudEvents 1.0) e il suo contenuto.
_ATTRIBUTES = ("id", "source", "specversion", "type", "subject", "time", "datacontenttype", "data")
#: Aprono il file a chiunque li abbia: fra i dati grezzi non restano.
_LINKS = ("attachment_url", "attachment_preview_url")
#: Quanto può sbagliare un'ora senza fuso, se non è italiana.
_ZONE_DOUBT = timedelta(hours=2)


@dataclass(frozen=True)
class _Place:
    """A che punto è l'elenco: la sezione, la pagina, quante voci ha, da quando."""

    section: str
    page: int
    size: int
    start: datetime | None

    def __str__(self) -> str:
        return f"{self.section}~{self.page}~{self.size}~{self.start.isoformat() if self.start else ''}"

    @classmethod
    def read(cls, mark: str) -> _Place:
        """:raises ValueError: non è il ``next`` di una pagina di Fatture in Cloud."""
        try:
            section, page, size, start = mark.split("~")
            found = cls(section, int(page), int(size), datetime.fromisoformat(start) if start else None)
        except ValueError:
            found = None
        if found is None or found.section not in _KNOWN or found.page < 1 or not 1 <= found.size <= _LARGEST_PAGE:
            raise ValueError(f"Fatture in Cloud: after non è il next di una pagina: {mark!r}")
        return found


def _without_links(fields: Mapping[str, Any]) -> dict[str, Any]:
    return {name: value for name, value in fields.items() if name not in _LINKS}


def _has_more(answer: dict[str, Any], page: int) -> bool:
    """Dopo ``page`` c'è un'altra pagina."""
    last = answer.get("last_page")
    return last > page if isinstance(last, int) else bool(answer.get("next_page_url"))


def _without_address(exc: ProviderError) -> ProviderError:
    """Lo stesso errore senza l'indirizzo del file, che lo apre a chi lo legge. Un rifiuto
    riguarda quell'indirizzo, e il token resta buono."""
    code = exc.raw.get("status_code")
    kind = ProviderError if isinstance(exc, CredentialsRejected) else type(exc)
    why = f"HTTP {code}" if code else "nessuna risposta"
    return kind(f"Fatture in Cloud: il file del documento ricevuto non si scarica ({why}). La stessa chiamata "
                "chiede un indirizzo nuovo.", raw={"status_code": code} if code else {}, retry_after=exc.retry_after)


class FicInbox(PacedReading):
    """La parte di :class:`~.fattureincloud.FattureInCloudTransport` che riceve.

    ``extra["received_sections"]`` cambia le sezioni che si leggono. Di suo sono
    ``pending/agyo`` (le fatture elettroniche da registrare), ``expense`` e
    ``passive_credit_note``; si possono chiedere anche ``self_invoice``, ``pending/mail`` e
    ``pending/browser``.
    """

    #: Le 300 richieste ogni cinque minuti.
    _longest_wait: ClassVar[float] = 300.0

    # Le chiamate sono del resto del trasporto.
    async def _json(self, method: str, url: str, **options: Unpack[RequestOptions]) -> dict[str, Any]:
        raise NotImplementedError  # pragma: no cover

    def _url(self, path: str) -> str:
        raise NotImplementedError  # pragma: no cover

    # ── l'elenco ───────────────────────────────────────────────────────
    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Le fatture elettroniche ricevute, una sezione dopo l'altra. Una pagina può essere
        vuota e averne un'altra dopo: conta ``next``.

        ``since`` guarda quando il documento è entrato nella sezione (``created_at``): una
        fattura di un mese fa registrata oggi c'è. Le spese scritte a mano non ci sono.
        """
        sections = self._sections()
        place = _Place.read(after) if after else _Place(
            sections[0], 1, max(1, min(limit, _LARGEST_PAGE)), start_of(since) if since is not None else None)
        if place.section not in sections:
            raise ValueError(f"Fatture in Cloud: la sezione {place.section} non è fra quelle da leggere")
        pending = place.section.startswith(_PENDING)
        answer = await self._section(place, pending)
        rows = require_list("Fatture in Cloud", answer, "data", "id")
        if pending:
            found = [entry for entry in (self._described(row, pending=True) for row in rows)
                     if place.start is None or entry.received_at is None
                     or entry.received_at >= place.start - _ZONE_DOUBT]
        else:
            found = [self._described(row, pending=False) for row in rows if row.get("e_invoice")]
        following = self._following(place, sections, more=_has_more(answer, place.page))
        return ReceivedPage(self.name, found, next=str(following) if following else None)

    def _sections(self) -> tuple[str, ...]:
        """:raises ProviderConfigError: ``extra["received_sections"]`` ne nomina una che non c'è."""
        chosen = self.config.extra.get("received_sections") or _SECTIONS
        sections = (chosen,) if isinstance(chosen, str) else tuple(chosen)
        unknown = [section for section in sections if section not in _KNOWN]
        if unknown:
            raise ProviderConfigError(f"Fatture in Cloud: extra['received_sections'] non conosce {unknown[0]!r}. "
                                      f"Ci sono {', '.join(_KNOWN)}.")
        return sections

    async def _section(self, place: _Place, pending: bool) -> dict[str, Any]:
        """Una pagina di una sezione. Dei documenti da registrare non sono documentati né i
        filtri né l'ordine."""
        query: dict[str, Any] = {"type": place.section.removeprefix(_PENDING), "page": place.page,
                                 "per_page": place.size}
        if pending:
            return await self._json("GET", self._url("/received_documents/pending"),
                                    params={**query, "fieldset": "detailed"})
        query["sort"] = "id"
        if place.start:
            query["q"] = f"created_at >= '{place.start:%Y-%m-%d %H:%M:%S}'"
        return await self._complete("/received_documents", query, "e_invoice")

    async def _complete(self, path: str, query: dict[str, Any], needed: str) -> dict[str, Any]:
        """La risposta nella forma ``fic_view``, la sola con la data di ricezione. Che cos'altro
        porti non è pubblicato: se manca ``needed``, il resto viene da ``detailed``."""
        answer = await self._json("GET", self._url(path), params={**query, "fieldset": "fic_view"})
        data = answer.get("data")
        rows = data if isinstance(data, list) else [data]
        if all(not isinstance(row, dict) or needed in row for row in rows):
            return answer
        told = (await self._json("GET", self._url(path), params={**query, "fieldset": "detailed"})).get("data")
        more = {row.get("id"): row for row in (told if isinstance(told, list) else [told]) if isinstance(row, dict)}
        filled = [{**more.get(row.get("id"), {}), **row} if isinstance(row, dict) else row for row in rows]
        return {**answer, "data": filled if isinstance(data, list) else filled[0]}

    @staticmethod
    def _following(place: _Place, sections: tuple[str, ...], *, more: bool) -> _Place | None:
        """La pagina seguente, o la prima della sezione dopo."""
        if more:
            return replace(place, page=place.page + 1)
        position = sections.index(place.section) + 1
        return replace(place, section=sections[position], page=1) if position < len(sections) else None

    def _described(self, fields: dict[str, Any], *, pending: bool) -> ReceivedDocument:
        number = identifier(fields.get("id"))
        if number is None:
            raise ProviderError("Fatture in Cloud: un documento ricevuto è senza identificativo.",
                                raw=_without_links(fields))
        known = (identifier(read_path(fields, path)) for path in (
            "entity.vat_number", "entity.tax_code", "entity.name", "supplier_name"))
        name = identifier(fields.get("filename"))
        return ReceivedDocument(
            self.name, f"{_PENDING}{number}" if pending else number, filename=storable_name(name) if name else "",
            received_at=moment(fields.get("created_at" if pending else "ei_reception_date"), utc_offset=1),
            sender=next((sender for sender in known if sender), None),
            number=identifier(fields.get("invoice_number")),
            # «emssion_date» è scritto così nella specifica.
            issued_on=on_day(fields.get("emssion_date") or fields.get("date")), raw=_without_links(fields))

    # ── il file ────────────────────────────────────────────────────────
    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        """Un documento ricevuto col file che Fatture in Cloud gli allega. ``raw["e_invoice"]``
        dice se è una fattura elettronica: di una spesa scritta a mano il file può essere una
        foto o un PDF."""
        pending = provider_id.startswith(_PENDING)
        number = quote(provider_id.removeprefix(_PENDING), safe="")
        answer = await (self._still_pending(number) if pending
                        else self._complete(f"/received_documents/{number}", {}, "attachment_url"))
        fields = answer.get("data")
        if not isinstance(fields, dict):
            raise ProviderError("Fatture in Cloud: la risposta non porta il documento ricevuto.", raw=answer)
        document = self._described(fields, pending=pending)
        content, name = await self._attached(fields)
        return replace(document, content=content, filename=document.filename or storable_name(
            name or safe_filename(number, suffix=_suffix(content))))

    async def _still_pending(self, number: str) -> dict[str, Any]:
        try:
            return await self._json("GET", self._url(f"/received_documents/pending/{number}"),
                                    params={"fieldset": "detailed"})
        except ProviderError as exc:
            if exc.raw.get("status_code") != 404:
                raise
            raise ProviderError(f"{exc}. Se nel frattempo la fattura è stata registrata, è fra i documenti ricevuti "
                                "con un altro identificativo: rileggere l'elenco.", raw=exc.raw) from None

    async def _attached(self, fields: dict[str, Any]) -> tuple[bytes, str]:
        """Il file e il suo nome. Il token non parte: l'indirizzo è di un altro servizio, e chi
        lo ha apre il file. I parametri restano come sono scritti: una firma li copre."""
        address = urlsplit(str(fields.get("attachment_url") or ""))
        origin = f"{address.scheme}://{address.netloc}"
        if not address.netloc or (address.scheme != "https" and not is_loopback(origin)):
            raise ProviderError("Fatture in Cloud: il documento ricevuto non ha un file da scaricare.",
                                raw=_without_links(fields))
        # In prova si va solo a un indirizzo dichiarato, e questo lo dichiara Fatture in Cloud.
        origin = str(self.route(origin, field="attachment", declared=True)).rstrip("/")
        query = f"?{address.query}" if address.query else ""
        try:
            response = await request("GET", f"{origin}{address.path}{query}", wire=self.wire,
                                     timeout=self.config.timeout)
        except ProviderError as exc:
            raise _without_address(exc) from None
        content = document_bytes(response.content)
        if content is None:
            raise ProviderError("Fatture in Cloud: il file del documento ricevuto non è una fattura, un PDF o un "
                                "archivio.", raw=_without_links(fields))
        last = address.path.rpartition("/")[2]
        return content, _name_in(response.headers) or (last if "." in last else "")

    # ── le notifiche ───────────────────────────────────────────────────
    def parse_received(self, payload: dict) -> ReceivedDocument | None:
        """Il documento che una notifica annuncia; il primo, se sono più d'uno
        (:meth:`parse_received_all`)."""
        return next(iter(self.parse_received_all(payload)), None)

    def parse_received_all(self, payload: dict) -> list[ReceivedDocument]:
        """I documenti che una notifica annuncia, di solito uno: ``e_invoices.receive`` dice che
        c'è una fattura da registrare, ``received_documents.create`` che un documento è stato
        registrato, anche a mano.

        ``payload`` è il corpo della notifica. Nel modo «binary» il tipo e l'ora sono nelle
        intestazioni ``ce-…``, e si passano insieme al corpo: ``{**headers, **body}``. In ``raw``
        restano solo gli attributi della notifica.
        """
        named = {str(name).lower().removeprefix("ce-"): value for name, value in payload.items()}
        told = {name: named[name] for name in _ATTRIBUTES if name in named}
        where = _EVENTS.get(str(told.get("type")))
        ids = read_path(told, "data.ids")
        if where is None or not isinstance(ids, list):
            return []
        # Quando arriva la fattura lo dice solo il primo evento: l'altro dice quando è registrata.
        arrived = moment(told.get("time")) if where == _PENDING else None
        return [ReceivedDocument(self.name, f"{where}{number}", received_at=arrived, raw=told,
                                 environment=self._stamp())
                for number in map(identifier, ids) if number]
