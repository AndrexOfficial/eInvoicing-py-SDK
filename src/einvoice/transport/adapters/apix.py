"""Finago Apix: uno ZIP con una PUT firmata, l'esito nella risposta, ciò che arriva.

Il contratto sta nelle pagine del loro wiki, lette il 2026-12-26:
https://wiki.apix.fi/rest-api-for-external-usage per le chiamate,
https://wiki.apix.fi/sha-256-usage-in-apix-webservices-api per la firma e
https://wiki.apix.fi/response-message-structure per le risposte.

* Ogni richiesta è firmata nell'indirizzo: i valori dei parametri e la chiave, uniti con «+»,
  passano per SHA-256. La chiave (TransferKey) non viaggia mai.
* Una risposta è in XML e ha sempre stato 200: l'esito sta in ``Status`` e nelle ultime due cifre
  di ``StatusCode``. Un documento respinto può stare anche dentro una risposta «OK».
* Una chiamata per rileggere lo stato, o per cercare un invio, non è pubblicata.
* Ciò che arriva sta su un altro indirizzo. L'elenco dà di ogni documento anche la chiave per
  scaricarlo (StorageKey): resta in memoria, e se manca si rilegge l'elenco.

``extra["software"]`` ed ``extra["software_version"]`` sono il nome e la versione dell'interfaccia
che chi scrive il programma concorda con Apix: senza, un documento non parte.
``extra["terminal_url"]`` è l'indirizzo di ciò che arriva, quando non è quello pubblicato.
"""
from __future__ import annotations

import hashlib
import io
import zipfile
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from ..._clock import start_of
from ...errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
)
from ...formats.base import RenderedDocument
from ...models import Invoice
from ...naming import safe_filename, storable_name
from .._fields import read_path, xml_fields
from .._http import request_json, require_tls
from .._hub_inbound import on_day
from ..base import STATUS_REJECTED, SubmissionResult, TransportConfig
from ..generic_hub import GenericHubTransport, require_identifier
from ..inbound import ReceivedDocument, ReceivedPage

if TYPE_CHECKING:
    from ..presets.model import ProviderPreset

__all__ = ["ApixTransport"]

_TERMINAL, _TEST_TERMINAL = "https://terminal.apix.fi", "https://test-terminal.apix.fi"
_LIST, _DOWNLOAD = "/list2", "/download"
#: Le ultime due cifre di ``StatusCode`` che dicono di chi è il problema. Le altre (credito
#: finito, contratto che manca) sono dell'account, e il testo di Apix lo spiega.
_REFUSED: dict[str, type[ProviderError]] = {"04": CredentialsRejected}
#: Per un invio: contenuto non valido, richiesta malformata, guasto interno.
_REFUSED_SENDING: dict[str, type[ProviderError]] = {
    **_REFUSED, "01": DocumentRejected, "12": DocumentRejected, "99": OutcomeUnknown}
#: ``StorageStatus`` di un documento che Apix sta ancora scrivendo, già preso, da cancellare.
_BEING_WRITTEN, _TAKEN, _LEAVING = "NEW", "RECEIVED", "DELETED"
#: Quanti documenti porta un elenco.
_LISTED = 500


