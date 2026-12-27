"""L'esportazione a pacchetti del KSeF simulato.

``POST /invoices/exports`` e ``GET /invoices/exports/{referenceNumber}``, dall'OpenAPI
2.11.1 letta il 2026-12-26. Il contenuto è quello del momento dell'ordine: uno ZIP con un
file per fattura e ``_metadata.json``, tagliato in parti, ognuna cifrata con la chiave
arrivata con l'ordine. È pronto dopo un passo dei tempi della rete (``step``).

Le parti stanno su un altro host, a un indirizzo firmato che scade e non vuole il token.
Qui sono di 2 KB invece di 50 MB: anche un pacchetto piccolo ne ha più d'una.

Non è scritto, e qui è nostro: quanto dura un pacchetto (un giorno), come risponde l'host
delle parti a un indirizzo scaduto, e che rifiuta chi gli manda il token.
"""
from __future__ import annotations

import hashlib
import io
import json
import zipfile
from base64 import b64encode
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from ...transport._address import SIMULATOR_DOMAIN
from ..model import SimRequest, SimResponse, json_response, xml_response
from ..network import SimulatedNetwork
from ..scenarios import Plan
from .base import keep
from .ksef_keys import aes_seal, read_encryption, sha256_base64
from .ksef_repository import AHEAD, KsefRepository, Search
from .ksef_words import gone

__all__ = ["KsefExports"]

#: ``InvoiceExportStatusResponse.status``: codice → testo.
_STATUS = {
    100: "Eksport faktur w toku",
    200: "Eksport faktur zakończony sukcesem",
    210: "Eksport faktur wygasł i nie jest już dostępny do pobrania",
    415: "Błąd odszyfrowania dostarczonego klucza",
    420: "Zakres filtrowania wykracza poza dostępny zakres danych",
}
_CONCURRENT = 10
#: Quanto resta un pacchetto, e poi il suo stato.
_PACKAGE_LIFE, _STATUS_LIFE = timedelta(days=1), timedelta(days=7)
#: Nell'esempio dell'OpenAPI un indirizzo vale mezz'ora.
_LINK_LIFE = timedelta(minutes=30)
#: Quanto ci vuole coi tempi veri: la documentazione non lo dice.
_NOMINAL = timedelta(minutes=1)
_SUFFIX = ".zip.aes"


@dataclass
class _Export:
    """Un pacchetto ordinato."""

    nip: str
    ready: datetime
    code: int
    package: dict[str, Any] | None = None
    #: Le parti: in chiaro, per misura e impronta, e come viaggiano.
    parts: list[tuple[bytes, bytes]] = field(default_factory=list)


def _zipped(files: dict[str, bytes]) -> bytes:
    """Lo stesso contenuto dà sempre gli stessi byte."""
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            entry = zipfile.ZipInfo(name)
            entry.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(entry, content)
    return packed.getvalue()


