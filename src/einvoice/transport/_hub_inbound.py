"""Ciò che arriva a un hub: i documenti ricevuti, le prove, le risposte.

I percorsi e i nomi dei campi sono fatti del preset (:class:`~.presets.facts.InboxCalls`,
:class:`~.presets.facts.EvidenceCalls`, :class:`~.presets.facts.ResponseCalls`), o sono di
chi chiama un servizio suo: ``extra["inbox"]``, ``extra["evidence"]`` ed
``extra["responses"]``, con gli stessi nomi. Qui si compongono le richieste e si leggono
le risposte.
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from email.message import EmailMessage
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import quote, urljoin, urlsplit

from .._clock import european_time, start_of
from ..errors import ProviderError
from ..naming import safe_filename, storable_name
from ..signer import is_p7m
from ._fields import identifier, read_path, xml_fields
from ._http import json_answer, require_api
from .base import Transport
from .inbound import RESPONSES, Evidence, ReceivedDocument, ReceivedPage
from .presets.facts import EvidenceShape, InboxShape, ResponseShape, shape_of

if TYPE_CHECKING:
    from .presets.model import ProviderPreset

__all__ = ["InboundHub", "document_bytes", "filled_path", "moment", "on_day"]

_T = TypeVar("_T", InboxShape, EvidenceShape, ResponseShape)
_PLACEHOLDER = re.compile(r"\{(\w+)\}")
_PAGE = re.compile(rb"^\s*<(!doctype\s+)?html\b", re.IGNORECASE)
#: Un istante in millisecondi è più grande di così, in secondi è più piccolo.
_MILLISECONDS = 1e11
_DAY_FORMATS = ("%d/%m/%Y", "%d.%m.%Y", "%Y%m%d")
_NO = frozenset({"false", "0", "no", "none", "null"})


# ── leggere ────────────────────────────────────────────────────────────


def moment(value: Any, written: str = "", utc_offset: int | None = None) -> datetime | None:
    """Un istante scritto dal fornitore, sempre col fuso. ``None`` se non si legge.

    ``written`` è il formato per ``strptime``; senza, ISO 8601 o secondi o millisecondi
    dal 1970. Un'ora senza fuso è UTC, o quella di un paese europeo
    (``utc_offset``, :func:`einvoice._clock.european_time`).
    """
    if value in (None, "") or isinstance(value, bool | dict | list):
        return None
    text = str(value).strip()
    try:
        if written:
            when = datetime.strptime(text, written)
        elif re.fullmatch(r"\d{9,}(\.\d+)?", text):
            seconds = float(text)
            when = datetime.fromtimestamp(seconds / 1000 if seconds > _MILLISECONDS else seconds, UTC)
        else:
            when = datetime.fromisoformat(text)
    except (ValueError, OverflowError, OSError):
        return None
    if when.tzinfo is None:
        return when.replace(tzinfo=UTC) if utc_offset is None else european_time(when, utc_offset)
    return when


def on_day(value: Any) -> date | None:
    """La data di un documento, nelle forme in cui la scrivono i fornitori."""
    text = str(value or "").strip()
    with contextlib.suppress(ValueError):
        return date.fromisoformat(text[:10])
    for written in _DAY_FORMATS:
        with contextlib.suppress(ValueError):
            return datetime.strptime(text, written).date()
    return None


def _flag(value: Any) -> bool | None:
    """Un sì o un no, anche scritto come testo o come numero."""
    return None if value is None or value == "" else str(value).strip().lower() not in _NO


def document_bytes(value: Any) -> bytes | None:
    """Il documento dietro un valore: byte, un XML scritto com'è, o base64.
    ``None`` se è altro (una pagina web, un errore in JSON)."""
    if isinstance(value, str):
        value = value.encode("utf-8")
        # Un campo di testo non porta i byte di una firma. Il suo base64 si legge anche così
        # com'è, e resterebbe testo: il file da conservare è l'originale.
        found = _from_base64(value)
        if found is not None:
            return found
    if not isinstance(value, bytes) or not value.strip():
        return None
    if value.lstrip()[:1] == b'"':  # una stringa JSON da sola
        try:
            return document_bytes(json.loads(value))
        except ValueError:
            return None
    return value if _is_document(value) else _from_base64(value)


def _from_base64(value: bytes) -> bytes | None:
    """Il documento scritto in base64, se lo è."""
    try:
        decoded = base64.b64decode(b"".join(value.split()), validate=True)
    except (binascii.Error, ValueError):
        return None
    return decoded if _is_document(decoded) else None


def _is_document(content: bytes) -> bool:
    """XML, PDF, ZIP o una busta di firma."""
    start = content[:200].removeprefix(b"\xef\xbb\xbf").lstrip()
    if start.startswith(b"<"):
        return _PAGE.match(start) is None
    return content.startswith((b"%PDF", b"PK")) or is_p7m(content)


def _suffix(content: bytes) -> str:
    if content.startswith(b"%PDF"):
        return ".pdf"
    if content.startswith(b"PK"):
        return ".zip"
    return ".xml.p7m" if is_p7m(content) else ".xml"


def _name_in(headers: Mapping[str, str]) -> str:
    """Il nome del file in ``Content-Disposition`` (RFC 6266), o vuoto."""
    message = EmailMessage()
    with contextlib.suppress(Exception):  # un'intestazione scritta male non vale un documento
        message["Content-Disposition"] = headers.get("Content-Disposition") or ""
        return message.get_filename() or ""
    return ""


def _fields_answer(resp: Any) -> dict[str, Any] | None:
    """I campi di una risposta, scritta in JSON o in XML: chi prende un file in XML dà
    spesso l'elenco in JSON (e-Factura)."""
    answer = json_answer(resp)
    return answer if answer is not None else xml_fields(resp.content)