class ApixTransport(GenericHubTransport):
    """La Rest API di Apix."""

    production_urls = (_TERMINAL,)
    sandbox_urls = (_TEST_TERMINAL,)

    @classmethod
    def simulator_credentials(cls, config: TransportConfig, preset: ProviderPreset | None) -> dict[str, Any]:
        """Nel simulatore anche l'interfaccia ha un nome di comodo."""
        return {**super().simulator_credentials(config, preset), "software": "simulator", "software_version": "1.0"}

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        self._terminal = self.base
        #: StorageID → StorageKey, dell'ultimo elenco letto.
        self._keys: dict[str, str] = {}
        with self._late:
            if not (self.config.username and self.config.password):
                raise ProviderConfigError(
                    f"{self.name}: servono 'username' (il TransferID) e 'password' (il TransferKey)")
            self._terminal = self._receiving_at()

    def _receiving_at(self) -> str:
        """Dove sta ciò che arriva. Con la forma della 0.12 lo decide l'indirizzo dell'API."""
        legacy = self._gate.legacy
        trying = legacy and self.preset is not None and self.base == self.preset.sandbox_url
        found = self.route(self.config.extra.get("terminal_url"), live=_TEST_TERMINAL if trying else _TERMINAL,
                           test=None if legacy else _TEST_TERMINAL, field="terminal_url")
        return str(found).rstrip("/")

    # ── le chiamate firmate ────────────────────────────────────────────
    async def _signed(self, method: str, path: str, values: dict[str, str], key: str = "", **sent: Any) -> dict:
        """Una chiamata con la firma. ``values`` sono i parametri nell'ordine in cui si firmano,
        prima dell'istante; ``key`` è la chiave, se non è il TransferKey."""
        self._late.tell()
        signed = {**values, "t": self._now().strftime("%Y%m%d%H%M%S")}
        text = "+".join([*signed.values(), key or str(self.config.password)])
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return await self._call(method, path, params={**signed, "d": f"SHA-256:{digest}"}, **sent)

    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        """Senza le intestazioni dell'accesso, che porterebbero il TransferKey. I parametri
        restano fuori dall'indirizzo che un errore mostra."""
        base = self._terminal if path in (_LIST, _DOWNLOAD) else self.base
        url, marked = self._gate.marked(f"{base}{path}", {"read": _answer, "explain": _explained, **sent})
        require_tls(url)
        return await request_json(method, url, timeout=self.config.timeout, wire=self.wire, **marked)

    @property
    def _owner(self) -> dict[str, str]:
        return {"TraID": str(self.config.username)}

    def _told(self, answer: dict[str, Any], *, sending: bool = False) -> list[dict[str, str]]:
        """I valori di una risposta riuscita, un dizionario per gruppo.

        :raises ProviderError: la risposta è un «no», o non è di Apix.
        """
        status, code = answer.get("status"), str(answer.get("code") or "")
        if status == "OK":
            return list(answer["groups"])
        if status != "ERR":
            if sending:
                raise OutcomeUnknown(
                    f"{self.name}: la risposta all'invio non è quella dell'API. Il documento potrebbe essere "
                    "arrivato: verificare prima di ritrasmettere.", raw={"body": str(answer.get("_raw_text"))[:1000]})
            # Il testo non si riporta: qui una risposta tagliata può portare una chiave.
            raise ProviderError(f"{self.name}: la risposta non è quella dell'API. Controllare l'indirizzo.")
        kind = (_REFUSED_SENDING if sending else _REFUSED).get(code[-2:], ProviderError)
        doubt = ". Il documento potrebbe essere arrivato: verificare prima di ritrasmettere" if (
            kind is OutcomeUnknown) else ""
        raise kind(f"{self.name}: {answer['text'] or 'richiesta rifiutata'} (StatusCode {code or 'assente'}){doubt}",
                   raw={name: answer[name] for name in ("status", "code", "text")}, code=code or None)

    async def check_access(self) -> bool:
        """I dati dell'azienda. La risposta ripete anche il TransferKey: non se ne tiene niente."""
        self._told(await self._signed("GET", "/getcompanyinfo", self._owner))
        return True

    # ── l'invio ────────────────────────────────────────────────────────
    def _interface(self) -> dict[str, str]:
        """Il nome e la versione dell'interfaccia, concordati con Apix."""
        extra = self.config.extra
        found = {"soft": str(extra.get("software") or ""), "ver": str(extra.get("software_version") or "")}
        if not all(found.values()):
            raise ProviderError(
                f"{self.name}: per inviare servono extra['software'] ed extra['software_version'], il nome e la "
                "versione dell'interfaccia concordati con Apix. Il documento non è partito.")
        return found

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Manda il documento in uno ZIP. L'immagine in PDF, se manca, la fa Apix."""
        invoice.validate()
        self._late.tell()
        answer = await self._signed("PUT", "/invoices", {**self._interface(), **self._owner}, content=_zipped(rendered),
                                    headers={"Content-Type": "application/octet-stream"})
        groups = self._told(answer, sending=True)
        batch: dict[str, str] = next((group for group in groups if "BatchID" in group), {})
        notes = "; ".join(filter(None, (group.get("ValidateText") for group in groups)))
        refused = _count(batch, "RejectedDocument") or batch.get("AcceptedDocument") == "0" or any(
            group.get("RejectedDocumentID") for group in groups)
        if refused and not batch.get("BatchID"):
            raise DocumentRejected(f"{self.name}: documento respinto: {notes or 'il motivo non è detto'}", raw=answer)
        on_paper = _count(batch, "Letters") and not _count(batch, "NetworkedInvoices")
        result = self._submitted(rendered, batch.get("BatchID") or None, answer, ". ".join(filter(None, (
            f"Documento preso in carico da {self.name}", "Parte per posta, su carta" if on_paper else "", notes))))
        if refused:
            result.status, result.message = STATUS_REJECTED, notes or "Respinto da Apix, che non dice il motivo"
        return require_identifier(result, legacy=self._gate.legacy)

    # ── ciò che arriva ─────────────────────────────────────────────────
    async def _stored(self) -> list[dict[str, str]]:
        """I documenti dell'elenco. Le chiavi per scaricarli si tengono da parte."""
        answer = await self._signed("GET", _LIST, self._owner)
        if answer.get("status") == "ERR" and str(answer.get("code"))[-2:] == "05":
            return []  # «No data available»
        found = [group for group in self._told(answer) if group]
        if not all(map(_storage_id, found)):
            raise ProviderError(f"{self.name}: un documento ricevuto è senza identificativo (StorageID).")
        self._keys = {_storage_id(group): group.get("StorageKey", "") for group in found}
        return [{name: value for name, value in group.items() if name != "StorageKey"} for group in found]

    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Il mese in corso e quello prima, in una pagina sola. Di quando è arrivato un documento
        Apix dice il giorno e non l'ora: sta in ``raw["CreatedDate"]``."""
        stored = await self._stored()
        documents = [self._listed(group) for group in stored
                     if group.get("StorageStatus") not in (_BEING_WRITTEN, _LEAVING)]
        if since is not None:
            first = start_of(since).date()
            documents = [document for document in documents
                         if (on_day(document.raw.get("CreatedDate")) or date.max) >= first]
        return ReceivedPage(self.name, documents, message=" ".join(self._left_out(stored, since)))

    def _listed(self, group: dict[str, str]) -> ReceivedDocument:
        return ReceivedDocument(
            self.name, _storage_id(group), sender=group.get("SenderVAT") or group.get("SenderName") or None,
            number=group.get("DocumentID") or None, issued_on=on_day(group.get("DocumentDate")),
            confirmed=group.get("StorageStatus") == _TAKEN, raw=group)

    def _left_out(self, stored: list[dict[str, str]], since: date | datetime | None) -> Iterator[str]:
        """Che cosa l'elenco non porta."""
        month = self._now().date().replace(day=1)
        first = (month - timedelta(days=1)).replace(day=1)
        if since is None or start_of(since).date() < first:
            yield f"{self.name} elenca il mese in corso e quello prima: dal {first:%d/%m/%Y}."
        if len(stored) >= _LISTED:
            yield (f"L'elenco si ferma a {_LISTED} documenti e lascia fuori per primi quelli già presi: "
                   "qui possono mancarne.")
        for status, why in ((_BEING_WRITTEN, "ancora in preparazione, da leggere più tardi"),
                            (_LEAVING, "già segnati per la cancellazione")):
            number = sum(group.get("StorageStatus") == status for group in stored)
            if number:
                yield f"Documenti {why}: {number}."

    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        """L'archivio del documento, con l'immagine in PDF e gli allegati. Resta da prendere."""
        content = await self._downloaded_file(provider_id, taken="no")
        name = safe_filename(provider_id, suffix=".zip" if content.startswith(b"PK") else ".xml", fallback="documento")
        return ReceivedDocument(self.name, provider_id, content=content, filename=storable_name(name))

    async def confirm_received(self, provider_id: str) -> None:
        """Segna il documento come preso. Apix lo fa solo mentre lo scarica, quindi si riscarica."""
        await self._downloaded_file(provider_id, taken="yes")

    async def _downloaded_file(self, provider_id: str, *, taken: str) -> bytes:
        """Senza ``markreceived`` Apix lo segnerebbe come preso: qui si dice sempre."""
        answer = await self._signed("GET", _DOWNLOAD, {"markreceived": taken, "SID": provider_id},
                                    await self._storage_key(provider_id), read=_as_file)
        if not answer["_content"].strip():
            raise ProviderError(f"{self.name}: la risposta è vuota. Apix risponde così quando l'identificativo o la "
                                "firma non vanno bene.")
        return self._content(answer, "")

    async def _storage_key(self, provider_id: str) -> str:
        """La chiave di un documento, che solo l'elenco dice."""
        if not self._keys.get(provider_id):
            await self._stored()
        found = self._keys.get(provider_id)
        if not found:
            raise ProviderError(f"{self.name}: questo documento non è nell'elenco, che porta il mese in corso e "
                                "quello prima. Uno più vecchio si chiede ad Apix, che lo tiene tre mesi.")
        return found


