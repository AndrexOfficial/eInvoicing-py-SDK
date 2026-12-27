"""L'esportazione a pacchetti di KSeF, per chi riceve molte fatture.

È il modo che il Ministero consiglia per tenere allineato un gestionale: in un'ora si
ordinano 20 pacchetti da 10.000 fatture, mentre i file uno per uno sono 64. Dall'OpenAPI
2.11.1 e dalla guida https://github.com/CIRFMF/ksef-docs
(``pobieranie-faktur/pobieranie-faktur.md``, ``przyrostowe-pobieranie-faktur.md`` e
``hwm.md``), letti il 26/12/2026:

* ``POST /invoices/exports`` ordina le fatture di un periodo di 100 giorni al massimo, con
  una chiave AES nuova cifrata per il Ministero. ``restrictToPermanentStorageHwmDate``
  ferma il periodo dove l'archivio è completo;
* ``GET /invoices/exports/{referenceNumber}`` dice quando il pacchetto è pronto e dove sono
  le sue parti. Gli indirizzi nascono a ogni lettura, scadono, non vogliono il token e non
  contano nei limiti;
* ogni parte, di 50 MB al massimo, è cifrata da sola. Aperte e messe in fila danno uno ZIP
  con un file per fattura, ``{numero KSeF}.xml``, e ``_metadata.json`` con le voci che
  darebbe l'elenco;
* un pacchetto tagliato (``isTruncated``: 10.000 fatture, o 1 GB compresso) riprende da
  ``lastPermanentStorageDate``, gli altri da ``permanentStorageHwmDate``.

Niente finisce su disco: il pacchetto si apre in memoria, e la chiave resta nel processo
che lo ha ordinato.
"""
from __future__ import annotations

import asyncio
import io
import json
import time
import zipfile
import zlib
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit
from weakref import WeakKeyDictionary

from ..errors import CredentialsRejected, ProviderError, ProviderUnreachable, RateLimited
from ._fields import identifier, read_path
from ._http import request, require_list, require_tls
from ._ksef_crypto import _sha256_b64, aes_decrypt
from ._ksef_inbox import _WINDOW, KsefInbox, _intact, parse_time
from .base import STATUS_PENDING
from .inbound import ReceivedDocument, ReceivedPage

__all__ = ["KsefExport"]

#: ``InvoiceExportStatusResponse.status.code``.
_RUNNING, _READY = 100, 200
#: Il periodo comincia dopo il momento fino a cui l'archivio è completo.
_AHEAD = 420
#: Scaduto, guasto, annullato dal sistema: si ordina un altro pacchetto.
_AGAIN = frozenset({210, 500, 550})
_METADATA = "_metadata.json"

#: Ogni quanto si chiede se è pronto, e quanto si aspetta in tutto. Lo stato si può
#: chiedere 60 volte al minuto e 600 all'ora.
_PAUSE, _WAIT = 5.0, 300.0
#: Dopo un'ora un ordine lasciato lì si rifà: il suo periodo finirebbe un'ora fa.
_STALE = 3600.0
#: Quanto può pesare, aperto, un pacchetto: sta tutto in memoria.
_MOST = 1024 ** 3
_sleep = asyncio.sleep


@dataclass(frozen=True)
class _Order:
    """Un pacchetto ordinato, con la chiave che lo apre."""

    reference: str
    start: datetime
    #: La fine del periodo, se è già passata.
    end: datetime | None
    key: bytes = field(repr=False)
    iv: bytes = field(repr=False)
    placed: float = field(default_factory=time.monotonic)

    @property
    def stale(self) -> bool:
        return time.monotonic() - self.placed > _STALE


#: Gli ordini in attesa, per filo e per domanda: chi integra costruisce un trasporto a ogni
#: richiesta, e il pacchetto ordinato dal primo lo ritira il secondo.
_orders: WeakKeyDictionary[Any, dict[tuple[str, ...], _Order]] = WeakKeyDictionary()