def _file_answer(resp: Any) -> dict[str, Any]:
    """La risposta di un file, com'è arrivata."""
    return {"_content": resp.content, "_filename": _name_in(resp.headers)}


# ── comporre ───────────────────────────────────────────────────────────


def filled_path(template: str, values: Mapping[str, str]) -> str:
    """``template`` coi valori al posto dei segnaposto. Un parametro il cui segnaposto è
    vuoto non parte."""
    path, _, query = template.partition("?")

    def put(name: re.Match[str]) -> str:
        return quote(values.get(name[1]) or "", safe="")

    kept = [pair for pair in query.split("&") if pair
            and all(values.get(name) for name in _PLACEHOLDER.findall(pair))]
    return _PLACEHOLDER.sub(put, path) + ("?" + _PLACEHOLDER.sub(put, "&".join(kept)) if kept else "")


def _filled_body(body: Any, values: Mapping[str, str]) -> Any:
    """Il corpo coi valori al posto dei segnaposto; un campo rimasto vuoto sparisce."""
    if isinstance(body, Mapping):
        filled = {name: _filled_body(value, values) for name, value in body.items()}
        return {name: value for name, value in filled.items() if value not in (None, "", {}, [])}
    if isinstance(body, list | tuple):
        return [value for value in (_filled_body(item, values) for item in body) if value not in (None, "", {}, [])]
    if not isinstance(body, str):
        return body
    if not all(values.get(name) for name in _PLACEHOLDER.findall(body)):
        return ""
    return _PLACEHOLDER.sub(lambda name: values.get(name[1]) or "", body)


#: Ciò che si può dire accanto a una risposta: il segnaposto che lo porta, e il suo argomento.
_BESIDE = {"reason": "il motivo (reason)", "note": "la nota (note)", "amount": "l'importo (amount)",
           "date": "il giorno (on)"}


def _homeless(shape: ResponseShape, **said: Any) -> str:
    """Ciò che chi risponde ha detto e la richiesta non porta, o vuoto."""
    places = set(_PLACEHOLDER.findall(shape.path + json.dumps(shape.body, default=str)))
    return ", ".join(_BESIDE[name] for name, value in said.items() if value not in (None, "") and name not in places)


