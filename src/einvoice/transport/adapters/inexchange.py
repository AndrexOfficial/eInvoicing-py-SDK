"""InExchange: il token dell'azienda, il file, la richiesta di consegna.

Il contratto sta nelle pagine di https://api.inexchange.com/docs/, lette il 2026-12-26:
``Authentication/ClientTokens`` per l'accesso, ``Send Invoice/Invoicing/SendInvoices`` per l'invio,
``Send Invoice/Invoicing/HowSendInvoicesWork`` per gli stati, ``Receive invoice/Invoicing/FetchInvoices``
per ciò che arriva, ``ApiReference`` per i campi.

* La chiave (``APIKey``) è di chi integra. Con lei si ottiene un token (``ClientToken``) che agisce per
  un'azienda sola, quella registrata con l'identificativo ``company_id`` (il loro ``ErpId``). Ogni altra
  richiesta porta il token.
* Le guide scrivono i nomi dei campi con l'iniziale minuscola, la pagina di riferimento con la
  maiuscola. Si manda come nelle guide, che portano richieste intere, e si leggono tutte e due.
* Il formato dei documenti si concorda con InExchange prima di cominciare: il suo nome va in
  ``extra["document_format"]``, e senza un documento non parte.
* Ogni documento porta un identificativo nostro (``erpDocumentId``), lo stesso per lo stesso file: dopo
  una risposta persa lo si cerca con quello.
"""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

from ...errors import OutcomeUnknown, ProviderConfigError, ProviderError
from ...formats.base import RenderedDocument
from ...models import Invoice, Party
from .._document import document_in
from .._fields import identifier, read_path
from .._http import json_answer, request_json, require_api, require_list
from .._hub_access import HubAccess
from .._tokens import AccessToken, TokenShelf
from ..base import Recovery, SubmissionResult, TransportConfig, TransportStatus
from ..generic_hub import GenericHubTransport
from ..inbound import ReceivedPage
from ..presets.facts import InboxShape

if TYPE_CHECKING:
    from ..presets.model import ProviderPreset

__all__ = ["InExchangeTransport"]

_OUTBOUND, _HANDLED = "/documents/outbound", "/documents/handled"
#: La durata che la guida consiglia per un token.
_TOKEN_SECONDS = 600
#: Una pagina della ricerca, e quante se ne leggono.
_PAGE, _PAGES = 100, 50
#: Di quanto si guarda prima della data della fattura: può essere partita in anticipo.
_BEFORE = timedelta(days=31)
#: Gli stati di risposta di chi non ha letto il corpo della richiesta.
_NOT_READ = frozenset({400, 415, 422, 500})
#: Che cosa vuol dire uno stato, dove la parola non basta.
_MEANING = {
    "Pending": "InExchange ha il documento e non l'ha ancora lavorato. Se resta così può mancare la registrazione "
               "dell'azienda o l'accordo sul formato: li sistema la loro assistenza.",
    "Sold": "La fattura è stata ceduta a una finanziaria: gli stati seguenti non riguardano più chi l'ha emessa.",
}


class _CompanyAccess(HubAccess):
    """La chiave di chi integra, scambiata con un token dell'azienda."""

    def __init__(self, hub: GenericHubTransport, base: str):
        super().__init__(hub, base)
        if not hub.config.company_id:
            raise ProviderConfigError(f"{self._name}: serve 'company_id', l'identificativo (ErpId) con cui l'azienda "
                                      "è registrata su InExchange")
        self.signs_in = True
        self._url = f"{base}/clientTokens/create"
        self._shelf = TokenShelf(hub._gate.inner, self._url, hub.config.api_key, hub.config.company_id)

    def headers(self, token: str) -> dict[str, str]:
        return {"ClientToken": token, "Accept": "application/json", **self._own}

    async def _sign_in(self) -> AccessToken:
        """Un token senza scadenza varrebbe per sempre: se ne chiede uno breve."""
        config, asked = self._hub.config, time.monotonic()
        until = self._hub._now() + timedelta(seconds=_TOKEN_SECONDS)
        url, sent = self._hub._gate.marked(self._url, {
            "headers": {"APIKey": str(config.api_key), "Accept": "application/json"},
            "json": {"erpId": config.company_id, "validTo": until.strftime("%Y-%m-%dT%H:%M:%SZ")}})
        answer = _plain(await request_json("POST", url, access=True, explain=_said, timeout=config.timeout,
                                           wire=self._hub.wire, **sent))
        if not answer.get("token"):
            raise ProviderError(f"{self._name}: l'accesso è riuscito e la risposta non porta un token")
        return AccessToken(str(answer["token"]), asked + _TOKEN_SECONDS - 60)


