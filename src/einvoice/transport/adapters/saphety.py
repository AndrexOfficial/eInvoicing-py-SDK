"""Saphety Invoice Network (Sovos): la rete portoghese della fattura elettronica.

L'invio è la chiamata del preset. Qui c'è ciò che ha una forma sua:

* lo stato si legge in due posti: la richiesta d'invio dice se il file è entrato nella rete,
  l'archivio dice se è arrivato a chi lo deve ricevere;
* i documenti ricevuti si cercano con una POST, e scaricarne uno lo segna come consegnato;
* un «no» può arrivare con un 200, col campo ``IsValid`` falso.

Le pagine, lette il 2026-12-26, sotto
https://dcn-solution.saphety.com/Dcn.Sandbox.Client/assets/api-docs/notebooks/:
country-format-async-request, get-document, get-document-status-transitions, get-document-formats,
search-inbound-electronic-invoices, receive-electronic-invoices, set-inbound-document-status.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from ..._clock import start_of
from ...errors import CredentialsRejected, ProviderError
from ...formats.base import RenderedDocument
from ...models import Invoice
from ...naming import safe_filename
from .._document import document_in
from .._fields import identifier, read_path, strings_at
from .._http import require_api
from .._hub_inbound import _suffix
from ..base import (
    STATUS_ACCEPTED,
    STATUS_DELIVERED,
    STATUS_NOT_DELIVERED,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
    STATUS_UNKNOWN,
    SubmissionResult,
    TransportStatus,
)
from ..generic_hub import GenericHubTransport
from ..inbound import Evidence, ReceivedDocument, ReceivedPage
from ..presets.facts import EvidenceShape, InboxShape
from ._answered import require_taken
from ._links import linked_file
from ._reading import read_again
from ._replies import require_identifier

__all__ = ["SaphetyTransport"]

#: Dove la richiesta d'invio dice con quale identificativo la fattura è nell'archivio.
_ARCHIVED_AS = "Data.OutboundFinancialDocumentId"
_ARCHIVED = "/api/OutboundFinancialDocument/{id}"
_TRANSITIONS = "/api/OutboundFinancialDocument/statusTransitions/{id}"

#: Una fattura che non va al sistema di chi riceve (``IntegrationStatus``) può andargli per e-mail
#: (``NotificationStatus``): allora conta questa.
_NOT_INTEGRATED = "NotIntegrated"
_BY_EMAIL = {"Sent": STATUS_SUBMITTED, "Delivered": STATUS_DELIVERED, "Read": STATUS_DELIVERED,
             "NoEmails": STATUS_NOT_DELIVERED, "Error": STATUS_NOT_DELIVERED}
#: Gli stati di cui la cronologia dice di più: perché no, o che «ricevuta» è un'approvazione.
_EXPLAINED = frozenset({"Received", "Rejected", "Error"})
#: Lo stato di un documento ricevuto finché nessuno lo ha scaricato.
_NEW = "Not_Sent"
#: I file dell'archivio, prima quello firmato.
_FORMATS = ("signed", "final", "ubl21", "pdf")


class SaphetyTransport(GenericHubTransport):
    """L'API di Saphety Invoice Network."""

    async def _call(self, method: str, path: str, **sent: Any) -> dict:
        """Una chiamata. ``IsValid`` falso è un errore anche con un 200; quello di un invio lo legge
        ``transmit``."""
        await self._signed_in()
        answer = await super()._call(method, path, **sent)
        sending = method == "POST" and sent.get("document", True)
        if answer.get("IsValid") is False and not sending:
            raise ProviderError(f"{self.name}: {_errors(answer)}", raw=answer)
        if method == "PATCH":
            require_taken(self.name, answer, answer.get("IsValid"))
        return answer

    async def check_access(self) -> bool:
        await self._signed_in()
        return self._access.signs_in

    async def _signed_in(self) -> None:
        """Il token c'è.

        :raises CredentialsRejected: Saphety non riconosce chi entra, e lo dice con un 200.
        """
        self._late.tell()
        try:
            await self._access.token()
        except ProviderError as exc:
            if exc.raw.get("IsValid") is not False:
                raise
            raise CredentialsRejected(f"{self.name}: accesso rifiutato: {_errors(exc.raw)}", raw=exc.raw) from None

    def _document_type(self, rendered: RenderedDocument, invoice: Invoice) -> str:
        """La parola per il tipo di documento, che sta nell'indirizzo."""
        kind = document_in(rendered, invoice).document_type
        words = self.config.extra.get("document_types") or {}
        special = "debit_note" if kind.uncl1001 == "383" else (
            "simplified_invoice" if kind.is_simplified and not kind.is_credit_note else "")
        return str(words.get(special) or super()._document_type(rendered, invoice))

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Manda il documento. Una risposta senza l'identificativo della richiesta lascia il dubbio
        (``OutcomeUnknown``)."""
        return require_identifier(await super().transmit(rendered, invoice), legacy=self._gate.legacy)

    # ── lo stato e le prove ────────────────────────────────────────────
    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """Lo stato: quello della richiesta finché il file non è nella rete, poi quello
        dell'archivio."""
        told = await super().fetch_status(provider_id)
        archived_as = identifier(read_path(told.raw, _ARCHIVED_AS))
        if told.status == STATUS_REJECTED or archived_as is None:
            return told
        answer = await self._call("GET", self._path("", _ARCHIVED, id=archived_as))
        document = answer.get("Data")
        if not isinstance(document, dict):
            raise ProviderError(f"{self.name}: la risposta non porta il documento dell'archivio.", raw=answer)
        word = str(document.get("IntegrationStatus") or "")
        status, why = self._normalize(word) or STATUS_UNKNOWN, None
        if word == _NOT_INTEGRATED:
            by_email = str(document.get("NotificationStatus") or "")
            status, why = _BY_EMAIL.get(by_email, status), self._undelivered(by_email)
        elif word in _EXPLAINED:
            code, why = await self._explained(archived_as, word)
            if word == "Received" and code == "ACCEPTED":
                status = STATUS_ACCEPTED
        return replace(told, status=status, sdi_status=word or None, message=why or _errors(document, "") or None,
                       raw={**told.raw, "OutboundFinancialDocument": document})

    def _undelivered(self, by_email: str) -> str | None:
        return {
            "NoEmails": f"{self.name} non la consegna: chi la riceve non è collegato alla rete, o la connessione con "
                        "la sua non è approvata, e nella fattura non c'è il suo indirizzo e-mail (BT-49)",
            "Error": f"{self.name} non è riuscita a mandare l'e-mail a chi la riceve"}.get(by_email)

    async def _explained(self, archived_as: str, word: str) -> tuple[str, str | None]:
        """Il codice e il motivo dell'ultimo passaggio a questo stato che ne ha uno. Una cronologia che
        non si legge non nasconde lo stato, che si sa già."""
        try:
            answer = await self._call("GET", self._path("", _TRANSITIONS, id=archived_as))
        except ProviderError:
            return "", None
        listed = answer.get("Data")
        steps = [step for step in (listed if isinstance(listed, list) else [])
                 if isinstance(step, dict) and step.get("IntegrationStatus") == word and step.get("Reason")]
        if not steps:
            return "", None
        last = max(steps, key=lambda step: str(step.get("StatusDate") or ""))
        reasons = [one for one in last["Reason"] if isinstance(one, dict)]
        texts = [text for one in reasons for text in strings_at(one, "Values")]
        code = next((str(one["Code"]) for one in reasons if one.get("Code")), "")
        return code, "; ".join(dict.fromkeys(texts)) or None

    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """I file che l'archivio tiene della fattura: quello firmato, la UBL, il PDF. Vuoto finché la
        fattura non è nell'archivio."""
        shape = self._required("evidence", EvidenceShape, "evidence")
        request = require_api(self.name, await self._call("GET", self._path("status_path", "", id=provider_id)))
        archived_as = identifier(read_path(request, shape.via))
        if archived_as is None:
            return []
        answer = await self._call("GET", self._at(shape.path, archived_as))
        listed = read_path(answer, shape.items)
        if not isinstance(listed, list):
            raise ProviderError(f"{self.name}: la risposta non porta i file dell'archivio.", raw=answer)
        files = {str(item.get("FormatType")): str(item[shape.file_field]) for item in listed
                 if isinstance(item, dict) and item.get(shape.file_field)}
        return [await self._file_kept(shape, provider_id, kind, files[kind]) for kind in _FORMATS if kind in files]

    async def _file_kept(self, shape: EvidenceShape, provider_id: str, kind: str, link: str) -> Evidence:
        content, _name = await linked_file(self, link)
        return Evidence(self.name, provider_id, shape.kind, content, raw={"FormatType": kind},
                        filename=safe_filename(f"{provider_id}-{kind}", suffix=_suffix(content)))

    # ── ciò che arriva ─────────────────────────────────────────────────
    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """I documenti ricevuti, dal più vecchio. Saphety filtra per giorno: con un'ora in ``since`` si
        parte dall'inizio di quel giorno."""
        shape = self._required("inbox", InboxShape, "receive")
        page, size = int(after or shape.first_page), max(1, min(limit, shape.page_size))
        wanted: dict[str, Any] = {"CompanyIntlVatCodes": [self._company()]}
        if since is not None:
            day = start_of(since).astimezone(UTC).date() if isinstance(since, datetime) else since
            wanted["CreationDateStart"] = day.isoformat()
        asked = {"RestrictionCriteria": wanted, "OrderBy": "CreationDate", "OrderDescending": False,
                 "PageNumber": page, "RowsPerPage": size}
        answer = await read_again(lambda: self._call("POST", shape.path, json=asked, document=False))
        items = self._items(shape, answer)
        return ReceivedPage(transport=self.name, documents=[self._entry(shape, item) for item in items],
                            next=str(page + 1) if len(items) >= size else None)

    def _company(self) -> str:
        """:raises ProviderError: nella configurazione manca l'azienda che riceve."""
        self._require_company_in("{company_id}")
        return str(self.config.company_id)

    def _entry(self, shape: InboxShape, item: dict[str, Any]) -> ReceivedDocument:
        """Una voce dell'elenco, senza l'indirizzo che apre il file."""
        kept = {name: value for name, value in item.items() if name != "DocumentLink"}
        word = str(item.get("IntegrationStatus") or "")
        return replace(super()._entry(shape, kept), confirmed=word != _NEW if word else None)

    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """``accepted``, ``refused`` (col motivo) o ``paid``. Saphety ha un campo solo: motivo e nota
        viaggiano insieme. ``amount`` e ``on`` non hanno un posto."""
        await super().send_response(provider_id, response, reason="; ".join(filter(None, (reason, note))),
                                    amount=amount, on=on)


def _errors(answer: dict[str, Any], usual: str = "richiesta respinta, senza un motivo") -> str:
    """Gli errori di una risposta: testi, o voci con ``Code``, ``Field`` e ``Values``."""
    return "; ".join(dict.fromkeys(strings_at(answer, "Errors"))) or usual
