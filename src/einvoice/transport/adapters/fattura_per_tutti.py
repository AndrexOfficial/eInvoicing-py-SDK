"""Fattura per tutti: la FatturaPA intera, con chiave e password dentro l'indirizzo.

Il contratto è la «Documentazione API di fatturapertutti V1.3.20»
(https://fatturapertutti.it/Portals/1/Demo%20api%20fxt%20V1_3_21.html), letta il 2026-12-26
insieme a https://fatturapertutti.it/supporto/le-api-di-fatturapertutti. Che cosa la separa da un
hub:

* «I parametri apiKey e password sono sempre richiesti nel path di tutte le chiamate»: qui il
  percorso porta quelle due parole, e i valori li mette :mod:`._keyed_path`;
* ogni risposta ha un ``errorCode``: 0 è un sì, il resto è un errore;
* l'invio non dà un identificativo. Lo stato si chiede con la data e il numero della fattura, e
  l'identificativo di un documento inviato è fatto di quelli: ``2026-12-26/7/A``;
* le fatture ricevute si elencano e si scaricano con la stessa chiamata, che non segna niente come
  letto;
* il file consegnato lo «interpreta, converte, controlla» prima di mandarlo a SdI: quello che ha
  tenuto lui lo dà :meth:`FatturaPerTuttiTransport.fetch_evidence`.

La pagina non descrive la risposta all'invio. Una senza ``errorCode`` vale come un esito
sconosciuto. Non dice nemmeno il fuso delle sue ore, che qui sono ore italiane.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from functools import partial
from typing import Any
from urllib.parse import quote, unquote

from ..._clock import european_clock, start_of
from ...errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
    ValidationError,
)
from ...formats.base import RenderedDocument
from ...models import Invoice
from ...naming import safe_filename, storable_name
from ...signer import is_p7m
from .._document import document_in
from .._fields import identifier
from .._http import redact, request_json
from .._hub_inbound import _suffix, document_bytes, moment, on_day
from ..base import STATUS_REJECTED, STATUS_UNKNOWN, Recovery, SubmissionResult, TransportConfig, TransportStatus
from ..generic_hub import GenericHubTransport
from ..inbound import Evidence, ReceivedDocument, ReceivedPage
from ..wire import Wire
from ._keyed_path import KeyedPathWire
from ._reading import read_again

__all__ = ["FatturaPerTuttiTransport"]

#: Processo 2, «convalida e approva»: «il documento viene automaticamente inviato allo SDI».
_UPLOAD = "/upload/apiKey/password/2"
_STATE = "/statodocumento/apiKey/password"
_LIST = "/listadocumenti/apiKey/password"
_DATA = "data:text/xml;base64,"
_MAX_FILE = 5 * 1024 * 1024
#: «Non verranno restituiti più di 5.000 documenti per richiesta.»
_MOST = 5000
#: Quanti documenti si chiedono per averne uno, un tentativo dopo l'altro: la chiamata non cerca per
#: identificativo, e l'istante in cui è stato creato può essere di più d'uno.
_AROUND = (10, 100, 1000)
#: Se l'ora del servizio fosse UTC, chiedere l'ora italiana ne perderebbe due.
_MARGIN = timedelta(hours=2)
_A_YEAR = timedelta(days=364)
_ITALY = 1
_NOTHING_FOUND = -28
#: Che cosa vuol dire un errore, oltre al testo. Il resto è un :class:`ProviderError`.
_KINDS: dict[int, type[ProviderError]] = {
    -1: RateLimited, -3: ProviderUnreachable, -5: CredentialsRejected, -6: CredentialsRejected,
    -7: CredentialsRejected, -9: CredentialsRejected, -31: ProviderUnreachable, -34: CredentialsRejected,
}
#: Gli errori che, in risposta a un invio, parlano del documento.
_ABOUT_THE_DOCUMENT = frozenset({-2, -15, -16})
#: «Sono consentiti un massimo di 100 accessi al minuto.»
_ONE_MINUTE = 60.0


class FatturaPerTuttiTransport(GenericHubTransport):
    """L'API di Fattura per tutti: invio, stato e fatture ricevute."""

    @classmethod
    def simulator_credentials(cls, config: TransportConfig, preset: Any) -> dict[str, Any]:
        """Servono tutte e due anche a chi ne ha data una sola."""
        return {"api_key": "simulator", "password": "simulator"}

    def __init__(self, config: TransportConfig) -> None:
        super().__init__(config)
        with self._late:
            if not self.config.api_key or not self.config.password:
                raise ProviderConfigError(f"{self.name}: servono 'api_key' e 'password', quella indicata sul "
                                          "canale API del cedente.")

    # ── le chiamate ────────────────────────────────────────────────────
    @property
    def wire(self) -> Wire:
        return KeyedPathWire(self._gate, {"apiKey": self.config.api_key or "",
                                          "password": self.config.password or ""})

    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        """Senza ``Authorization``: chi chiama è scritto nel percorso."""
        headers = {name: value for name, value in self._access.headers(token).items()
                   if name.lower() != "authorization"}
        url, marked = self._gate.marked(f"{self.base}{path}", {**sent, "headers": headers})
        return await request_json(method, url, timeout=self.config.timeout, wire=self.wire, **marked)

    async def _asked(self, path: str, body: dict[str, Any], *, sends: bool = False) -> dict[str, Any]:
        """La risposta, se è un sì."""
        ask = partial(self._call, "POST", path, json=body, document=sends)
        answer = await (ask() if sends else read_again(ask))
        code = _code(answer)
        if code == 0:
            return answer
        if code is not None:
            raise self._refusal(code, answer, sends=sends)
        if sends:
            raise OutcomeUnknown(
                f"{self.name}: la risposta all'invio non porta errorCode, e non dice se il documento è stato "
                "preso. Verificare prima di ritrasmettere.", raw=answer)
        raise ProviderError(f"{self.name}: la risposta non è quella dell'API (manca errorCode). Controllare "
                            "l'indirizzo.", raw=answer)

    def _refusal(self, code: int, answer: dict[str, Any], *, sends: bool) -> ProviderError:
        """L'errore che la risposta racconta, col testo del fornitore."""
        said = redact(str(answer.get("errorMessage") or ""), self._keys())
        kind = DocumentRejected if sends and code in _ABOUT_THE_DOCUMENT else _KINDS.get(code, ProviderError)
        return kind(f"{self.name}: errore {code}: {said or 'senza descrizione'}", code=code,
                    raw={**answer, "errorMessage": said}, retry_after=_ONE_MINUTE if kind is RateLimited else None)

    def _keys(self) -> list[str]:
        return [value for value in (self.config.api_key, self.config.password) if value]

    async def check_access(self) -> bool:
        """Chiede l'ultima fattura inviata: che non ce ne siano va bene lo stesso."""
        await self._documents({"ciclo": "V", **_twelve_months(self._today()), "ordineDocumenti": 1,
                               "totaleDocumenti": 1, "fileXml": False})
        return True

    # ── l'invio e lo stato ─────────────────────────────────────────────
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Manda il file, che Fattura per tutti convalida, firma e trasmette a SdI.

        :raises ValidationError: il file è già firmato, o supera i 5 MB. Non è partito niente.
        """
        invoice.validate()
        self._late.tell()
        reference = _reference(document_in(rendered, invoice))
        if is_p7m(rendered.content):
            raise ValidationError(f"{self.name} firma da sé e vuole la FatturaPA in XML: qui il file è già dentro "
                                  "una busta di firma.")
        if len(rendered.content) > _MAX_FILE:
            raise ValidationError(f"{self.name} prende file fino a 5 MB, e questo ne pesa di più.")
        written = base64.b64encode(rendered.content).decode("ascii")
        answer = await self._asked(_UPLOAD, {"fileName": rendered.filename, "fileXml": _DATA + written}, sends=True)
        return self._submitted(rendered, reference, answer, f"XML caricato su {self.name}, che lo trasmette a SdI")

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """Lo stato della fattura con quella data e quel numero. Se ce n'è più d'una, dopo uno
        scarto, vale quella che si è mossa per ultima."""
        answer = await self._asked(_STATE, _named(self.name, provider_id))
        entry = self._words.latest(answer)
        word = self._words.status(entry)
        return TransportStatus(
            transport=self.name, provider_id=provider_id, status=self._normalize(word) or STATUS_UNKNOWN,
            sdi_id=self._words.sdi_id(entry), sdi_status=word or None, message=self._words.message(entry), raw=answer)

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """Chiede la fattura per data e numero. Rimandarla non ne crea una seconda: «Se si reinvia
        lo stesso documento verrà generato un errore»."""
        reference = _reference(document_in(rendered, invoice))
        try:
            answer = await self._asked(_STATE, _named(self.name, reference))
        except ProviderError as exc:
            if exc.code != _NOTHING_FOUND:
                raise
            return Recovery.not_received(f"{self.name}: nessun documento con questa data e questo numero. "
                                         "Si può ritrasmettere.")
        entry = self._words.latest(answer)
        if self._normalize(self._words.status(entry)) == STATUS_REJECTED:
            return Recovery.unknown(
                f"{self.name}: la fattura con questa data e questo numero è scartata, e può essere quella di un "
                "invio precedente. Se questa era arrivata, rimandarla dà un errore e non un doppione.",
                safe_to_resend=True)
        return Recovery.received(self._submitted(rendered, reference, entry, f"Trovata su {self.name}"))

    # ── ciò che arriva ─────────────────────────────────────────────────
    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Le fatture d'acquisto con una data degli ultimi dodici mesi, dalla prima registrata.

        ``since`` guarda quando Fattura per tutti le ha registrate. Una ha il file solo dopo
        :meth:`fetch_received`.
        """
        self._late.tell()
        mark = _Mark.read(self.name, after) if after else _Mark(
            _written(start_of(since) - _MARGIN) if since is not None else "")
        size = min(max(1, limit) + len(mark.given), _MOST)
        found = await self._documents({
            "ciclo": "A", **_twelve_months(self._today()), "ordineDocumenti": 0, "totaleDocumenti": size,
            "fileXml": False, **({"dataCreazione": mark.at} if mark.at else {})})
        fresh = [item for item in found if str(item.get("code")) not in mark.given]
        return ReceivedPage(self.name, [self._arrived(item) for item in fresh],
                            next=_Mark.after(found) if fresh and len(found) >= size else None,
                            message=self._reach(since))

    def _reach(self, since: date | datetime | None) -> str:
        """Fin dove arriva l'elenco, a chi chiede più indietro."""
        first = _twelve_months(self._today())["dataDal"][:10]
        if since is None or start_of(since).date().isoformat() >= first:
            return ""
        return (f"{self.name} dà un periodo di dodici mesi per volta: le fatture con una data prima del "
                f"{date.fromisoformat(first):%d/%m/%Y} qui non ci sono.")

    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        """La fattura col suo file. La chiamata non cerca per identificativo: si chiedono quelle
        registrate da quell'istante, e fra loro c'è."""
        self._late.tell()
        created, _, code = provider_id.partition("/")
        at = moment(created, utc_offset=_ITALY)
        if at is None or not code:
            raise ProviderError(f"{self.name}: l'identificativo di una fattura ricevuta è l'istante in cui è stata "
                                "registrata e il suo codice, uniti da «/»: questo è un altro.")
        found: dict[str, Any] | None = None
        for size in _AROUND:
            items = await self._documents({
                "ciclo": "A", **_twelve_months(at.date()), "ordineDocumenti": 0, "totaleDocumenti": size,
                "dataCreazione": _written(at - timedelta(seconds=1)), "fileXml": True, "base64": True})
            found = next((item for item in items if str(item.get("code")) == code), None)
            if found is not None or len(items) < size:
                break
        if found is None:
            raise ProviderError(f"{self.name}: questa fattura non è fra quelle ricevute.")
        document, content = self._arrived(found), self._file_in(found)
        return replace(document, content=content, filename=document.filename or safe_filename(
            code, suffix=_suffix(content), fallback="documento"))

    def _file_in(self, item: dict[str, Any]) -> bytes:
        """Il file di una voce chiesta con ``fileXml``."""
        content = document_bytes(str(item.get("fileXml") or "").removeprefix(_DATA))
        if content is None:
            raise ProviderError(f"{self.name}: la risposta non porta il file della fattura.", raw=_without_file(item))
        return content

    # ── la fattura inviata, com'è da loro ──────────────────────────────
    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """Il file che Fattura per tutti ha tenuto di una fattura inviata: è quello da conservare, perché può
        averlo riscritto prima di mandarlo a SdI. Vuoto se la fattura è scartata, o non ha ancora un
        identificativo di SdI. Se il file porti la firma la pagina non lo dice, e le ricevute di SdI le
        racconta solo a parole.

        :raises ProviderError: fra le vendite non c'è una fattura con quella data e quel numero.
        """
        self._late.tell()
        day, number = _day_and_number(self.name, provider_id)
        # Se il periodo guardi la data del documento o quella di protocollo la pagina non lo dice: la
        # seconda può venire dopo.
        found = await self._documents({"ciclo": "V", **_twelve_months(day + _A_YEAR), "numero": number,
                                       "fileXml": True, "base64": True})
        same = [item for item in found
                if on_day(item.get("dataDocumento")) == day and str(item.get("numeroDocumento")) == number]
        if not same:
            raise ProviderError(f"{self.name}: fra le vendite non c'è una fattura con questa data e questo numero.")
        entry = self._words.latest({"statoDoc": same})
        if self._words.sdi_id(entry) is None or self._normalize(self._words.status(entry)) == STATUS_REJECTED:
            return []
        content, name = self._file_in(entry), identifier(entry.get("nomeFileXml"))
        return [Evidence(
            self.name, provider_id, "original", content, raw=_without_file(entry),
            filename=storable_name(name) if name else safe_filename(
                number, suffix=_suffix(content), fallback="fattura"),
            at=moment(entry.get("dataStato"), utc_offset=_ITALY))]

    async def _documents(self, wanted: dict[str, Any]) -> list[dict[str, Any]]:
        """Le voci di ``listadocumenti``. «Nessun documento trovato» è un elenco vuoto."""
        try:
            answer = await self._asked(_LIST, wanted)
        except ProviderError as exc:
            if exc.code == _NOTHING_FOUND:
                return []
            raise
        listed = answer.get("documento")
        if listed is None and answer.get("totaleDocumenti") == 0:
            return []
        if not isinstance(listed, list) or not all(
                isinstance(item, dict) and item.get("code") and item.get("dataCreazione") for item in listed):
            raise ProviderError(f"{self.name}: la risposta non porta l'elenco dei documenti, con codice e data di "
                                "creazione.", raw={"totaleDocumenti": answer.get("totaleDocumenti")})
        return listed

    def _arrived(self, item: dict[str, Any]) -> ReceivedDocument:
        """Una voce dell'elenco. ``soggetto`` è chi ha emesso la fattura."""
        name, created = identifier(item.get("nomeFileXml")), str(item["dataCreazione"])
        return ReceivedDocument(
            self.name, f"{created}/{item['code']}", filename=storable_name(name) if name else "",
            received_at=moment(created, utc_offset=_ITALY), sdi_id=identifier(item.get("identificativoSdi")),
            sender=identifier(item.get("partitaIva")) or identifier(item.get("soggetto")),
            number=identifier(item.get("numeroDocumento")), issued_on=on_day(item.get("dataDocumento")),
            raw=_without_file(item))

    def _today(self) -> date:
        return european_clock(self._now(), _ITALY).date()


