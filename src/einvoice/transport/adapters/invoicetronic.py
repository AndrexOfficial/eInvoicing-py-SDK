"""Invoicetronic: di quale azienda sono le fatture ricevute, e i file delle notifiche di SdI.

L'invio, lo stato, la ricerca per nome, l'elenco e il file di una fattura ricevuta sono le
chiamate del preset. Qui c'è ciò che ha una forma sua:

* l'elenco si restringe col numero che Invoicetronic ha dato all'azienda. Da una partita IVA o
  da un codice fiscale lo si chiede a ``/company``;
* un invio ha più aggiornamenti (``/update``), e ogni notifica di SdI ha il suo file.

Scaricare una fattura la segna come letta: l'elenco si chiede senza il contenuto. Le letture sono
500 di fila e poi 180 al minuto: ``received`` aspetta il suo turno. Le pagine, lette il
2026-12-26: https://invoicetronic.com/en/docs/polling/, https://invoicetronic.com/en/docs/notifiche/,
https://invoicetronic.com/en/docs/ratelimiting/ e, per i campi,
https://github.com/invoicetronic/python-sdk/tree/main/docs.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime
from typing import Any, ClassVar
from urllib.parse import quote

from ...errors import ProviderError
from ...naming import safe_filename, storable_name
from .._fields import identifier
from .._hub_inbound import _suffix, moment
from .._paced_reading import PacedReading
from ..inbound import Evidence, ReceivedPage
from ..presets.facts import EvidenceShape
from ._intermediary import ItalianIntermediary

__all__ = ["InvoicetronicTransport"]

#: Il numero di un'azienda in Invoicetronic. Undici cifre sono una partita IVA.
_NUMBER = re.compile(r"\d{1,10}")
#: L'aggiornamento che non viene da una notifica di SdI, e come si dice che il file non c'è.
_SENT, _NO_FILE = "Inviato", "notification_not_available"


class InvoicetronicTransport(PacedReading, ItalianIntermediary):
    """Invoicetronic, con le fatture ricevute e i file delle notifiche."""

    company_parameter = "company_id"
    _longest_wait: ClassVar[float] = 60.0
    #: Il numero dell'azienda, una volta trovato.
    _number: str = ""

    # ── di quale azienda ───────────────────────────────────────────────
    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        if self.config.company_id and not self._number and not self._own("inbox"):
            self._number = await self._company_number()
        return await super().list_received(after=after, since=since, limit=limit)

    def _company(self) -> str:
        return self._number

    async def _company_number(self) -> str:
        """Il numero dell'azienda di ``company_id``.

        :raises ProviderError: non è fra le aziende dell'account, e finché non c'è le sue fatture
            non arrivano; oppure sono più d'una, e l'elenco ne prende una.
        """
        written = (self.config.company_id or "").strip()
        if _NUMBER.fullmatch(written):
            return written
        found = {number for tax_id in self._tax_ids() for number in await self._companies(tax_id)}
        if len(found) == 1:
            return found.pop()
        raise ProviderError(f"{self.name}: 'company_id' è di più aziende, e l'elenco ne prende una per volta."
                            if found else
                            f"{self.name}: l'azienda di 'company_id' non è fra quelle dell'account. Finché non è "
                            "registrata le sue fatture restano in attesa.")

    async def _companies(self, tax_id: str) -> set[str]:
        """I numeri delle aziende con quella partita IVA o quel codice fiscale. ``vat`` è
        scritta col prefisso del paese, ``fiscal_code`` senza."""
        for text in (f"IT{tax_id}", tax_id) if tax_id.isdigit() else (tax_id,):
            answer = await self._call("GET", f"/company?q={text}")
            found = {identifier(company.get("id")) for company in self._listed(answer, "le aziende dell'account")
                     if tax_id in _tax_ids_of(company)}
            if found:
                return {number for number in found if number}
        return set()

    def _listed(self, answer: dict[str, Any], what: str) -> list[dict[str, Any]]:
        listed = answer.get("data")
        if not isinstance(listed, list):
            raise ProviderError(f"{self.name}: la risposta non porta {what}.", raw=answer)
        return [item for item in listed if isinstance(item, dict)]

    # ── le prove di una fattura inviata ────────────────────────────────
    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """Le notifiche di SdI di un invio, ognuna col suo file. Un aggiornamento senza file,
        come l'invio stesso, si salta."""
        shape = self._required("evidence", EvidenceShape, "evidence")
        if self._own("evidence"):
            return await super().fetch_evidence(provider_id)
        answer = await self._call("GET", f"/update?send_id={quote(provider_id, safe='')}")
        told = [update for update in self._listed(answer, "gli aggiornamenti della fattura")
                if update.get("state") != _SENT]
        proofs = [await self._notification(provider_id, shape, update) for update in told]
        return [proof for proof in proofs if proof is not None]

    async def _notification(self, provider_id: str, shape: EvidenceShape, update: dict[str, Any]) -> Evidence | None:
        """Il file di un aggiornamento; ``None`` se Invoicetronic dice che non ce l'ha."""
        key = identifier(update.get("id"))
        if key is None:
            raise ProviderError(f"{self.name}: un aggiornamento è senza identificativo.", raw=update)
        try:
            answer = await self._file(self._at(shape.path, key), "", shape.file_accept)
        except ProviderError as exc:
            if _without_file(exc):
                return None
            raise
        content = self._content(answer, "")
        name = str(answer.get("_filename") or "") or safe_filename(key, suffix=_suffix(content), fallback="notifica")
        return Evidence(self.name, provider_id, shape.kind, content, filename=storable_name(name),
                        at=moment(update.get("last_update")), raw=update)


def _tax_ids_of(company: dict[str, Any]) -> set[str]:
    """Partita IVA e codice fiscale di un'azienda, senza il prefisso del paese."""
    return {str(company.get(name) or "").upper().removeprefix("IT") for name in ("vat", "fiscal_code")}


def _without_file(exc: ProviderError) -> bool:
    """Il 404 di una notifica senza file. Senza ``code`` l'aggiornamento non esiste."""
    if exc.raw.get("status_code") != 404:
        return False
    try:
        told = json.loads(exc.raw.get("body") or "")
    except ValueError:
        return False
    return isinstance(told, dict) and told.get("code") == _NO_FILE
