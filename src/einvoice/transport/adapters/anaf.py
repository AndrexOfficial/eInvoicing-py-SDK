"""e-Factura (ANAF): il servizio giusto per ogni fattura, ciò che arriva, l'originale col sigillo.

Il contratto è la «Prezentare servicii web» del 13/02/2025 con le pagine ``upload``,
``staremesaj``, ``listamesaje`` e ``descarcare``, lette il 2026-12-26
(https://mfinante.gov.ro/ro/web/efactura/informatii-tehnice).

* **ANAF risponde quasi sempre 200** e scrive l'errore nel corpo: in XML all'invio e allo
  stato, in JSON all'elenco e allo scarico. Qui ogni errore ha la sua classe.
* **L'invio** ha due servizi con gli stessi parametri. ``/uploadb2c`` è quello delle fatture
  ai consumatori, obbligatorio dal 31/03/2025; ``extern=DA`` dice che chi compra non è romeno.
  Tutti e due si leggono dalla fattura: il consumatore è quello coi tredici zeri al posto del
  codice personale. Di uno col suo codice il documento non dice se compra per sé o per lavoro:
  decide ``extra["b2c"]``, vero o falso. ``extra["extern"]`` fa lo stesso per l'estero,
  ``extra["autofactura"]`` è per la fattura che scrive chi compra ed ``extra["executare"]``
  per l'organo di esecuzione.
* **Ciò che arriva** si elenca per 60 giorni, a pagine da 500 e col filtro delle ricevute. Lo
  scarico è uno ZIP con la fattura e la firma del Ministero, ed è l'originale. Lo stesso
  messaggio si scarica al massimo dieci volte al giorno.
* **La risposta** di chi compra (``RASP``) è un testo libero: viaggia ``note``, e la parola
  passata a :meth:`AnafTransport.send_response` no.

I limiti si contano per giorno, e ANAF blocca chi insiste dopo averli superati: l'errore dice
quanto manca a mezzanotte.
"""
from __future__ import annotations

import io
import json
import re
import zipfile
import zlib
from collections.abc import AsyncGenerator, Iterator
from contextlib import aclosing
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode
from xml.etree import ElementTree as ET

from ..._clock import european_clock, european_time, start_of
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
from ...models import Invoice, Party
from ...naming import safe_filename, storable_name
from ...parsing import parse_invoice
from .._document import document_in
from .._fields import identifier, strings_at, xml_fields
from .._http import json_answer, require_api, require_receipt
from .._hub_inbound import moment
from ..base import STATUS_DELIVERED, STATUS_REJECTED, Recovery, SubmissionResult, TransportConfig, TransportStatus
from ..generic_hub import GenericHubTransport
from ..inbound import RESPONSES, Evidence, ReceivedDocument, ReceivedPage, invoices_in
from ..presets.facts import InboxShape

if TYPE_CHECKING:
    from ..presets.model import ProviderPreset

__all__ = ["AnafTransport"]

_MESSAGE = "mfp:anaf:dgti:spv:reqMesaj:v1"
#: L'azienda degli esempi di ANAF: è quella di chi prova nel simulatore senza dirne una.
_EXAMPLE = "8000000000"
#: Il codice personale di chi non lo dice: «identificatorul CNP = 13 de 0».
_ANONYMOUS = "0" * 13
#: I parametri di un invio, oltre a ``b2c`` che ne sceglie il servizio.
_FLAGS = ("extern", "autofactura", "executare")
#: Un'ora meno dei 60 giorni di ANAF, che li conta da quando riceve la domanda.
_KEPT = timedelta(days=60) - timedelta(hours=1)
#: Di quanto si arretra la fine del periodo, se l'orologio di qui è avanti sul loro.
_AHEAD = timedelta(minutes=10)
_PAGE_SIZE = 500
#: Le risposte che vogliono dire «qui non c'è niente».
_NOTHING = ("Nu exista mesaje", "Pagina solicitata")
_TOO_MANY = re.compile(r"in cursul zilei", re.IGNORECASE)
_NO_RIGHT = re.compile(r"Nu aveti drept|Nu exista niciun CIF", re.IGNORECASE)
_BROKEN = re.compile(r"eroare tehnica", re.IGNORECASE)
_TOO_LONG = re.compile(r"Lista de mesaje este mai mare decat", re.IGNORECASE)
#: Quante fatture si aprono per ritrovarne una, e da quanto prima dell'invio si cerca.
_LOOKED_AT, _SLACK = 20, timedelta(minutes=10)
#: Quanto può pesare aperto il file degli errori.
_MAX_ERRORS = 20 * 1024 * 1024
#: Le ore di Bucarest su UTC, d'inverno.
_BUCHAREST = 2