class KsefExport(KsefInbox):
    """La parte di :class:`~.ksef.KsefTransport` che riceve a pacchetti."""

    base: str
    nip: str

    async def _encryption(self, client: Any) -> tuple[bytes, bytes, dict[str, Any]]:
        raise NotImplementedError  # pragma: no cover

    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Le fatture in cui l'azienda è il compratore, dalla più vecchia: una pagina
        dell'elenco o, con ``extra["use_exports"]``, un pacchetto coi file
        (:meth:`export_received`, dove ``limit`` non vale)."""
        if self.config.extra.get("use_exports"):
            return await self.export_received(after=after, since=since)
        return await super().list_received(after=after, since=since, limit=limit)

    async def export_received(self, *, after: str | None = None,
                              since: date | datetime | None = None) -> ReceivedPage:
        """Le fatture di un periodo in un pacchetto solo, ognuna col suo file: fino a 10.000.

        I parametri e il risultato sono quelli di :meth:`list_received`. KSeF prepara il
        pacchetto dopo l'ordine, e qui si aspetta ``extra["export_wait"]`` secondi (300).
        Se non bastano arriva un :class:`~einvoice.errors.ProviderUnreachable`: la stessa
        chiamata, rifatta dallo stesso processo, ritira quel pacchetto e non ne ordina un
        altro. La lettura seguente parte da ``complete_until``, e il Ministero chiede di
        non farla prima di 15 minuti::

            page = await transport.export_received(since=last_complete_until)
            for document in page:
                archive(document.filename, document.content)

        :raises ValueError: ``after`` non è il ``next`` di un pacchetto.
        """
        start = _moment(after) if after else self._first(since)
        orders = self._orders()
        asked = (self.base, self.nip, self._role, after or str(since or ""))
        async with self._client() as client:
            order = orders.get(asked)
            if order is None or order.stale:
                order = orders[asked] = await self._ordered(client, start)
            try:
                page = await self._delivered(client, order)
            except Exception as exc:
                if not _still_good(exc):
                    orders.pop(asked, None)
                raise
        orders.pop(asked, None)
        page.message = self._reach(after, since)
        return page

    def _orders(self) -> dict[tuple[str, ...], _Order]:
        wire = self.config.extra.get("http_transport") or self._gate.inner
        try:
            return _orders.setdefault(wire, {})
        except TypeError:  # un filo che non ammette riferimenti deboli: ordini suoi
            own: dict[tuple[str, ...], _Order] = self.__dict__.setdefault("_own_orders", {})
            return own

    # ── l'ordine ───────────────────────────────────────────────────────
    async def _ordered(self, client: Any, start: datetime) -> _Order:
        key, iv, encryption = await self._encryption(client)
        days = int(self.config.extra.get("export_days") or _WINDOW.days)
        end = start + min(timedelta(days=days), _WINDOW)
        period: dict[str, Any] = {"dateType": "PermanentStorage", "from": start.isoformat(),
                                  "restrictToPermanentStorageHwmDate": True}
        past = end < self._now()
        if past:
            period["to"] = end.isoformat()
        answer = await self._call(client, "POST", "/invoices/exports", document=False, json={
            "encryption": encryption, "filters": {"subjectType": self._role, "dateRange": period}})
        reference = identifier(read_path(answer, "referenceNumber"))
        if reference is None:
            raise ProviderError("KSeF: la risposta all'ordine di un pacchetto non porta il suo riferimento.",
                                raw=answer if isinstance(answer, dict) else {})
        return _Order(reference, start, end if past else None, key, iv)

    async def _package(self, client: Any, order: _Order) -> dict[str, Any] | None:
        """Il pacchetto, quando è pronto. ``None`` se fino a lì l'archivio non è completo."""
        most, waited = float(self.config.extra.get("export_wait", _WAIT)), 0.0
        while True:
            answer = await self._call(client, "GET", f"/invoices/exports/{quote(order.reference, safe='')}")
            code = read_path(answer, "status.code")
            if code != _RUNNING or waited >= most:
                break
            await _sleep(_PAUSE)
            waited += _PAUSE
        package = read_path(answer, "package")
        if code == _READY and isinstance(package, dict):
            return package
        if code == _AHEAD:
            return None
        raise _not_ready(order, code, read_path(answer, "status"))

    # ── la consegna ────────────────────────────────────────────────────
    async def _delivered(self, client: Any, order: _Order) -> ReceivedPage:
        package = await self._package(client, order)
        if package is None:
            return ReceivedPage(self.name, complete_until=order.start)
        documents: list[ReceivedDocument] = []
        if package.get("invoiceCount"):
            archive = await self._archive(client, order, package)
            # Aprire 10.000 fatture dura secondi, e chi chiama può servire altri intanto.
            documents = await asyncio.to_thread(self._documents, archive, package["invoiceCount"])
        if not package.get("isTruncated"):
            return ReceivedPage(self.name, documents, next=order.end.isoformat() if order.end else None,
                                complete_until=parse_time(package.get("permanentStorageHwmDate")))
        last = parse_time(package.get("lastPermanentStorageDate"))
        if last is None or last <= order.start:
            raise ProviderError("KSeF: il pacchetto si interrompe e non dice da dove riprendere.",
                                raw={"referenceNumber": order.reference})
        return ReceivedPage(self.name, documents, next=last.isoformat(), complete_until=last)

    async def _archive(self, client: Any, order: _Order, package: dict[str, Any]) -> bytes:
        """Lo ZIP: le sue parti, aperte e messe in fila."""
        self._check_size(int(package.get("size") or 0))
        pieces: list[bytes] = []
        for position in range(len(package["parts"])):
            if pieces:  # scaricare la prima può durare più dell'indirizzo della seconda
                package = await self._package(client, order) or {}
            parts = sorted(package["parts"], key=lambda part: int(part["ordinalNumber"]))
            pieces.append(await self._piece(client, order, parts[position]))
        return b"".join(pieces)

    async def _piece(self, client: Any, order: _Order, part: dict[str, Any]) -> bytes:
        """Una parte, scaricata e aperta. Il token non parte: l'indirizzo è di un altro."""
        address = urlsplit(str(part["url"]))
        # In prova si va solo a un indirizzo dichiarato, e questo lo dichiara KSeF. Il resto
        # dell'indirizzo è una credenziale: non entra negli errori né nella diagnosi.
        origin = str(self.route(f"{address.scheme}://{address.netloc}", field="package", declared=True))
        require_tls(origin)
        try:
            response = await request("GET", f"{origin.rstrip('/')}{address.path}", client=client,
                                     params=dict(parse_qsl(address.query, keep_blank_values=True)))
        except CredentialsRejected as exc:
            raise ProviderUnreachable(
                "KSeF: l'indirizzo del pacchetto non vale più. La stessa chiamata ne chiede uno nuovo.",
                raw={"referenceNumber": order.reference, "status_code": exc.raw.get("status_code")}) from None
        sealed = _intact(response)
        try:
            opened = aes_decrypt(sealed, order.key, order.iv)
        except ValueError:
            opened = b""
        if not (_matches(sealed, part, "encryptedPart") and _matches(opened, part, "part")):
            raise ProviderError("KSeF: una parte del pacchetto non è intera, o non si decifra. Riprovare.",
                                raw={"referenceNumber": order.reference, "ordinalNumber": part["ordinalNumber"]})
        return opened

    # ── i documenti ────────────────────────────────────────────────────
    def _check_size(self, size: int) -> None:
        """:raises ProviderError: il pacchetto pesa più di quanto se ne vuole in memoria."""
        most = int(self.config.extra.get("export_max_bytes") or _MOST)
        if size > most:
            raise ProviderError(f"KSeF: il pacchetto pesa {size} byte e se ne ammettono {most} "
                                "(extra['export_max_bytes']). Accorciare il periodo con extra['export_days'].")

    def _documents(self, archive: bytes, count: int) -> list[ReceivedDocument]:
        """Le fatture dello ZIP, con ciò che ne dice ``_metadata.json``."""
        files = self._unpacked(archive)
        try:
            told = json.loads(files[_METADATA])
        except (KeyError, ValueError, RecursionError):
            told = None
        items = require_list("KSeF", told if isinstance(told, dict) else {}, "invoices", "ksefNumber")
        if len(items) != count:
            raise ProviderError(f"KSeF: il pacchetto dovrebbe avere {count} fatture e ne elenca {len(items)}.")
        return [_filled(self._entry(item), files) for item in items]

    def _unpacked(self, archive: bytes) -> dict[str, bytes]:
        try:
            with zipfile.ZipFile(io.BytesIO(archive)) as opened:
                entries = opened.infolist()
                self._check_size(sum(entry.file_size for entry in entries))
                return {entry.filename: opened.read(entry) for entry in entries}
        except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, EOFError) as exc:
            raise ProviderError(f"KSeF: il pacchetto non si apre ({type(exc).__name__}).") from exc