# ── leggere e scrivere ─────────────────────────────────────────────────


def _zipped(rendered: RenderedDocument) -> bytes:
    """Lo ZIP col solo documento: lo stesso documento dà sempre gli stessi byte."""
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(zipfile.ZipInfo(rendered.filename), rendered.content, zipfile.ZIP_DEFLATED)
    return packed.getvalue()


def _as_file(resp: Any) -> dict[str, Any]:
    return {"_content": resp.content}


def _each(value: Any) -> list[Any]:
    """In XML un elenco di uno solo è un elemento, e uno vuoto un testo vuoto."""
    return value if isinstance(value, list) else [value] if value else []


def _text(value: Any) -> str:
    """Il testo di un elemento, che accanto può avere degli attributi."""
    return str((value.get("_text") if isinstance(value, dict) else value) or "")


def _values(group: Any) -> dict[str, str]:
    """I ``Value`` di un gruppo, per nome. Uno ripetuto si legge di seguito."""
    found: dict[str, str] = {}
    for value in _each(group.get("Value") if isinstance(group, dict) else None):
        if isinstance(value, dict) and value.get("type"):
            name = str(value["type"])
            found[name] = "; ".join(filter(None, (found.get(name), _text(value))))
    return found


def _answer(resp: Any) -> dict[str, Any] | None:
    """Una risposta di Apix, o ``None`` se è altro."""
    told = xml_fields(resp.content)
    if told is None or not _text(told.get("Status")):
        return None
    return {"status": _text(told["Status"]).upper(), "code": _text(told.get("StatusCode")),
            "text": next(filter(None, map(_text, _each(told.get("FreeText")))), ""),
            "groups": [_values(group) for group in _each(read_path(told, "Content.Group"))]}


def _explained(resp: Any) -> str:
    """Il motivo di un errore del protocollo, se è scritto come le altre risposte."""
    return str((_answer(resp) or {}).get("text") or "")


def _count(group: dict[str, str], name: str) -> int:
    text = group.get(name, "")
    return int(text) if text.isdigit() else 0


def _storage_id(group: dict[str, str]) -> str:
    """La pagina lo scrive in due modi: ``StorageID`` nell'esempio, ``StorageId`` nella tabella."""
    return group.get("StorageID") or group.get("StorageId") or ""