@dataclass(frozen=True)
class _Mark:
    """Da dove riparte una pagina: un secondo prima dell'ultimo istante visto, senza i documenti
    già dati. Se l'istante chiesto sia compreso o no la pagina non lo dice."""

    at: str = ""
    given: frozenset[str] = frozenset()

    @classmethod
    def after(cls, items: list[dict[str, Any]]) -> str | None:
        """Il segno dopo ``items``; ``None`` se una data non si legge."""
        times = {str(item["code"]): moment(item["dataCreazione"], utc_offset=_ITALY) for item in items}
        known = {code: when for code, when in times.items() if when is not None}
        if len(known) < len(times):
            return None
        at = max(known.values()) - timedelta(seconds=1)
        given = sorted(quote(code, safe="") for code, when in known.items() if when >= at)
        return f"{_written(at)}|{','.join(given)}"

    @classmethod
    def read(cls, name: str, text: str) -> _Mark:
        at, _, given = text.partition("|")
        if moment(at) is None:
            raise ProviderError(f"{name}: after non è il next di una pagina di questo elenco.")
        return cls(at, frozenset(unquote(code) for code in given.split(",") if code))


def _code(answer: dict[str, Any]) -> int | None:
    """``errorCode``, scritto come numero o come testo; ``None`` se manca."""
    try:
        return int(str(answer.get("errorCode")))
    except ValueError:
        return None