def _moment(mark: str) -> datetime:
    """:raises ValueError: non è il ``next`` di un pacchetto."""
    found = parse_time(mark)
    if found is None or found.isoformat() != mark:
        raise ValueError(f"KSeF: after non è il next di un pacchetto: {mark!r}")
    return found


def _matches(content: bytes, part: dict[str, Any], name: str) -> bool:
    return len(content) == part[f"{name}Size"] and _sha256_b64(content) == part[f"{name}Hash"]


def _filled(entry: ReceivedDocument, files: dict[str, bytes]) -> ReceivedDocument:
    """La voce col suo file. Senza, o con un'altra impronta, ``problem`` dice perché."""
    content = files.get(f"{entry.provider_id}.xml")
    if content is None:
        return replace(entry, problem="KSeF: nel pacchetto manca il file di questa fattura.")
    declared = entry.raw.get("invoiceHash")
    if declared and declared != _sha256_b64(content):
        return replace(entry, problem="KSeF: il file nel pacchetto non è intero (la sua impronta non torna).")
    return replace(entry, content=content)


def _not_ready(order: _Order, code: Any, status: Any) -> ProviderError:
    """Perché il pacchetto non c'è."""
    raw = {"referenceNumber": order.reference, "status": status}
    if code == _RUNNING:
        return ProviderUnreachable(
            "KSeF sta ancora preparando il pacchetto. La stessa chiamata, fra qualche minuto, lo ritira.",
            status=STATUS_PENDING, raw=raw, code=code)
    told = (code, read_path(status, "description"), *(read_path(status, "details") or ()))
    said = " ".join(str(one) for one in told if one) or "la risposta non dice a che punto è"
    if code in _AGAIN:
        return ProviderUnreachable(f"KSeF: il pacchetto non è più disponibile: {said}. Riprovare: se ne "
                                   "ordina un altro.", raw=raw, code=code)
    return ProviderError(f"KSeF: il pacchetto non è stato preparato: {said}.", raw=raw, code=code)


def _still_good(exc: Exception) -> bool:
    """L'ordine vale ancora: a fermarsi è stata la rete, un limite, l'accesso o la pazienza."""
    return isinstance(exc, CredentialsRejected | RateLimited | ProviderUnreachable) and (
        read_path(exc.raw, "status.code") in (None, _RUNNING))
