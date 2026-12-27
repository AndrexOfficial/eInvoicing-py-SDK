"""Configurable REST-hub transport for intermediaries without a bespoke adapter.

Italy has a long tail of SdI intermediaries — InfoCert Legalinvoice HUB,
Notartel, Wolters Kluwer Fattura SMART, plus every regional software house —
and they all expose the same shape: authenticate with a token, POST the XML
base64-encoded under some field name, poll a document endpoint for the SdI
outcome. Only the *names* differ.

Hard-coding a module per vendor means shipping code against contracts we cannot
test and cannot keep in sync with each vendor's release cycle. Instead this
transport takes those names from ``config.extra``, so onboarding one is
configuration rather than a release:

    get_transport("hub", TransportConfig(
        name="intermediario", environment="production",
        base_url="https://api.intermediario.example/v1", api_key="…",
        extra={"upload_path": "/documents", "content_field": "file"},
    ))

A platform with a preset brings its own names:
``transport_for_provider("infocert", environment="sandbox", api_key="…")``.

Every knob has a default that matches the most common convention, so a hub that
follows it needs only ``base_url`` and a credential.
"""
from __future__ import annotations

import base64
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import quote

from ..enums import NotificationType as NotificationType
from ..errors import CredentialsRejected, DocumentRejected, OutcomeUnknown, ProviderConfigError, ProviderError
from ..formats.base import RenderedDocument
from ..lifecycle import Notification
from ..models import Invoice
from ._document import document_in
from ._fields import identifier, merged, read_path, write_path, xml_fields
from ._http import json_answer, json_bytes, request_json, require_api, require_list, require_receipt
from ._hub_access import HubAccess, one_of
from ._hub_inbound import InboundHub
from ._hub_words import HubWords
from ._legacy import FormerHub, Late
from .base import (
    _METHODS,
    ACCESS_CREDENTIALS,
    STATUS_SUBMITTED,
    STATUS_UNKNOWN,
    Recovery,
    SubmissionResult,
    TransportConfig,
    TransportStatus,
    idempotency_key,
)
from .base import STATUS_ACCEPTED as STATUS_ACCEPTED
from .base import STATUS_DELIVERED as STATUS_DELIVERED
from .base import STATUS_NOT_DELIVERED as STATUS_NOT_DELIVERED
from .base import STATUS_PENDING as STATUS_PENDING
from .base import STATUS_REJECTED as STATUS_REJECTED
from .base import Transport as Transport
from .environment import Environment
from .presets.facts import EvidenceShape, InboxShape, ResponseShape

if TYPE_CHECKING:
    from .presets.model import ProviderPreset

_BODY_FORMATS = ("json", "xml", "multipart")
_ANSWER_FORMATS = ("json", "xml")
_ENCODINGS = ("base64", "text")
#: Dove si legge l'esito di chi non pubblica una chiamata per rileggere lo stato.
_OUTCOME_IN = {
    "webhook": "l'esito arriva con le notifiche",
    "answer": "l'esito è nella risposta all'invio",
    "both": "l'esito è nella risposta all'invio e nelle notifiche",
}


def require_identifier(result: SubmissionResult, *, legacy: bool) -> SubmissionResult:
    """``result``, dove il fornitore promette un identificativo per ogni documento che prende. Nella forma della 0.12
    (``legacy``) passa anche senza, come allora.

    :raises OutcomeUnknown: l'identificativo manca.
    """
    if result.provider_id is None and not legacy:
        raise OutcomeUnknown(f"{result.transport}: la risposta all'invio non porta l'identificativo del documento. Può "
                             "essere arrivato oppure no: cercarlo con recover prima di ritrasmettere.", raw=result.raw)
    return result