def _reference(invoice: Invoice) -> str:
    return f"{invoice.date.isoformat()}/{invoice.number}"


def _day_and_number(name: str, provider_id: str) -> tuple[date, str]:
    """``2026-12-26/7/A`` è la fattura 7/A di quel giorno."""
    written, _, number = provider_id.partition("/")
    day = on_day(written)
    if day is None or not number:
        raise ProviderError(f"{name}: l'identificativo di una fattura inviata è fatto della data e del numero, "
                            "uniti da «/»: questo è un altro.")
    return day, number


def _named(name: str, provider_id: str) -> dict[str, str]:
    """La domanda sullo stato."""
    day, number = _day_and_number(name, provider_id)
    return {"data": day.isoformat(), "numero": number}


def _without_file(item: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in item.items() if key != "fileXml"}


def _written(when: datetime) -> str:
    """Un istante sull'orologio italiano, come lo scrive la pagina."""
    return european_clock(when, _ITALY).strftime("%Y-%m-%dT%H:%M:%S")


def _twelve_months(until: date) -> dict[str, str]:
    """«Il periodo richiesto non può essere superiore a 12 mesi»: quelli che finiscono ``until``."""
    return {"dataDal": f"{until - _A_YEAR}T00:00:00", "dataAl": f"{until}T23:59:59"}
