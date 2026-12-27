"""OpusCapita, oggi GEP Business Network: un documento entra con la Upload API.

L'accesso, l'indirizzo e il modulo li descrive la scheda. Qui stanno le due cose che una scheda non sa dire:

* i valori che portano il documento al servizio giusto (``offeringSegment``, ``process``, ``documentType``,
  ``technicalSenderId``) si concordano con GEP, e chi integra li cambia uno per uno;
* l'identificativo del messaggio sta dentro una frase della risposta: «Multipart Message received -
  3fa85f64-5717-4562-b3fc-2c963f66afa6 ( invoice.xml  / application/xml / xml )».

Un 202 «confirms receipt only, not delivery». L'esito è nella Track API, che vuole un accesso suo: dove si chiede e
come vi si ritrova un messaggio non sono pubblicati, e da qui non si legge.

Fonti, lette il 2026-12-26: https://docs.messagesnetwork.com/upload-api e, per i valori da concordare,
https://docs.messagesnetwork.com/documentation/messaging/upload-api.
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from ...errors import OutcomeUnknown, ProviderConfigError
from ...formats.base import RenderedDocument
from ...models import Invoice
from .._http import json_answer, require_receipt
from ..base import SubmissionResult, TransportConfig
from ..environment import Environment
from ..generic_hub import GenericHubTransport

__all__ = ["OpusCapitaTransport"]

_MESSAGE = re.compile(r"\breceived - (\S+) \(")


class OpusCapitaTransport(GenericHubTransport):
    """La Upload API di GEP Business Network."""

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        with self._late:
            self._require_known_login()

    def _require_known_login(self) -> None:
        """In prova si entra dall'accesso pubblicato. Quello di produzione non lo è: scritto lì per sbaglio si
        riconosce solo dagli indirizzi che ha dato chi chiama.

        :raises ProviderConfigError: è un altro, e l'indirizzo dell'API è quello pubblicato, o è uno dell'account
            di produzione.
        """
        extra, preset = self.config.extra, self.preset
        if preset is None or self._gate.environment is not Environment.SANDBOX:
            return
        typed = _bare(extra.get("sandbox_auth_url"))
        if typed in ("", preset.sandbox_auth_url):
            return
        if self.base == preset.sandbox_url:
            raise ProviderConfigError(f"{self.name}: extra['sandbox_auth_url'] non è l'accesso di prova che GEP "
                                      "pubblica. Un altro vale solo insieme al suo sandbox_base_url.")
        if typed in (_bare(self._gate._account_url), _bare(extra.get("auth_url"))):
            raise ProviderConfigError(f"{self.name}: extra['sandbox_auth_url'] è un indirizzo dell'account di "
                                      "produzione (base_url o extra['auth_url']): lì non si prova.")

    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        return await super()._send(method, path, token, {"explain": _said, **sent})

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Carica il file. GEP lo elabora dopo.

        :raises OutcomeUnknown: la risposta non dice che il file è arrivato.
        """
        invoice.validate()
        self._late.tell()
        answer = await self._call("POST", self._place(self._document_type(rendered, invoice)),
                                  **self._upload(rendered, invoice))
        found = _MESSAGE.search(str(answer.get("description") or ""))
        provider_id = require_receipt(self.name, answer, found[1] if found else None)
        if answer.get("status") != "OK":
            raise OutcomeUnknown(f"{self.name}: la risposta non dice che il file è arrivato. Chiedere a GEP prima di "
                                 "ritrasmettere.", raw=answer)
        return self._submitted(rendered, provider_id, answer, "File arrivato a GEP Business Network, che lo elabora "
                                                              "dopo: l'esito è nel portale o nella Track API")

    def _place(self, document_type: str) -> str:
        """L'indirizzo, coi valori di instradamento."""
        extra = self.config.extra
        path = self._path("upload_path", "", document_type=document_type, process=str(extra.get("process") or ""),
                          offering_segment=str(extra.get("offering_segment") or ""))
        key = str(extra.get("implementation_key") or "")
        return f"{path}&implementationKey={quote(key, safe='')}" if key else path


def _bare(address: Any) -> str:
    """Un indirizzo come si confronta con un altro."""
    return str(address or "").strip().rstrip("/").lower()


def _said(resp: Any) -> str:
    """Il motivo di un rifiuto: ``{"status": "Error", "description": "Unauthorized"}``."""
    return str((json_answer(resp) or {}).get("description") or "")