class GenericHubTransport(InboundHub):
    """REST intermediary driven entirely by configuration.

    ``config.extra`` keys (all optional). A field name may be a path:
    ``attachment.nome`` is ``{"attachment": {"nome": …}}``.

    ==================  ==========================  =====================================
    key                 default                     meaning
    ==================  ==========================  =====================================
    ``upload_path``     ``/invoices``               path appended to ``base_url`` to POST
    ``status_path``     ``/invoices/{id}``          status path; ``{id}`` is substituted
                                                    (``{company_id}`` in both,
                                                    ``{document_type}`` and
                                                    ``{idempotency_key}`` in the first)
    ``document_types``  ``invoice``,                the words of ``{document_type}``, there and
                        ``credit_note``             in ``extra_fields``
    ``content_field``   ``content``                 body field holding the XML
    ``content_encoding``  ``base64``                ``base64`` | ``text`` (the XML itself, in JSON)
    ``filename_field``  ``filename``                body field holding the file name;
                                                    ``""`` leaves it out
    ``company_field``   ``companyId``               body field for ``config.company_id``;
                                                    ``""`` leaves it out
    ``auth_scheme``     ``bearer``, or ``basic``    ``bearer`` | ``apikey`` | ``basic`` |
                        with no ``api_key``         ``oauth2`` (see below)
    ``auth_header``     ``X-API-Key``               header name when scheme is ``apikey``
    ``headers``         ``{}``                      headers sent with every call; a value may
                                                    hold ``{company_id}``, ``{app_key}``…
    ``extra_fields``    ``{}``                      merged into the upload body, level by level;
                                                    same placeholders as ``headers``
    ``body_format``     ``json``                    ``json`` (the file in a field) | ``xml``
                                                    (the file itself) | ``multipart``
                                                    (the file as a form part, a nested field
                                                    as a part in JSON)
    ``content_type``    ``application/xml``         ``Content-Type`` with ``body_format: xml``
    ``answer_format``   ``json``                    ``json`` | ``xml`` (attributes and
                                                    children, by name)
    ``id_field``        the usual names             where the answer holds the document's id
    ``id_header``                                   … or the header (``Location``: its last part)
    ``sdi_id_field``    the usual names             … and the ``IdentificativoSdI``
    ``error_field``                                 … and the errors of a refusal sent with a 200
    ``status_field``    the usual names             … and the status (``marking``…)
    ``message_field``   the usual names             … and its description (a list is joined)
    ``status_map``      ``{}``                      vendor word → ``submitted`` | ``pending`` |
                                                    ``delivered`` | ``accepted`` | ``rejected`` |
                                                    ``not_delivered`` | ``error``
    ``status_latest_by``                            the status is a list: the entry with the
                                                    greatest value of this field counts
    ``status_items``    the root, or ``data``       where that list is
    ``inbox``                                       how received documents are listed, downloaded
                                                    and confirmed: the fields of
                                                    :class:`~.presets.facts.InboxShape`
    ``evidence``                                    how the authority's receipts are downloaded
                                                    (:class:`~.presets.facts.EvidenceShape`)
    ``responses``                                   how an invoice is accepted or refused
                                                    (:class:`~.presets.facts.ResponseShape`)
    ==================  ==========================  =====================================

    **Le notifiche** hanno spesso una forma loro. ``notification_status_field``
    dice dove sta l'esito (e accanto si leggono identificativo SdI e messaggio),
    ``notification_message_field`` dove sta il motivo, se è altrove,
    ``notification_id_field`` dove sta l'identificativo dato da :meth:`transmit`,
    ``notification_match`` quali parlano di un documento inviato
    (``{"event": "fattura-aggiornamento"}``): le altre non sono un esito.

    **``auth_scheme: "oauth2"``** scambia identificativo e segreto
    dell'applicazione (``username`` e ``password``, o ``client_id`` e
    ``client_secret`` in ``extra``) con un token, che si riusa finché vale e si
    richiede da solo dopo un ``401``: ``token_path`` è il percorso (obbligatorio)
    sull'host dell'accesso (``auth_url``, altrimenti quello dell'API);
    ``token_fields`` i campi fissi in più (``scope``, ``audience``);
    ``token_auth: "basic"`` manda le credenziali nell'intestazione,
    ``"fields"`` solo nei campi di ``token_fields``; ``token_format: "json"`` e
    ``token_field`` servono a chi risponde in un altro modo. Chi ha già un token
    lo passa come ``api_key``.

    **Presets fill the gaps.** Built under the name of a preset
    (``TransportConfig(name="openapi_it", …)``, as the products do), a missing
    ``base_url`` is the preset's — its test address in the sandbox — and with
    it the preset's ``extra`` (under the caller's): field names and host come
    together.

    Ciò che il preset documenta si usa da solo: la chiave di idempotenza (la
    stessa per lo stesso documento), il parametro che sceglie la prova, la
    ricerca di un documento già inviato (:meth:`recover`).
    """

    name = "hub"
    preset_transports = ("hub",)
    merges_preset_extra = True
    #: Il contratto pubblicato dà un identificativo a ogni documento preso: una risposta senza vuol dire che
    #: non si sa se è arrivato (:func:`require_identifier`). Dove il nome del campo è solo un'ipotesi resta un
    #: avviso nel messaggio.
    promises_identifier: ClassVar[bool] = False

    @classmethod
    def simulator_credentials(cls, config: TransportConfig, preset: ProviderPreset | None) -> dict[str, Any]:
        """Ciò che manca fra le credenziali del preset. Chi ne dà una per
        l'accesso usa quella e basta: una in più cambierebbe la richiesta (un
        altro utente in ``Basic``, un token chiesto invece di quello passato) e
        il simulatore proverebbe un'altra strada."""
        given = any(getattr(config, key, None) or config.extra.get(key) for key in ACCESS_CREDENTIALS)
        wanted = (preset.credentials if preset else ()) or ("api_key",)
        return {key: "simulator" for key in wanted if not (given and key in ACCESS_CREDENTIALS)}

    def __init__(self, config: TransportConfig):
        given = config.extra or {}
        super().__init__(config)
        config, preset, legacy = self.config, self.preset, self._gate.legacy
        if preset is not None and self._gate.environment is not Environment.SIMULATOR and not legacy:
            preset.require_contract(given)
        base = self.route(config.base_url, live=preset.base_url if preset else None,
                          test=preset.sandbox_url if preset else None)
        self.name = config.name or self.name
        if not base:
            raise ProviderConfigError(
                f"{self.name}: 'base_url' del hub richiesto — "
                "questo transport è configurabile, non ha endpoint predefiniti"
            )
        if legacy and not (config.api_key or config.username or config.extra.get("client_id")):
            raise ProviderConfigError(f"{self.name}: serve 'api_key' oppure 'username' + 'password'")
        self.base = config.base_url = base.rstrip("/")
        self._former = FormerHub(preset, self.base, given) if legacy else None
        # Ciò che manca si dice adesso, non al primo invio.
        self._late = Late(legacy)
        with self._late:
            self._access = HubAccess(self, self.base)
            self._added_fields("invoice")
        self._words = HubWords({}, self.name)
        with self._late:
            self._words = HubWords(config.extra, self.name,
                                   before=self._former.words if self._former else None)
        if not legacy:
            self._require_company()
            self._require_shapes()
        self._format = one_of(config.extra, "body_format", _BODY_FORMATS, self.name, legacy=legacy)
        self._answers = one_of(config.extra, "answer_format", _ANSWER_FORMATS, self.name, legacy=legacy)
        self._encoding = one_of(config.extra, "content_encoding", _ENCODINGS, self.name, legacy=legacy)

    # ── che cosa sa fare ───────────────────────────────────────────────
    @property
    def operations(self) -> frozenset[str]:
        return self.operations_for(self._documented, self.config.extra)

    @classmethod
    def operations_for(cls, preset: ProviderPreset | None,
                       extra: Mapping[str, Any] | None = None) -> frozenset[str]:
        """Un hub sa fare ciò che il preset o ``extra`` descrivono; un adattatore, anche ciò
        che riscrive."""
        given = extra or {}
        inbox = cls._shape("inbox", InboxShape, preset, given)
        described = {
            "status": preset is None or "status" in preset.supports or bool(given.get("status_path")),
            "notify": preset is None or preset.notifications in ("webhook", "both")
                      or bool(given.get("notification_status_field")),
            "recover": preset is not None and bool(preset.document_lookup or preset.idempotency),
            "access": (preset is not None and preset.access_check is not None)
                      or given.get("auth_scheme") == "oauth2",
            "receive": inbox is not None, "confirm": inbox is not None and inbox.confirms,
            "evidence": cls._shape("evidence", EvidenceShape, preset, given) is not None,
            "respond": cls._shape("responses", ResponseShape, preset, given) is not None,
        }
        return frozenset(
            word for word in super().operations_for(preset, given) if described.get(word, True)
            or getattr(cls, _METHODS[word]) is not getattr(GenericHubTransport, _METHODS[word]))

    @property
    def _documented(self) -> ProviderPreset | None:
        """La scheda del fornitore, dove ciò che documenta vale: non per chi, con la
        forma della 0.12, chiama un servizio suo."""
        return None if self._former is not None and self._former.elsewhere else self.preset

    def _require_company(self) -> None:
        """Un percorso con ``{company_id}`` vuoto porta a un altro indirizzo."""
        wanting = [knob for knob in ("upload_path", "status_path")
                   if "{company_id}" in str(self.config.extra.get(knob) or "")]
        if wanting and not self.config.company_id:
            raise ProviderConfigError(f"{self.name}: extra[{wanting[0]!r}] vuole 'company_id', e nella "
                                      "configurazione non c'è")

    # ── the calls ──────────────────────────────────────────────────────
    def _path(self, knob: str, usual: str, **values: str) -> str:
        """Il percorso configurato, coi valori al posto dei segnaposto.

        Quoted: an id is a value, and "../" in one must not walk the path.
        """
        path = str(self.config.extra.get(knob) or usual) if knob else usual
        self._require_company_in(path)
        for key, value in {"company_id": self.config.company_id or "", **values}.items():
            path = path.replace("{" + key + "}", quote(str(value), safe=""))
        return path

    async def _call(self, method: str, path: str, **sent: Any) -> dict:
        """Una chiamata, con l'accesso rinnovato una volta se il token è scaduto."""
        self._late.tell()
        token = await self._access.token()
        try:
            return await self._send(method, path, token, sent)
        except CredentialsRejected as exc:
            # Un 401 vuol dire che la richiesta non è stata presa: ripeterla non
            # crea un secondo documento.
            if not self._access.signs_in or exc.raw.get("status_code") != 401:
                raise
        return await self._send(method, path, await self._access.token(rejected=token), sent)

    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        headers = {**self._access.headers(token), **(sent.get("headers") or {})}
        url, marked = self._gate.marked(f"{self.base}{path}", {**sent, "headers": headers})
        if self._answers == "xml" or self.config.extra.get("id_header"):
            marked.setdefault("read", self._read)
        return await request_json(method, url, timeout=self.config.timeout, wire=self.wire, **marked)

    def _read(self, resp: Any) -> dict | None:
        """La risposta di chi scrive in XML, o mette l'identificativo in
        un'intestazione."""
        answer = xml_fields(resp.content) if self._answers == "xml" else json_answer(resp)
        if answer is None and resp.content.strip():
            return None
        return self._words.with_header_id(answer or {}, resp.headers)

    async def check_access(self) -> bool:
        """La chiamata di sola lettura del preset; con ``oauth2`` basta il token."""
        self._late.tell()
        check = self._documented.access_check if self._documented else None
        if check is not None:
            require_api(self.name, await self._call("GET", self._path("", check.path)))
        elif self._access.signs_in:
            await self._access.token()
        else:
            return False
        return True

    # ── sending ────────────────────────────────────────────────────────
    def _document_type(self, rendered: RenderedDocument, invoice: Invoice) -> str:
        """La parola del fornitore per il tipo di documento, se la vuole."""
        extra = self.config.extra
        if "{document_type}" not in f"{extra.get('upload_path')} {extra.get('extra_fields')}":
            return ""
        kind = "credit_note" if document_in(rendered, invoice).document_type.is_credit_note else "invoice"
        return str((extra.get("document_types") or {}).get(kind) or kind)

    def _fields(self, rendered: RenderedDocument, invoice: Invoice, content: str | None) -> dict[str, Any]:
        """I campi che accompagnano il documento, ``extra_fields`` compresi."""
        extra = self.config.extra
        body: dict[str, Any] = {}
        named = (("content_field", "content", content),
                 ("filename_field", "filename", rendered.filename),
                 ("company_field", "companyId", self.config.company_id))
        for knob, usual, value in named:
            field = extra.get(knob, usual)
            if field and value:
                write_path(body, str(field), value)
        return merged(body, self._added_fields(self._document_type(rendered, invoice)))

    def _added_fields(self, document_type: str) -> dict[str, Any]:
        """``extra_fields``, coi valori al posto dei segnaposto."""
        added = self.config.extra.get("extra_fields")
        if not isinstance(added, dict):
            return {}
        filled: dict[str, Any] = self._access.filled(added, "extra_fields", document_type=document_type)
        return filled

    def _idempotency_key(self, rendered: RenderedDocument) -> str:
        return idempotency_key(rendered, self.name, self.config.company_id)

    def _upload(self, rendered: RenderedDocument, invoice: Invoice) -> dict[str, Any]:
        """Come viaggia il documento: gli argomenti della richiesta."""
        key = self._documented.idempotency if self._documented else None
        value = self._idempotency_key(rendered)
        headers = {key.header: value} if key and key.header else {}
        if self._format == "xml":
            kind = str(self.config.extra.get("content_type") or "application/xml")
            return {"headers": {**headers, "Content-Type": kind}, "content": rendered.content}
        multipart = self._format == "multipart"
        fields = self._fields(rendered, invoice, None if multipart else self._written(rendered))
        if key and key.body_field:
            write_path(fields, key.body_field, value)
        if multipart:
            part = str(self.config.extra.get("content_field") or "file")
            texts, documents = _form(fields)
            return {"headers": headers, "data": texts,
                    "files": {**documents, part: (rendered.filename, rendered.content, rendered.mime)}}
        return {"headers": {**headers, "Content-Type": "application/json"}, "json": fields}

    def _written(self, rendered: RenderedDocument) -> str:
        """Il documento dentro un campo JSON."""
        if self._encoding == "text":
            return rendered.content.decode("utf-8")
        return base64.b64encode(rendered.content).decode("ascii")

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Manda il documento.

        :raises DocumentRejected: la risposta è un rifiuto e il documento non è
            rimasto da nessuna parte. Se il fornitore gli ha dato un
            identificativo il risultato lo porta, con lo stato del rifiuto.
        """
        invoice.validate()
        self._late.tell()
        if self._former is not None and self._former.gap:
            raise ProviderError(f"{self.name}: {self._former.gap}. Il documento non è partito.")
        path = self._path("upload_path", "/invoices", document_type=self._document_type(rendered, invoice),
                          idempotency_key=self._idempotency_key(rendered))
        resp = await self._call("POST", path, **self._upload(rendered, invoice))
        provider_id, refusal = self._words.provider_id(resp), self._words.refusal(resp)
        if refusal is not None and not provider_id:
            raise DocumentRejected(f"{self.name}: documento respinto: {refusal[1]}", raw=resp)
        provider_id = require_receipt(self.name, resp, provider_id, plain=self._former is not None)
        result = self._submitted(rendered, provider_id, resp, f"XML caricato su {self.name}" + (
            "" if provider_id else ". La risposta non porta un identificativo: indicare dove si legge "
            "con extra['id_field']"))
        if refusal is not None:
            result.status, result.message = refusal
        return require_identifier(result, legacy=self._gate.legacy) if self.promises_identifier else result

    def _submitted(self, rendered: RenderedDocument, provider_id: str | None, raw: dict,
                   message: str) -> SubmissionResult:
        return SubmissionResult(transport=self.name, status=STATUS_SUBMITTED, provider_id=provider_id,
                                sdi_id=self._words.sdi_id(raw), filename=rendered.filename,
                                message=message, raw=raw)

    # ── un invio dall'esito sconosciuto ────────────────────────────────
    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        preset = self._documented
        lookup = preset.document_lookup if preset else None
        if lookup is None:
            if preset is None or preset.idempotency is None:
                return await super().recover(rendered, invoice, raw=raw)
            return Recovery.unknown(
                f"{self.name}: rimandare lo stesso documento non ne crea un secondo, perché porta la "
                f"stessa chiave di idempotenza ({preset.idempotency.source})." + (
                    " Se la risposta è un rifiuto per chiave ripetuta, il primo invio era arrivato."
                    if preset.idempotency.repeated == "refused" else ""), safe_to_resend=True)
        invoice = document_in(rendered, invoice)
        value = {"filename": rendered.filename, "number": invoice.number or "",
                 "date": invoice.date.isoformat(), "idempotency_key": self._idempotency_key(rendered)}
        resp = await self._call("GET", self._path("", lookup.path, **value))
        # Un elenco alla radice sta sotto ``data`` (vedi :func:`._http.json_answer`).
        found = [item for item in require_list(self.name, resp, lookup.items or "data", lookup.match)
                 if str(read_path(item, lookup.match)) == str(value[lookup.by])]
        if not found:
            return Recovery.not_received(f"{self.name}: il documento non è fra quelli inviati. "
                                         "Si può ritrasmettere.")
        return self._recognised(rendered, invoice, found[0], lookup)

    def _recognised(self, rendered: RenderedDocument, invoice: Invoice, item: dict, lookup: Any) -> Recovery:
        """Il documento trovato è proprio questo, per quanto si può dire."""
        provider_id = identifier(read_path(item, lookup.id_field))
        day = read_path(item, lookup.date_field) if lookup.date_field else None
        if lookup.by == "number" and str(day or "")[:10] != invoice.date.isoformat():
            # I numeri ricominciano ogni anno: senza la data può essere un'altra fattura.
            return Recovery.unknown(
                f"{self.name}: c'è un documento col numero {invoice.number} (id {provider_id}), ma la data "
                "non coincide o non si legge. Controllarlo nel pannello prima di ritrasmettere.")
        return Recovery.received(self._submitted(rendered, provider_id, item,
                                                 f"Trovato fra i documenti inviati su {self.name}"))

    # ── outcomes ───────────────────────────────────────────────────────
    def _publishes_status(self) -> bool:
        """Il fornitore ha una chiamata per rileggere lo stato. Senza un preset
        vale il percorso consueto."""
        return bool(self._documented is None or "status" in self._documented.supports
                    or self.config.extra.get("status_path"))

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """Lo stato di un documento. Dove il fornitore non pubblica una chiamata
        per leggerlo la risposta è ``unknown``, e nessuna richiesta parte."""
        if not self._publishes_status():
            known = _OUTCOME_IN.get(self.preset.notifications) if self.preset is not None else None
            return TransportStatus(
                transport=self.name, provider_id=provider_id, status=STATUS_UNKNOWN,
                message=f"{self.name} non pubblica una chiamata per rileggere lo stato: "
                        + (known or "chiedere l'esito al fornitore"))
        resp = await self._call("GET", self._path("status_path", "/invoices/{id}", id=str(provider_id)))
        entry = self._words.latest(resp)
        word = self._words.status(entry)
        return TransportStatus(
            transport=self.name,
            provider_id=provider_id,
            status=self._normalize(word) or STATUS_UNKNOWN,
            sdi_id=self._words.sdi_id(entry) or self._words.sdi_id(resp),
            sdi_status=word or None,
            message=self._words.message(entry),
            raw=resp,
        )

    def _normalize(self, raw_status: str) -> str | None:
        return self._words.normalize(raw_status)

    def parse_notification(self, payload: dict) -> Notification | None:
        return self._words.notification(payload)


def _form(fields: dict[str, Any]) -> tuple[dict[str, str], dict[str, tuple[None, bytes, str]]]:
    """I campi di un modulo: quelli di testo e, a parte, quelli annidati, che
    viaggiano come documenti JSON col loro tipo (RFC 7578 §4.4)."""
    nested = {key: (None, json_bytes(value), "application/json")
              for key, value in fields.items() if isinstance(value, dict | list)}
    return {key: value if isinstance(value, str) else json_bytes(value).decode("utf-8")
            for key, value in fields.items() if key not in nested}, nested