class KsefExports:
    """L'ordine di un pacchetto, il suo stato, le sue parti."""

    #: Quante fatture stanno in un pacchetto, e quanto è grande una parte.
    most, part_size = 10_000, 2 * 1024

    def __init__(self, network: SimulatedNetwork, repository: KsefRepository,
                 refuse: Callable[..., SimResponse], reference: Callable[[str], str]) -> None:
        self._network = network
        self._repository = repository
        self._refuse = refuse
        self._reference = reference
        self._known: dict[str, _Export] = {}

    # ── l'ordine ──────────────────────────────────────────────────────
    def order(self, request: SimRequest, nip: str, plan: Plan) -> SimResponse:
        fields, now = request.json_object(), self._network.now()
        opened = read_encryption(fields.get("encryption"), self._refuse)
        if isinstance(opened, SimResponse):
            return opened
        filters = fields.get("filters")
        search = self._repository.read_search(filters if isinstance(filters, dict) else {})
        if search is None or fields.get("compressionType") not in (None, "Zip"):
            return self._refuse(21405, "filters: subjectType, istanti col fuso, 100 giorni al massimo. "
                                       "Simulator: compressionType solo Zip.")
        if sum(one.nip == nip and one.ready > now for one in self._known.values()) >= _CONCURRENT:
            return self._refuse(21182, "Dla uwierzytelnionego podmiotu w bieżącym kontekście osiągnięto maksymalny "
                                       f"limit {_CONCURRENT} równoczesnych eksportów faktur. Spróbuj ponownie później.")
        export = _Export(nip, now + (_NOMINAL if plan.step is None else plan.step), 200)
        key, iv = opened
        if key is None:
            export.code = 415
        elif search.start > search.end == search.complete:
            export.code = 420
        else:
            self._fill(export, search, key, iv, only_metadata=fields.get("onlyMetadata") is True)
        reference = self._reference("EH")
        keep(self._known, reference, export)
        return json_response({"referenceNumber": reference}, 201)

    def _fill(self, export: _Export, search: Search, key: bytes, iv: bytes, *, only_metadata: bool) -> None:
        found = self._repository.found(search)
        kept, cut = found[:self.most], len(found) > self.most
        files = {} if only_metadata else {f"{entry.number}.xml": entry.content for entry in kept}
        told = json.dumps({"invoices": [entry.told() for entry in kept]}, ensure_ascii=False)
        archive = _zipped({**files, "_metadata.json": told.encode()})
        plain = [archive[start:start + self.part_size] for start in range(0, len(archive), self.part_size)]
        export.parts = [(piece, aes_seal(piece, key, iv)) for piece in plain]
        # Le altre due date ci sono solo per una ricerca su quelle.
        name = {"PermanentStorage": "lastPermanentStorageDate", "Invoicing": "lastInvoicingDate",
                "Issue": "lastIssueDate"}[search.kind]
        last = kept[-1].date_of(search.kind) if cut else None
        export.package = {
            "invoiceCount": len(kept), "size": len(archive), "isTruncated": cut, "compressionType": "Zip",
            "permanentStorageHwmDate": search.reached,
            **({name: last.date().isoformat() if search.kind == "Issue" else last.isoformat()} if last else {})}

    # ── lo stato ──────────────────────────────────────────────────────
    def state(self, request: SimRequest, nip: str) -> SimResponse:
        reference, now = request.segments[-1], self._network.now()
        export = self._known.get(reference)
        if export is None or export.nip != nip:
            return self._refuse(21175)
        if now - export.ready > _STATUS_LIFE:
            return gone(now)
        expires = export.ready + _PACKAGE_LIFE
        code = 100 if now < export.ready else 210 if export.package and now > expires else export.code
        answer: dict[str, Any] = {"status": {
            "code": code, "description": _STATUS[code], "details": [AHEAD] if code == 420 else None}}
        if code == 200 and export.package:
            answer |= {"completedDate": export.ready.isoformat(), "packageExpirationDate": expires.isoformat(),
                       "package": {**export.package, "parts": self._parts(request, reference, export, now)}}
        return json_response(answer)

    def _parts(self, request: SimRequest, reference: str, export: _Export, now: datetime) -> list[dict[str, Any]]:
        """Le parti, con indirizzi nuovi a ogni lettura."""
        host = f"http://{request.host}"  # il simulatore dietro una porta: le parti le dà lui
        if request.host.endswith(SIMULATOR_DOMAIN):
            host = f"https://ksef-api-storage.{SIMULATOR_DOMAIN}"
        until = now + _LINK_LIFE
        told = []
        for number, (plain, sealed) in enumerate(export.parts, 1):
            name = f"{reference}-{number:03d}{_SUFFIX}"
            query = urlencode({"se": until.isoformat(), "signature": self._signature(name, until.isoformat())})
            told.append({
                "ordinalNumber": number, "partName": name, "method": "GET",
                "url": f"{host}/storage/00/{reference.lower()}/invoice-part/{name}?{query}",
                "partSize": len(plain), "partHash": sha256_base64(plain),
                "encryptedPartSize": len(sealed), "encryptedPartHash": sha256_base64(sealed),
                "expirationDate": until.isoformat()})
        return told

    def _signature(self, name: str, until: str) -> str:
        return b64encode(hashlib.sha256(f"{id(self)}:{name}:{until}".encode()).digest()).decode("ascii")

    # ── le parti ──────────────────────────────────────────────────────
    def part(self, request: SimRequest) -> SimResponse:
        """Una parte cifrata, a chi ha l'indirizzo giusto."""
        name, until = request.segments[-1], request.query.get("se", "")
        if request.header("Authorization"):
            return _storage_error(400, "InvalidAuthenticationInfo", "Simulator: qui il token non si manda.")
        if request.query.get("signature") != self._signature(name, until) or (
                datetime.fromisoformat(until) < self._network.now()):
            return _storage_error(403, "AuthenticationFailed", "Signature did not match, or it has expired.")
        reference, _, number = name.removesuffix(_SUFFIX).rpartition("-")
        sealed = self._known[reference].parts[int(number) - 1][1]
        return SimResponse(200, {"Content-Type": "application/octet-stream",
                                 "x-ms-meta-hash": sha256_base64(sealed)}, sealed)


def _storage_error(status: int, code: str, message: str) -> SimResponse:
    return xml_response(f'<?xml version="1.0" encoding="utf-8"?><Error><Code>{code}</Code>'
                        f"<Message>{message}</Message></Error>", status, mime="application/xml")