@dataclass(frozen=True)
class _Asked:
    """Una pagina chiesta: il percorso, il segno da cui parte e che cosa c'è da dire."""

    path: str
    after: str
    #: Quante voci ha una pagina piena.
    full: int
    message: str = ""
    #: L'inizio di un periodo contato da adesso, che le pagine seguenti ripetono.
    begun: str = ""

    def following(self, mark: int) -> str:
        """Il segno della pagina che comincia da ``mark``."""
        return f"{mark}@{self.begun}" if self.begun else str(mark)


def _ask(shape: InboxShape, name: str, company_id: str, *, after: str | None,
         since: date | datetime | None, limit: int, now: datetime) -> _Asked:
    """La richiesta di una pagina."""
    size = max(1, min(limit, shape.page_size)) if "{limit}" in shape.path else shape.page_size
    if after and after.startswith("/") and "{cursor}" not in shape.path:
        return _Asked(after, after, size)  # l'indirizzo che ha dato il fornitore
    first = str(shape.first_page) if "{page}" in shape.path else "0" if "{offset}" in shape.path else ""
    mark, _, begun = after.partition("@") if after and first else (after or first, "", "")
    start, message = start_of(since) if since is not None else None, ""
    if start is None and shape.default_days:
        # Contato da adesso a ogni pagina si sposterebbe: una voce uscita dal fondo fa scorrere le altre, e a
        # cavallo fra due pagine se ne salterebbe una.
        start = datetime.fromisoformat(begun) if begun else now - timedelta(days=shape.default_days)
        message = f"{name}: gli ultimi {shape.default_days} giorni. Per andare più indietro, since."
        begun = start.isoformat()
    if shape.max_days and start is not None and start < now - timedelta(days=shape.max_days):
        start = now - timedelta(days=shape.max_days)
        message = (f"{name} va indietro di {shape.max_days} giorni: ciò che è arrivato prima del "
                   f"{start:%d/%m/%Y} qui non c'è.")
    values = {"company_id": company_id, "limit": str(size), "page": mark, "offset": mark, "cursor": after or "",
              **_dated(shape, start, now, since)}
    return _Asked(filled_path(shape.path, values), mark, size, message, begun)


def _dated(shape: InboxShape, start: datetime | None, now: datetime,
           asked: date | datetime | None) -> dict[str, str]:
    """I segnaposto che parlano di quando. Un giorno chiesto per nome resta quello
    (``{since}``): lo legge il fornitore, sul suo orologio."""
    values = {"until": now.date().isoformat(), "until_at": now.strftime(shape.time_format),
              "until_ms": str(int(now.timestamp() * 1000))}
    if start is None:
        return values
    days = max(1, math.ceil((now - start) / timedelta(days=1)))
    day = asked if asked is not None and not isinstance(asked, datetime) and asked >= start.date() else start.date()
    return {**values, "since": day.isoformat(), "since_at": start.strftime(shape.time_format),
            "since_ms": str(int(start.timestamp() * 1000)), "days": str(days)}