@dataclass(frozen=True)
class _Place:
    """A che punto è un elenco: il periodo, in millisecondi dal 1970, e la pagina."""

    start: int
    end: int
    page: int = 1

    def __str__(self) -> str:
        return f"{self.start}-{self.end}-{self.page}"

    @classmethod
    def read(cls, mark: str) -> _Place:
        """:raises ValueError: non è il ``next`` di una pagina di ANAF."""
        found = re.fullmatch(r"(\d{1,15})-(\d{1,15})-(\d{1,6})", mark, re.ASCII)
        if found is None:
            raise ValueError(f"e-Factura: after non è il next di una pagina: {mark!r}")
        return cls(int(found[1]), int(found[2]), int(found[3]))


class AnafTransport(GenericHubTransport):
    """I servizi web di e-Factura, con un token OAuth 2.0."""

    @classmethod
    def simulator_credentials(cls, config: TransportConfig, preset: ProviderPreset | None) -> dict[str, Any]:
        return {**super().simulator_credentials(config, preset), "company_id": _EXAMPLE}

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        self.config.company_id = _code(self.config.company_id) or None
        extra = self.config.extra
        with self._late:
            wrong = [name for name in ("b2c", *_FLAGS) if extra.get(name) not in (None, True, False)]
            if wrong:
                raise ProviderConfigError(f"{self.name}: extra[{wrong[0]!r}] è True o False")

    # ── gli errori di ANAF ─────────────────────────────────────────────
    def _refusal(self, why: str, answer: dict[str, Any], *,
                 otherwise: type[ProviderError] = ProviderError) -> ProviderError:
        """L'errore dietro un testo di ANAF. ``otherwise`` è la classe di ciò che non riguarda
        né il momento né i diritti."""
        if _TOO_MANY.search(why):
            return RateLimited(f"{self.name}: {why}. Il conto riparte domani: chi insiste può perdere l'accesso.",
                               raw=answer, retry_after=self._until_tomorrow())
        kind = (CredentialsRejected if _NO_RIGHT.match(why) else
                ProviderUnreachable if _BROKEN.search(why) else otherwise)
        return kind(f"{self.name}: {why}", raw=answer)

    def _until_tomorrow(self) -> float:
        """I secondi che mancano a mezzanotte in Romania."""
        now = self._now()
        tomorrow = european_clock(now, _BUCHAREST).date() + timedelta(days=1)
        return (european_time(datetime.combine(tomorrow, time()), _BUCHAREST) - now).total_seconds()

    # ── l'invio ────────────────────────────────────────────────────────
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Manda la fattura al servizio che le spetta.

        :raises DocumentRejected: ANAF non ha preso il file.
        :raises CredentialsRejected: chi ha dato il token non ha diritti sull'azienda.
        """
        invoice.validate()
        self._late.tell()
        path, sent_at = self._service(rendered, document_in(rendered, invoice)), self._now()
        before = self._former is not None  # la 0.12 prendeva per buona anche una risposta senza indice
        try:
            answer = await self._uploaded(path, **self._upload(rendered, invoice))
            index = require_receipt(self.name, answer, self._words.provider_id(answer), plain=before)
            if index is None and not before:
                raise OutcomeUnknown(f"{self.name}: la risposta non porta l'indice di caricamento. Il documento "
                                     "potrebbe essere arrivato: usare recover prima di ritrasmettere.", raw=answer)
        except OutcomeUnknown as exc:
            exc.raw.setdefault("sent_at", sent_at.isoformat())
            raise
        return self._submitted(rendered, index, answer, f"XML caricato su {self.name}" + (
            "" if index else ". La risposta non porta l'indice: lo stato si guarda nello Spatiul Privat Virtual"))

    def _service(self, rendered: RenderedDocument, sale: Invoice) -> str:
        """Il servizio e i parametri di un invio: li dice la fattura, o ``extra``."""
        extra, buyer = self.config.extra, sale.buyer
        chosen = {"b2c": _ANONYMOUS in _codes(buyer), "extern": not _is_romanian(buyer)}
        chosen |= {name: extra[name] for name in ("b2c", *_FLAGS) if extra.get(name) is not None}
        asked = {"standard": "CII" if rendered.standard == "cii" else self._document_type(rendered, sale),
                 "cif": self._company(), **{name: "DA" for name in _FLAGS if chosen.get(name)}}
        return f"/{'uploadb2c' if chosen['b2c'] else 'upload'}?{urlencode(asked)}"

    def _company(self) -> str:
        self._require_company_in(str(self.config.extra.get("upload_path")))
        return self.config.company_id or ""

    async def _uploaded(self, path: str, **sent: Any) -> dict[str, Any]:
        """La risposta a un file caricato. :raises DocumentRejected: ANAF non l'ha preso."""
        answer = await self._call("POST", path, **sent)
        why = "; ".join(strings_at(answer, "Errors.errorMessage"))
        if why or answer.get("ExecutionStatus") == "1":
            raise self._refusal(why or "il file non è stato preso, e ANAF non dice perché", answer,
                                otherwise=DocumentRejected)
        return answer

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """Cerca la fattura fra quelle che ANAF ha elaborato dopo l'invio. L'elenco non dice il
        numero: si aprono quelle allo stesso cliente, finché una è questa."""
        sale = document_in(rendered, invoice)
        sent_at = moment((raw or {}).get("sent_at")) or self._now() - timedelta(days=1)
        buyer = {None, *_codes(sale.buyer)} if _is_romanian(sale.buyer) and _codes(sale.buyer) else None
        found = [item async for item in self._messages("T", sent_at - _SLACK)
                 if buyer is None or _told(item, "cif_beneficiar") in buyer]
        for item in sorted(found, key=lambda one: str(one.get("data_creare")))[:_LOOKED_AT]:
            index, key = identifier(item.get("id_solicitare")), identifier(item.get("id"))
            if index and key and _is_this((await self._archive(key))[0], rendered, sale):
                return Recovery.received(self._submitted(
                    rendered, index, item, f"Trovata fra le fatture elaborate da {self.name}"))
        return Recovery.unknown(
            f"{self.name}: la fattura non è fra quelle accettate dopo l'invio. ANAF la elenca quando l'ha elaborata, "
            "e di una scartata non dice il numero: riprovare più tardi, e guardare nello Spatiul Privat Virtual "
            "prima di ritrasmettere.")

    # ── lo stato e l'originale ─────────────────────────────────────────
    async def fetch_status(self, provider_id: str) -> TransportStatus:
        told = await super().fetch_status(provider_id)
        if told.message and _TOO_MANY.search(told.message):
            raise self._refusal(told.message, told.raw)
        if told.status == STATUS_REJECTED and not told.message:
            return replace(told, message="ANAF l'ha scartata, e al cliente non arriva. " + (
                "Il motivo è nel file che dà fetch_evidence." if told.raw.get("id_descarcare")
                else "Il motivo era nella risposta all'invio."))
        return told

    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """Lo ZIP firmato dal Ministero: di una fattura valida è l'originale, di una scartata
        porta gli errori, che sono anche in ``raw["errors"]``. Vuoto finché ANAF la elabora."""
        told = await self.fetch_status(provider_id)
        key = identifier(require_api(self.name, told.raw).get("id_descarcare"))
        if key is None:
            return []
        content, name = await self._archive(key)
        valid = told.status == STATUS_DELIVERED
        return [Evidence(self.name, provider_id, "original" if valid else "receipt", content, filename=name,
                         raw=told.raw if valid else {**told.raw, "errors": list(_errors_in(content))})]

    async def _archive(self, key: str) -> tuple[bytes, str]:
        """Lo ZIP di un messaggio, e il suo nome.

        :raises ProviderError: ANAF non lo dà, col suo motivo. Il limite di dieci scarichi al
            giorno vale per quel messaggio soltanto: gli altri si leggono ancora.
        """
        answer = await self._file(self._at("/descarcare?id={id}", key), "", "*/*")
        content: bytes = answer["_content"]
        if not content.startswith(b"PK"):
            why = _said(content).get("eroare") or "la risposta non porta un documento"
            raise ProviderError(f"{self.name}: {why}", raw={"body": content[:1000].decode("utf-8", "replace")})
        return content, storable_name(answer["_filename"] or safe_filename(key, suffix=".zip", fallback="mesaj"))

    # ── ciò che arriva ─────────────────────────────────────────────────
    async def check_access(self) -> bool:
        """Chiede le fatture di un giorno: prova il token e i diritti sull'azienda."""
        self._late.tell()
        try:
            await self._listed(f"/listaMesajeFactura?{urlencode({'zile': 1, 'cif': self._company(), 'filtru': 'P'})}")
        except ProviderError as exc:
            if not _TOO_LONG.search(str(exc)):  # più di 500 fatture in un giorno sono un sì
                raise
        return True

    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Le fatture in cui l'azienda è il cliente, a pagine da 500: ``limit`` non conta."""
        shape, message = self._required("inbox", InboxShape, "receive"), ""
        if self.config.extra.get("inbox") is not None:  # l'elenco lo descrive chi chiama
            return await super().list_received(after=after, since=since, limit=limit)
        start = start_of(since) if since is not None else self._now() - timedelta(days=shape.default_days)
        if since is None and not after:
            message = f"{self.name}: gli ultimi {shape.default_days} giorni. Per andare più indietro, since."
        elif not after and start < self._now() - _KEPT:
            message = f"{self.name} elenca gli ultimi {shape.max_days} giorni: ciò che è arrivato prima qui non c'è."
        place, items = await self._page(_Place.read(after) if after else self._period(start), "P")
        return ReceivedPage(
            self.name, [self._entry(shape, item) for item in items], next=str(place) if place else None,
            message=message)

    def _entry(self, shape: InboxShape, item: dict[str, Any]) -> ReceivedDocument:
        return replace(super()._entry(shape, item), sender=_told(item, "cif_emitent"))

    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        """Lo ZIP con la fattura e la firma del Ministero: è l'originale da conservare."""
        content, name = await self._archive(provider_id)
        return ReceivedDocument(self.name, provider_id, content=content, filename=name)

    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """Scrive a chi ha emesso una fattura ricevuta. ANAF porta soltanto un testo: ``note`` è
        obbligatoria, mentre la parola, il motivo e l'importo non viaggiano.

        :raises ProviderError: la fattura non è fra quelle degli ultimi 60 giorni.
        """
        if response not in RESPONSES:
            raise ValueError(f"risposta {response!r} sconosciuta: {', '.join(RESPONSES)}")
        if not note.strip():
            raise ValueError(f"{self.name}: la risposta è un testo libero, da scrivere in note")
        index = await self._index_of(provider_id)
        header = ET.Element("header", xmlns=_MESSAGE, index_incarcare=index, message=note.strip())
        require_api(self.name, await self._uploaded(
            f"/upload?{urlencode({'standard': 'RASP', 'cif': self._company()})}", document=False,
            headers={"Content-Type": "application/xml"}, content=ET.tostring(header, "UTF-8", xml_declaration=True)))

    async def _index_of(self, provider_id: str) -> str:
        """L'indice con cui una fattura ricevuta è stata caricata da chi l'ha emessa."""
        async with aclosing(self._messages("P", self._now() - _KEPT)) as messages:
            async for item in messages:
                index = identifier(item.get("id_solicitare"))
                if index and identifier(item.get("id")) == provider_id:
                    return index
        raise ProviderError(f"{self.name}: la fattura a cui rispondere non è fra quelle ricevute negli ultimi 60 "
                            "giorni. La risposta non è partita.")

    # ── l'elenco dei messaggi ──────────────────────────────────────────
    def _period(self, start: datetime) -> _Place:
        """Da ``start`` ad adesso, per quanto ANAF va indietro."""
        now = self._now()
        return _Place(_ms(max(start, now - _KEPT)), _ms(now))

    async def _listed(self, path: str) -> dict[str, Any]:
        """La risposta di un elenco. :raises ProviderError: ANAF non lo dà, col suo motivo."""
        answer = await self._call("GET", path, read=json_answer, headers={"Accept": "*/*"}, insist=False)
        why = str(answer.get("eroare") or "")
        if why and not why.startswith(_NOTHING):
            raise self._refusal(why, answer)
        if not why and not isinstance(answer.get("mesaje"), list):
            raise ProviderError(f"{self.name}: la risposta non porta l'elenco dei messaggi. Controllare "
                                "l'indirizzo e le credenziali.", raw=answer)
        return answer

    async def _page(self, place: _Place, kind: str) -> tuple[_Place | None, list[dict[str, Any]]]:
        """Dov'è la pagina seguente, e i messaggi di questa. ``kind`` è il filtro di ANAF: ``P``
        le fatture ricevute, ``T`` quelle inviate."""
        if place.end <= place.start:
            return None, []
        try:
            answer = await self._listed(self._page_path(place, kind))
        except ProviderError as exc:
            if "viitor" not in str(exc) or place.page > 1:
                raise
            place = replace(place, end=max(place.start + 1, place.end - _AHEAD // timedelta(milliseconds=1)))
            answer = await self._listed(self._page_path(place, kind))
        items = [item for item in answer.get("mesaje") or [] if isinstance(item, dict)]
        pages = answer.get("numar_total_pagini")
        more = place.page < pages if isinstance(pages, int) else len(items) >= _PAGE_SIZE
        return replace(place, page=place.page + 1) if more else None, items

    def _page_path(self, place: _Place, kind: str) -> str:
        return "/listaMesajePaginatieFactura?" + urlencode({
            "startTime": place.start, "endTime": place.end, "cif": self._company(), "pagina": place.page,
            "filtru": kind})

    async def _messages(self, kind: str, start: datetime) -> AsyncGenerator[dict[str, Any], None]:
        """Tutti i messaggi di un tipo, da ``start`` ad adesso."""
        place: _Place | None = self._period(start)
        while place is not None:
            place, items = await self._page(place, kind)
            for item in items:
                yield item


# ── leggere ────────────────────────────────────────────────────────────────


def _ms(when: datetime) -> int:
    return int(when.timestamp() * 1000)


def _code(value: str | None) -> str:
    """Un codice fiscale come lo vuole ANAF: senza «RO» e senza segni."""
    return re.sub(r"\W", "", value or "").upper().removeprefix("RO")


def _codes(party: Party) -> set[str]:
    """I codici con cui ANAF può conoscere una parte: IVA, registro, personale."""
    given = (party.normalized_vat(), party.registration_number, party.tax_code)
    return {_code(value) for value in given if _code(value)}


def _is_romanian(party: Party) -> bool:
    """Sta in Romania, o ha un codice fiscale romeno: l'estero di ANAF è chi «nu are CUI sau NIF»."""
    return "RO" in (party.country_code, party.address.country if party.address else "",
                    (party.vat_number or "").strip()[:2].upper())


def _told(item: dict[str, Any], name: str) -> str | None:
    """Un codice di un messaggio: sta in un campo, o solo nella descrizione."""
    written = re.search(rf"\b{name}=\s*(\w+)", str(item.get("detalii") or ""))
    return _code(identifier(item.get(name)) or (written[1] if written else "")) or None


def _said(content: bytes) -> dict[str, Any]:
    """Un errore scritto in JSON; vuoto se è altro."""
    try:
        found = json.loads(content)
    except (ValueError, RecursionError):
        return {}
    return found if isinstance(found, dict) else {}


def _is_this(archive: bytes, rendered: RenderedDocument, sale: Invoice) -> bool:
    """La fattura nello ZIP è proprio questa: lo stesso file, o lo stesso numero, data e
    venditore."""
    try:
        for _name, xml in invoices_in(archive):
            other = parse_invoice(xml)
            if xml == rendered.content or (other.number, other.date, other.seller.normalized_vat()) == (
                    sale.number, sale.date, sale.seller.normalized_vat()):
                return True
    except ValidationError:
        pass  # uno ZIP che non si legge non è una risposta
    return False


def _errors_in(archive: bytes) -> Iterator[str]:
    """I motivi di uno scarto. La forma di quel file non è pubblicata: si prende ogni
    ``errorMessage``, il nome che ANAF usa nelle altre risposte."""
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as opened:
            files = [opened.read(entry) for entry in opened.infolist()[:10] if entry.file_size <= _MAX_ERRORS]
    except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, EOFError):
        return
    for content in files:
        yield from _found_under("errorMessage", xml_fields(content))


def _found_under(name: str, value: Any) -> Iterator[str]:
    for key, inner in value.items() if isinstance(value, dict) else ():
        if key == name:
            yield str(inner)
        else:
            yield from _found_under(name, inner)
    for inner in value if isinstance(value, list) else ():
        yield from _found_under(name, inner)