class InExchangeTransport(GenericHubTransport):
    """Le API di InExchange, per conto di un'azienda."""

    @classmethod
    def simulator_credentials(cls, config: TransportConfig, preset: ProviderPreset | None) -> dict[str, Any]:
        """Nel simulatore anche il formato ha un nome di comodo."""
        return {**super().simulator_credentials(config, preset), "document_format": "simulator"}

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        with self._late:
            self._access = _CompanyAccess(self, self.base)

    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        return _plain(await super()._send(method, path, token, {"read": _answer, "explain": _said, **sent}))

    async def check_access(self) -> bool:
        """Lo stato dell'azienda.

        :raises ProviderError: le credenziali vanno bene e la registrazione non è completa.
        """
        answer = require_api(self.name, await self._call("GET", "/companies/status"))
        if answer.get("status") == "Pending":
            raise ProviderError(f"{self.name}: l'accesso funziona, ma la registrazione dell'azienda non è completa. Un "
                                "documento mandato adesso resterebbe in attesa. Se non si sblocca, scrivere "
                                "all'assistenza di InExchange.")
        return True

    # ── l'invio ────────────────────────────────────────────────────────
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Carica il file e ne chiede la consegna in forma elettronica."""
        invoice.validate()
        self._late.tell()
        document = {"documentFormat": self._document_format(), "erpDocumentId": self._idempotency_key(rendered)}
        recipient = _recipient(document_in(rendered, invoice).buyer)
        document["documentUri"] = await self._uploaded(rendered)
        answer = await self._call("POST", _OUTBOUND, json={
            "sendDocumentAs": {"type": "Electronic"}, "recipientInformation": recipient, "document": document})
        provider_id = unquote(urlsplit(str(answer.get("location") or "")).path.rstrip("/").rpartition("/")[2])
        if not provider_id:
            raise OutcomeUnknown(
                f"{self.name}: la risposta alla richiesta di consegna non porta l'identificativo (Location). Il "
                "documento potrebbe essere partito: verificare prima di ritrasmettere.", raw=answer)
        return self._submitted(rendered, provider_id, answer, f"Documento preso in carico da {self.name}")

    def _document_format(self) -> str:
        """Il nome del formato, concordato con InExchange."""
        found = str(self.config.extra.get("document_format") or "")
        if not found:
            raise ProviderError(f"{self.name}: per inviare serve extra['document_format'], il nome del formato "
                                "concordato con InExchange. Il documento non è partito.")
        return found

    async def _uploaded(self, rendered: RenderedDocument) -> str:
        """Il riferimento del file caricato. Finché non se ne chiede la consegna resta lì."""
        answer = await self._call("POST", "/documents", document=False, files={
            "File": (rendered.filename, rendered.content, rendered.mime)})
        found = str(answer.get("location") or "")
        if not found:
            raise ProviderError(f"{self.name}: la risposta al caricamento non porta il riferimento del file "
                                "(Location). Il documento non è partito.", raw=answer)
        return found

    # ── un invio dall'esito sconosciuto ────────────────────────────────
    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *, raw: dict | None = None) -> Recovery:
        """Cerca il documento fra quelli inviati, col suo ``erpDocumentId``."""
        wanted = self._idempotency_key(rendered)
        start = min(document_in(rendered, invoice).date, self._now().date()) - _BEFORE
        read = 0
        for _page in range(_PAGES):
            answer = await self._call("POST", f"{_OUTBOUND}/list", document=False, json={
                "take": _PAGE, "skip": read, "createdFrom": f"{start.isoformat()}T00:00:00Z"})
            listed = require_list(self.name, answer, "documents", "id")
            if not listed:
                return Recovery.not_received(f"{self.name}: il documento non è fra quelli inviati. Si può "
                                             "ritrasmettere.")
            found = [item for item in listed if item.get("erpDocumentId") == wanted]
            if found:  # lo stesso file mandato due volte: l'ultimo
                latest = max(found, key=lambda item: str(read_path(item, "currentStatus.time") or ""))
                return Recovery.received(self._submitted(rendered, identifier(latest.get("id")), latest,
                                                         f"Trovato fra i documenti inviati su {self.name}"))
            read += len(listed)
        return Recovery.unknown(f"{self.name}: letti {read} documenti inviati senza trovarlo, e l'elenco continua. "
                                "Cercarlo nel pannello prima di ritrasmettere.")

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        found = await super().fetch_status(provider_id)
        found.message = found.message or _MEANING.get(found.sdi_status or "")
        return found

    # ── ciò che arriva ─────────────────────────────────────────────────
    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Le fatture non ancora confermate, in una pagina sola: una confermata sparisce."""
        shape = self._required("inbox", InboxShape, "receive")
        answer = await self._call("GET", shape.path)
        documents = [self._entry(shape, item) for item in self._items(shape, answer)]
        total, told = str(answer.get("total") or ""), []
        if since is not None and documents:
            told.append(f"{self.name} non dice quando è arrivato un documento: ci sono tutti quelli da confermare.")
        if total.isdigit() and int(total) > len(documents):
            told.append(f"{self.name} ne conta {total} e qui ce ne sono {len(documents)}: gli altri si vedono dopo "
                        "aver confermato questi.")
        return ReceivedPage(self.name, documents, message=" ".join(told))

    async def confirm_received(self, provider_id: str) -> None:
        """Toglie il documento dall'elenco.

        La guida e la pagina di riferimento scrivono il corpo in due modi. Si manda quello della
        guida, che porta la richiesta intera; se InExchange non lo legge, l'altro.
        """
        try:
            await super().confirm_received(provider_id)
        except ProviderError as exc:
            if exc.raw.get("status_code") not in _NOT_READ:
                raise
            await self._call("POST", _HANDLED, json=[provider_id], document=False)