class InboundHub(Transport):
    """La parte di :class:`~.generic_hub.GenericHubTransport` che riceve."""

    #: L'indirizzo dell'API, senza la barra finale.
    base: str

    # Le chiamate sono del resto dell'hub.
    async def _call(self, method: str, path: str, **sent: Any) -> dict:
        raise NotImplementedError  # pragma: no cover

    def _path(self, knob: str, usual: str, **values: str) -> str:
        raise NotImplementedError  # pragma: no cover

    def _read(self, resp: Any) -> dict | None:
        raise NotImplementedError  # pragma: no cover

    @property
    def _documented(self) -> ProviderPreset | None:
        return self.preset

    # ── le forme ───────────────────────────────────────────────────────
    @staticmethod
    def _shape(knob: str, kind: type[_T], preset: ProviderPreset | None, extra: Mapping[str, Any]) -> _T | None:
        """Quella di chi chiama, o quella del preset (:func:`~.presets.facts.shape_of`)."""
        return shape_of(knob, kind, preset, extra)

    def _require_shapes(self) -> None:
        """:raises ProviderConfigError: una forma scritta in ``extra`` non si legge."""
        shape_of("inbox", InboxShape, None, self.config.extra)
        shape_of("evidence", EvidenceShape, None, self.config.extra)
        shape_of("responses", ResponseShape, None, self.config.extra)

    def _required(self, knob: str, kind: type[_T], operation: str) -> _T:
        """La forma di una funzione, o il rifiuto di chi non ce l'ha."""
        shape = self._shape(knob, kind, self._documented, self.config.extra)
        if shape is None:
            raise self._not_supported(operation)
        return shape

    def _require_company_in(self, path: str) -> None:
        """:raises ProviderError: il percorso vuole l'azienda, e nella configurazione manca."""
        if "{company_id}" in path and not self.config.company_id:
            raise ProviderError(f"{self.name}: il percorso {path} vuole 'company_id', e nella configurazione "
                                "non c'è. La richiesta non è partita.")

    def _known_values(self, provider_id: str = "", **values: str) -> dict[str, str]:
        return {"id": provider_id, "company_id": self.config.company_id or "", **values}

    def _at(self, template: str, provider_id: str, **values: str) -> str:
        """Il percorso di una chiamata su un documento."""
        self._require_company_in(template)
        return filled_path(template, self._known_values(provider_id, **values))

    # ── i documenti ricevuti ───────────────────────────────────────────
    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        shape = self._required("inbox", InboxShape, "receive")
        self._require_company_in(shape.path)
        asked = _ask(shape, self.name, self.config.company_id or "", after=after, since=since, limit=limit,
                     now=self._now())
        answer = await self._call("GET", asked.path, read=_fields_answer)
        items = self._items(shape, answer)
        documents = [self._entry(shape, item) for item in items if all(
            str(read_path(item, path)) == wanted for path, wanted in shape.only.items())]
        if since is not None and "{since" not in shape.path and "{days}" not in shape.path:
            start = start_of(since)
            documents = [d for d in documents if d.received_at is None or d.received_at >= start]
        return ReceivedPage(transport=self.name, documents=documents, message=asked.message,
                            next=self._next(shape, answer, asked, len(items)))

    def _items(self, shape: InboxShape, answer: dict) -> list[dict[str, Any]]:
        """Le voci dell'elenco. Una risposta che non ne porta uno non dice «non c'è
        niente»: presa per tale, una fattura resterebbe lì senza che nessuno lo sappia."""
        if any(text in str(read_path(answer, path) or "") for path, text in shape.empty_when.items()):
            return []
        where = shape.items or "data"
        listed = read_path(answer, where)
        if listed is None and self._says_none(where, answer):
            return []
        if isinstance(listed, dict):
            listed = [listed]  # in XML un elenco di uno solo è un elemento
        if not isinstance(listed, list):
            raise ProviderError(f"{self.name}: la risposta non porta l'elenco dei documenti ricevuti. "
                                "Controllare l'indirizzo e le credenziali.", raw=answer)
        return [item for item in listed if isinstance(item, dict)]

    @staticmethod
    def _says_none(where: str, answer: dict) -> bool:
        """Un 204, un elenco scritto «null», o in XML il suo contenitore vuoto."""
        parent, _, last = where.rpartition(".")
        around = read_path(answer, parent) if parent else answer
        return answer.get("_raw_text") == "" or around == "" or (isinstance(around, dict) and last in around)

    def _entry(self, shape: InboxShape, item: dict[str, Any]) -> ReceivedDocument:
        provider_id = identifier(read_path(item, shape.id_field))
        if provider_id is None:
            raise ProviderError(f"{self.name}: un documento ricevuto è senza identificativo "
                                f"({shape.id_field}).", raw=item)
        return self._described(shape, item, ReceivedDocument(self.name, provider_id, raw=item))

    @staticmethod
    def _described(shape: InboxShape, fields: dict[str, Any], document: ReceivedDocument) -> ReceivedDocument:
        """``document`` con ciò che i campi della risposta dicono di lui."""
        def told(path: str) -> Any:
            return read_path(fields, path) if path else None

        name = identifier(told(shape.filename_field))
        return replace(
            document, filename=storable_name(name) if name else document.filename,
            received_at=moment(told(shape.at_field), shape.at_format, shape.utc_offset),
            sdi_id=identifier(told(shape.sdi_id_field)), sender=identifier(told(shape.sender_field)),
            number=identifier(told(shape.number_field)), issued_on=on_day(told(shape.date_field)),
            confirmed=_flag(told(shape.confirmed_field)))

    def _next(self, shape: InboxShape, answer: dict, asked: _Asked, found: int) -> str | None:
        """Il segno della pagina seguente, o ``None``."""
        if shape.more_field and not _flag(read_path(answer, shape.more_field)):
            return None
        if shape.next_field:
            mark = identifier(read_path(answer, shape.next_field))
            return self._own_link(mark, asked.path) if mark and "{cursor}" not in shape.path else mark
        if not shape.more_field and found < asked.full:
            return None
        if "{page}" in shape.path:
            return asked.following(int(asked.after) + 1)
        return asked.following(int(asked.after) + found) if "{offset}" in shape.path and found else None

    def _own_link(self, link: str, path: str) -> str:
        """Il percorso di un indirizzo dato dal fornitore, se è sullo stesso servizio:
        altrove non si portano le credenziali."""
        here, there = urlsplit(self.base), urlsplit(urljoin(f"{self.base}{path}", link))
        root = here.path.rstrip("/")
        if (here.scheme, here.netloc) != (there.scheme, there.netloc) or not there.path.startswith(f"{root}/"):
            raise ProviderError(f"{self.name}: la pagina seguente è su un altro servizio ({there.netloc}"
                                f"{there.path}): non si segue.")
        return there.path[len(root):] + (f"?{there.query}" if there.query else "")

    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        shape = self._required("inbox", InboxShape, "receive")
        answer = await self._file(self._at(shape.file_path, provider_id), shape.file_field, shape.file_accept)
        content = self._content(answer, shape.file_field)
        document = ReceivedDocument(self.name, provider_id, content=content)
        if shape.file_field:
            told = {key: value for key, value in answer.items() if key != shape.file_field}
            document = replace(self._described(shape, answer, document), raw=told)
        name = document.filename or str(answer.get("_filename") or "") or safe_filename(
            provider_id, suffix=_suffix(content), fallback="documento")
        return replace(document, filename=storable_name(name))

    async def _file(self, path: str, field: str, accept: str) -> dict[str, Any]:
        """La risposta con un file: i campi, se il file ne occupa uno, o i suoi byte."""
        return await self._call("GET", path, read=_fields_answer if field else _file_answer,
                                headers={} if field and accept == "*/*" else {"Accept": accept})

    def _content(self, answer: dict[str, Any], field: str) -> bytes:
        """:raises ProviderError: la risposta porta altro, per esempio un errore con un 200."""
        found = document_bytes(read_path(answer, field) if field else answer.get("_content"))
        if found is None:
            shown = answer.get("_content") or b""
            raw = {key: value for key, value in answer.items() if key != field} if field else {
                "body": shown[:1000].decode("utf-8", "replace")}
            raise ProviderError(f"{self.name}: la risposta non porta un documento.", raw=raw)
        return found

    async def confirm_received(self, provider_id: str) -> None:
        shape = self._required("inbox", InboxShape, "confirm")
        if not shape.confirm_path:
            if shape.marks_on_read:
                return  # l'ha già segnato lo scarico
            raise self._not_supported("confirm")
        body = _filled_body(shape.confirm_body, self._known_values(provider_id))
        require_api(self.name, await self._call(
            shape.confirm_method, self._at(shape.confirm_path, provider_id), document=False,
            **({"json": body} if shape.confirm_body else {})))

    def parse_received(self, payload: dict) -> ReceivedDocument | None:
        shape = self._shape("inbox", InboxShape, self._documented, self.config.extra)
        if shape is None or not shape.notification_match or not all(
                str(read_path(payload, path)) == wanted for path, wanted in shape.notification_match.items()):
            return None
        provider_id = identifier(read_path(payload, shape.notification_id_field))
        return ReceivedDocument(self.name, provider_id, raw=payload,
                                environment=self._stamp()) if provider_id else None

    # ── le prove di un documento inviato ───────────────────────────────
    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        shape = self._required("evidence", EvidenceShape, "evidence")
        key = provider_id
        if shape.via:
            status = require_api(self.name, await self._call(
                "GET", self._path("status_path", "/invoices/{id}", id=provider_id)))
            key = identifier(read_path(status, shape.via)) or ""
            if not key:
                return []  # l'autorità non ha ancora risposto
        try:
            answer = require_api(self.name, await self._file(
                self._at(shape.path, key), shape.file_field, shape.file_accept))
        except ProviderError as exc:
            if exc.raw.get("status_code") in shape.not_yet:
                return []
            raise
        listed = read_path(answer, shape.items) if shape.items else answer
        items = listed if isinstance(listed, list) else [listed] if isinstance(listed, dict) else []
        return [self._proof(shape, provider_id, item) for item in items]

    def _proof(self, shape: EvidenceShape, provider_id: str, item: dict[str, Any]) -> Evidence:
        content = self._content(item, shape.file_field)
        given = identifier(read_path(item, shape.filename_field)) if shape.filename_field else None
        name = given or str(item.get("_filename") or "") or safe_filename(provider_id, suffix=_suffix(content))
        at = moment(read_path(item, shape.at_field), shape.at_format, shape.utc_offset) if shape.at_field else None
        kept = {key: value for key, value in item.items() if key not in (shape.file_field, "_content", "_filename")}
        return Evidence(self.name, provider_id, shape.kind, content, filename=storable_name(name), at=at, raw=kept)

    # ── le risposte ────────────────────────────────────────────────────
    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        if response not in RESPONSES:
            raise ValueError(f"risposta {response!r} sconosciuta: {', '.join(RESPONSES)}")
        shape = self._required("responses", ResponseShape, "respond")
        word = shape.words.get(response)
        if word is None:
            raise self._not_supported("respond", f"{RESPONSES[response]}» non c'è fra le risposte che manda: «"
                                      + "», «".join(RESPONSES[known] for known in shape.words))
        if response in shape.reason_for and not reason:
            raise ValueError(f"{self.name}: la risposta {response!r} vuole un motivo (reason)")
        homeless = _homeless(shape, reason=reason, note=note, amount=amount, date=on)
        if homeless and self.config.extra.get("responses") is not None:
            # Chi ha emesso la fattura leggerebbe un rifiuto senza il perché, e chi risponde non lo saprebbe. Che cosa
            # porta la risposta di un fornitore conosciuto lo dice il suo adattatore.
            raise ValueError(f"{self.name}: nella risposta non c'è un posto per {homeless}. Mandarla senza, e dirlo "
                             "in un altro modo a chi ha emesso la fattura.")
        values = self._known_values(provider_id, word=word, reason=reason, note=note,
                                    date=(on or self._now().date()).isoformat(),
                                    amount="" if amount is None else format(amount, "f"))
        require_api(self.name, await self._call(
            shape.method, self._at(shape.path, provider_id, word=word), document=False,
            **({"json": _filled_body(shape.body, values)} if shape.body else {})))