# ── leggere e scrivere ─────────────────────────────────────────────────


def _answer(resp: Any) -> dict[str, Any] | None:
    """Il corpo, che a un invio è vuoto, con l'indirizzo dell'intestazione ``Location``."""
    found = json_answer(resp) if resp.content.strip() else {}
    where = resp.headers.get("Location")
    return {**found, "location": where} if found is not None and where else found


def _plain(value: Any) -> Any:
    """I nomi dei campi con l'iniziale minuscola, a ogni livello."""
    if isinstance(value, dict):
        return {name[:1].lower() + name[1:]: _plain(inner) for name, inner in value.items()}
    return [_plain(inner) for inner in value] if isinstance(value, list) else value


def _said(resp: Any) -> str:
    """Il messaggio di un errore."""
    return str(_plain(json_answer(resp) or {}).get("message") or "")


def _recipient(buyer: Party) -> dict[str, str]:
    """Il destinatario, con ciò che la fattura sa di lui."""
    scheme, endpoint = buyer.peppol_endpoint()
    told = {"gln": endpoint if scheme == "0088" else "", "orgNo": _org_number(buyer),
            "vatNo": buyer.tax_company_id(), "name": buyer.display_name(), "countryCode": buyer.country_code}
    return {name: value for name, value in told.items() if value}


def _org_number(party: Party) -> str:
    """Il numero di registro. Quello svedese è di dieci cifre, col trattino prima delle ultime
    quattro; può stare anche nell'indirizzo Peppol (schema 0007)."""
    given = party.registration_number or (party.endpoint_id if party.endpoint_scheme == "0007" else "") or ""
    digits = "".join(sign for sign in given if sign.isdigit())
    return f"{digits[:6]}-{digits[6:]}" if party.country_code == "SE" and len(digits) == 10 else given.strip()
