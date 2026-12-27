"""SdICoop: the Sistema di Interscambio's own web services, for accredited channels.

Who this is for. SdICoop is SOAP over HTTPS with mutual TLS, and it opens only
to a channel accredited on the Sistema di Accreditamento
(https://accreditamento.fatturapa.gov.it/): an *Accordo di servizio*,
certificates issued there, the interoperability tests, then production. A
restaurant or a gym does not do that — an intermediary does. This module is
the part of the work that can be written and checked **without** being
accredited:

* the client of **SdIRiceviFile** (send a file, get ``IdentificativoSdI``) and
  of **SdIRiceviNotifica** (send the committente's outcome, ``EC``);
* the reading of what SdI calls on *your* endpoints — **TrasmissioneFatture**
  (the receipts of what you sent: RC, NS, MC, NE, DT, AT) and
  **RicezioneFatture** (the invoices sent to you, with their metadata) — and
  the answers SdI expects, framework-agnostic: bytes in, bytes out.

Everything is built from the official WSDL and XSD (downloaded 08/12/2026 from
https://www.fatturapa.gov.it/it/norme-e-regole/DocumentazioneSDI/ and vendored
in ``tests/schemas/sdicoop``) and the tests validate the messages against those
schemas. What cannot be checked without accreditation — the real endpoints,
the certificates, how SdI's servers react — is **not** claimed:
``endpoints_verified`` is False and the endpoint addresses are the caller's.

From the *Specifiche tecniche relative al Sistema di Interscambio* 1.8.4 §3.1.2
and the *Istruzioni per il servizio SDICoop* (Trasmissione and Ricezione, v3.3):

* one file per call, at most 5 MB; HTTPS on TLS 1.2; SOAP with **MTOM**;
  authentication with certificates;
* the endpoint addresses are agreed in the accreditation (the WSDL addresses,
  :data:`WSDL_ADDRESSES`, are the production ones and use ``http://`` while
  the specification demands HTTPS: they are reference, not defaults);
* the test environment is the same one used for the interoperability tests,
  open to accredited channels only, with files «privi di valore legale».

Needs the ``providers`` extra (``httpx``) for the client; the server-side
helpers are standard library only.
"""
from __future__ import annotations

import base64
import binascii
import email
import email.policy
import re
import ssl
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

from .._xml import parse_untrusted
from ..errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    SandboxUnavailable,
    ValidationError,
)
from ..formats.base import RenderedDocument
from ..lifecycle import Notification
from ..models import Invoice
from ..naming import storable_name
from ..notifications import SdiReceipt, parse_sdi_receipt
from ..signer import unwrap_signed_file
from ._http import request
from ._sdi import SDICOOP_MAX_FILE_BYTES, check_sdi_filename, receipt_notification
from .base import (
    STATUS_ERROR,
    STATUS_SUBMITTED,
    STATUS_UNKNOWN,
    Recovery,
    SubmissionResult,
    Transport,
    TransportConfig,
    TransportStatus,
)
from .environment import Environment
from .inbound import ReceivedDocument

__all__ = [
    "SdiCoopTransport",
    "SdiCoopMessage",
    "SdiCoopFault",
    "parse_sdicoop_request",
    "sdicoop_response",
    "sdicoop_fault",
    "build_soap_request",
    "SOAP_ACTIONS",
    "WSDL_ADDRESSES",
    "SDICOOP_SEND_ERRORS",
    "SDICOOP_OUTCOME_ANSWERS",
]

NS_SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
NS_TRASMISSIONE = "http://www.fatturapa.gov.it/sdi/ws/trasmissione/v1.0/types"
NS_RICEZIONE = "http://www.fatturapa.gov.it/sdi/ws/ricezione/v1.0/types"
NS_XOP = "http://www.w3.org/2004/08/xop/include"

#: ``soapAction`` of every operation, as the WSDL bindings declare them.
SOAP_ACTIONS: dict[str, str] = {
    # SdIRiceviFile_v1.0.wsdl — exposed by SdI
    "RiceviFile": "http://www.fatturapa.it/SdIRiceviFile/RiceviFile",
    # SdIRiceviNotifica_v1.0.wsdl — exposed by SdI
    "NotificaEsito": "http://www.fatturapa.it/SdIRicezioneNotifiche/NotificaEsito",
    # TrasmissioneFatture_v1.1.wsdl — exposed by the transmitter, called by SdI
    "RicevutaConsegna": "http://www.fatturapa.it/TrasmissioneFatture/RicevutaConsegna",
    "NotificaMancataConsegna": "http://www.fatturapa.it/TrasmissioneFatture/NotificaMancataConsegna",
    "NotificaScarto": "http://www.fatturapa.it/TrasmissioneFatture/NotificaScarto",
    "NotificaEsitoTrasmissione": "http://www.fatturapa.it/TrasmissioneFatture/NotificaEsito",
    "NotificaDecorrenzaTerminiTrasmissione":
        "http://www.fatturapa.it/TrasmissioneFatture/NotificaDecorrenzaTermini",
    "AttestazioneTrasmissioneFattura":
        "http://www.fatturapa.it/TrasmissioneFatture/AttestazioneTrasmissioneFattura",
    # RicezioneFatture_v1.0.wsdl — exposed by the recipient, called by SdI
    "RiceviFatture": "http://www.fatturapa.it/RicezioneFatture/RiceviFattureSdI",
    "NotificaDecorrenzaTerminiRicezione": "http://www.fatturapa.it/RicezioneFatture/NotificaDecorrenzaTermini",
}

#: ``soap:address`` of the services exposed by SdI, verbatim from the WSDL.
#: Production, and ``http://`` in the WSDL although §3.1.2 requires HTTPS on
#: TLS 1.2: the addresses to use come with the Accordo di servizio.
WSDL_ADDRESSES = {
    "SdIRiceviFile": "http://servizi.fatturapa.it/ricevi_file",
    "SdIRiceviNotifica": "http://servizi.fatturapa.it/ricevi_notifica",
}

#: ``erroreInvio_Type`` in TrasmissioneTypes_v1.1.xsd, plus EI04 from the
#: SDICoop Trasmissione instructions v3.3.
SDICOOP_SEND_ERRORS = {
    "EI01": "file allegato vuoto",
    "EI02": "servizio momentaneamente non disponibile",
    "EI03": "utente non abilitato",
    "EI04": "tipo file non corretto",
}
#: Le stesse classi degli altri canali. Un codice che non è qui è un
#: :class:`ProviderError`: si sa che SdI non ha preso il file, il perché no.
_SEND_REFUSALS: dict[str, type[ProviderError]] = {
    "EI01": DocumentRejected, "EI02": ProviderUnreachable,
    "EI03": CredentialsRejected, "EI04": DocumentRejected,
}
#: ``extra["environment"]``: quale dei due è l'indirizzo dell'accordo.
_STATED = {"test": Environment.SANDBOX, "production": Environment.PRODUCTION}
#: ``esitoNotifica_Type`` in RicezioneTypes_v1.0.xsd.
SDICOOP_OUTCOME_ANSWERS = {
    "ES00": "notifica non accettata",
    "ES01": "notifica accettata",
    "ES02": "servizio non disponibile",
}

#: Root element of the request → (service, operation, receipt kind expected).
_INBOUND = {
    (NS_TRASMISSIONE, "ricevutaConsegna"): ("TrasmissioneFatture", "RicevutaConsegna"),
    (NS_TRASMISSIONE, "notificaMancataConsegna"): ("TrasmissioneFatture", "NotificaMancataConsegna"),
    (NS_TRASMISSIONE, "notificaScarto"): ("TrasmissioneFatture", "NotificaScarto"),
    (NS_TRASMISSIONE, "notificaEsito"): ("TrasmissioneFatture", "NotificaEsito"),
    (NS_TRASMISSIONE, "notificaDecorrenzaTermini"): ("TrasmissioneFatture", "NotificaDecorrenzaTermini"),
    (NS_TRASMISSIONE, "attestazioneTrasmissioneFattura"):
        ("TrasmissioneFatture", "AttestazioneTrasmissioneFattura"),
    (NS_RICEZIONE, "fileSdIConMetadati"): ("RicezioneFatture", "RiceviFatture"),
    # RicezioneFatture_v1.0.wsdl: the operation NotificaDecorrenzaTermini
    # carries the element `fileSdI` (message notificaRicezioneFatture_Msg).
    (NS_RICEZIONE, "fileSdI"): ("RicezioneFatture", "NotificaDecorrenzaTermini"),
}

#: SOAP envelopes larger than this are refused before parsing: a 5 MB file
#: base64-encoded is under 7 MB.
_MAX_REQUEST_BYTES = 12 * 1000 * 1000


class SdiCoopFault(ValidationError):
    """A request on your SdICoop endpoint that is not one SdI sends."""


@dataclass
class SdiCoopMessage:
    """One call of SdI on your endpoint, read."""

    #: ``TrasmissioneFatture`` (receipts of what you sent) or
    #: ``RicezioneFatture`` (invoices sent to you).
    service: str
    #: The WSDL operation: ``RicevutaConsegna``, ``NotificaScarto``…,
    #: ``RiceviFatture``, ``NotificaDecorrenzaTermini``.
    operation: str
    sdi_id: str
    filename: str
    #: The file as it travelled: a receipt XML, or the invoice (maybe ``.p7m``).
    file: bytes
    #: The receipt, read with :func:`einvoice.notifications.parse_sdi_receipt`
    #: (the metadata ``MT`` for ``RiceviFatture``). ``None`` when unreadable;
    #: :attr:`problem` says why.
    receipt: SdiReceipt | None = None
    #: ``RiceviFatture`` only: the invoice XML, out of its ``.p7m`` envelope.
    invoice_xml: bytes | None = None
    metadata_filename: str | None = None
    metadata: bytes | None = None
    problem: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def to_notification(self) -> Notification | None:
        """What the lifecycle applies. ``None`` for an invoice received."""
        if self.operation == "RiceviFatture" or self.receipt is None:
            return None
        # Una decorrenza dei termini arriva anche su una fattura ricevuta.
        sent = self.service != "RicezioneFatture"
        return receipt_notification(self.receipt) if sent else self.receipt.to_notification()


# ── SOAP and MTOM ──────────────────────────────────────────────────────────

def _element(namespace: str, name: str, fields: list[tuple[str, str]]) -> str:
    inner = "".join(f"<{tag}>{value}</{tag}>" for tag, value in fields)
    return f'<t:{name} xmlns:t="{namespace}">{inner}</t:{name}>'


def _envelope(body: str) -> str:
    return (f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<soapenv:Envelope xmlns:soapenv="{NS_SOAP}"><soapenv:Header/>'
            f"<soapenv:Body>{body}</soapenv:Body></soapenv:Envelope>")


def build_soap_request(operation: str, payload: list[tuple[str, bytes | str]], *,
                       mtom: bool = True) -> tuple[bytes, dict[str, str]]:
    """``(body, headers)`` of a call to a service exposed by SdI.

    ``payload`` is the element's children in XSD order; ``bytes`` values are
    the binary ones (``File``), which travel as MTOM attachments
    (``mtom=True``, what §3.1.2 prescribes) or inline as base64.
    """
    if operation == "RiceviFile":
        namespace, element = NS_TRASMISSIONE, "fileSdIAccoglienza"
    elif operation == "NotificaEsito":
        namespace, element = NS_RICEZIONE, "fileSdI"
    else:
        raise ValueError(f"operazione SdICoop sconosciuta: {operation!r}")
    attachments: list[tuple[str, bytes]] = []
    fields: list[tuple[str, str]] = []
    for tag, value in payload:
        if isinstance(value, bytes):
            if mtom:
                cid = f"{uuid.uuid4().hex}@einvoice"
                attachments.append((cid, value))
                fields.append((tag, f'<xop:Include xmlns:xop="{NS_XOP}" href="cid:{cid}"/>'))
            else:
                fields.append((tag, base64.b64encode(value).decode("ascii")))
        else:
            fields.append((tag, escape(value)))
    envelope = _envelope(_element(namespace, element, fields)).encode("utf-8")
    action = SOAP_ACTIONS[operation]
    if not mtom:
        return envelope, {"Content-Type": "text/xml; charset=utf-8", "SOAPAction": f'"{action}"'}
    boundary = f"MIMEBoundary_{uuid.uuid4().hex}"
    root = f"root.{uuid.uuid4().hex}@einvoice"
    parts = [
        f"--{boundary}\r\nContent-Type: application/xop+xml; charset=UTF-8; type=\"text/xml\"\r\n"
        f"Content-Transfer-Encoding: binary\r\nContent-ID: <{root}>\r\n\r\n".encode() + envelope + b"\r\n"
    ]
    for cid, data in attachments:
        parts.append(f"--{boundary}\r\nContent-Type: application/octet-stream\r\n"
                     f"Content-Transfer-Encoding: binary\r\nContent-ID: <{cid}>\r\n\r\n".encode()
                     + data + b"\r\n")
    body = b"".join(parts) + f"--{boundary}--\r\n".encode()
    content_type = (f'multipart/related; type="application/xop+xml"; start="<{root}>"; '
                    f'start-info="text/xml"; boundary="{boundary}"')
    return body, {"Content-Type": content_type, "SOAPAction": f'"{action}"',
                  "MIME-Version": "1.0"}


def _resolve_mtom(body: bytes, content_type: str) -> bytes:
    """The SOAP envelope with every ``xop:Include`` replaced by base64 text."""
    if "multipart/related" not in (content_type or "").lower():
        return body
    message = email.message_from_bytes(
        b"Content-Type: " + content_type.encode("latin-1") + b"\r\nMIME-Version: 1.0\r\n\r\n" + body,
        policy=email.policy.HTTP,
    )
    if not message.is_multipart():
        raise SdiCoopFault("SdICoop: corpo multipart/related non leggibile")
    start_param = message.get_param("start")
    start = start_param.strip("<>") if isinstance(start_param, str) else ""
    parts: dict[str, bytes] = {}
    root: bytes | None = None
    for index, part in enumerate(message.iter_parts()):
        payload = part.get_payload(decode=True)
        data = payload if isinstance(payload, bytes) else b""
        cid = (part.get("Content-ID") or "").strip().strip("<>")
        if (start and cid == start) or (not start and index == 0):
            root = data
        elif cid:
            parts[cid] = data
    if root is None:
        raise SdiCoopFault("SdICoop: manca la parte principale del messaggio MTOM")

    def inline(match: re.Match[bytes]) -> bytes:
        cid = match.group(2).decode("ascii", "replace").removeprefix("cid:")
        from urllib.parse import unquote
        data = parts.get(unquote(cid))
        if data is None:
            raise SdiCoopFault(f"SdICoop: allegato {cid!r} non trovato")
        return base64.b64encode(data)

    return re.sub(rb"""<(\w+:)?Include\b[^>]*?href=["']([^"']+)["'][^>]*/>""", inline, root)


def _soap_payload(body: bytes, content_type: str) -> ET.Element:
    """The element inside ``soap:Body``."""
    if len(body) > _MAX_REQUEST_BYTES:
        raise SdiCoopFault("SdICoop: messaggio oltre la dimensione ammessa")
    xml = _resolve_mtom(body, content_type)
    if b"<!DOCTYPE" in xml.upper() or b"<!ENTITY" in xml.upper():
        # SOAP forbids DTDs (SOAP 1.1 §3); refusing them also shuts the door
        # on entity expansion before the parser sees the document. The binary
        # parts are base64 by now, and base64 has no "<".
        raise SdiCoopFault("SdICoop: DTD non ammesse in un messaggio SOAP")
    try:
        envelope = parse_untrusted(xml)
    except ET.ParseError as exc:
        raise SdiCoopFault(f"SdICoop: XML non valido ({exc})") from None
    if envelope.tag != f"{{{NS_SOAP}}}Envelope":
        raise SdiCoopFault("SdICoop: non è una busta SOAP 1.1")
    soap_body = envelope.find(f"{{{NS_SOAP}}}Body")
    if soap_body is None or len(soap_body) == 0:
        raise SdiCoopFault("SdICoop: corpo SOAP vuoto")
    return soap_body[0]


def _text(element: ET.Element, name: str) -> str | None:
    """A direct child's text by local name. The XSD declares the children
    unqualified (no ``elementFormDefault``), but namespaced ones are accepted
    rather than failing a call SdI will only repeat."""
    for child in element:
        if child.tag.rsplit("}", 1)[-1] == name:
            return (child.text or "").strip()
    return None


def _binary(element: ET.Element, name: str) -> bytes:
    text = _text(element, name)
    if text is None:
        raise SdiCoopFault(f"SdICoop: manca l'elemento {name}")
    try:
        return base64.b64decode("".join(text.split()), validate=True)
    except (binascii.Error, ValueError):
        raise SdiCoopFault(f"SdICoop: {name} non è base64") from None


# ── your endpoints: what SdI sends, what it expects back ───────────────────

def parse_sdicoop_request(body: bytes, content_type: str = "text/xml") -> SdiCoopMessage:
    """Read a call SdI made on your TrasmissioneFatture or RicezioneFatture
    endpoint. MTOM or inline base64 alike.

    A receipt that cannot be read does not raise: the call was well formed,
    SdI expects it acknowledged, and :attr:`SdiCoopMessage.problem` keeps the
    reason for whoever reconciles.

    :raises SdiCoopFault: not a SOAP call of these services. Answer it with
        :func:`sdicoop_fault`: SdI will try again.
    """
    payload = _soap_payload(body, content_type)
    namespace, _, local = payload.tag[1:].partition("}") if payload.tag.startswith("{") else ("", "", payload.tag)
    entry = _INBOUND.get((namespace, local))
    if entry is None:
        raise SdiCoopFault(f"SdICoop: elemento {local!r} non previsto dai servizi")
    service, operation = entry
    sdi_id = _text(payload, "IdentificativoSdI") or ""
    filename = _text(payload, "NomeFile") or ""
    if not sdi_id.isdigit() or not filename:
        raise SdiCoopFault("SdICoop: IdentificativoSdI o NomeFile mancanti")
    message = SdiCoopMessage(service=service, operation=operation, sdi_id=sdi_id,
                             filename=filename, file=_binary(payload, "File"))
    try:
        if operation == "RiceviFatture":
            message.metadata_filename = _text(payload, "NomeFileMetadati")
            message.metadata = _binary(payload, "Metadati")
            message.receipt = parse_sdi_receipt(message.metadata)
            _, message.invoice_xml = unwrap_signed_file(filename, message.file)
        else:
            message.receipt = parse_sdi_receipt(message.file)
    except (ValidationError, ValueError) as exc:
        message.problem = str(exc)
    return message


def sdicoop_response(message: SdiCoopMessage) -> tuple[int, dict[str, str], bytes]:
    """``(status, headers, body)`` to answer SdI with.

    ``RiceviFatture`` has an output in the WSDL: ``rispostaRiceviFatture`` with
    ``Esito`` ``ER01`` (presa in carico) — answer it only once the invoice is
    safely stored. Every other operation is one-way: an empty ``202``, as the
    WS-I Basic Profile prescribes for one-way SOAP over HTTP.
    """
    if message.operation == "RiceviFatture":
        body = _envelope(_element(NS_RICEZIONE, "rispostaRiceviFatture", [("Esito", "ER01")]))
        return 200, {"Content-Type": "text/xml; charset=utf-8"}, body.encode("utf-8")
    return 202, {}, b""


def sdicoop_fault(reason: str) -> tuple[int, dict[str, str], bytes]:
    """A SOAP 1.1 Fault (HTTP 500): the call was not taken, SdI retries."""
    body = _envelope(f"<soapenv:Fault><faultcode>soapenv:Client</faultcode>"
                     f"<faultstring>{escape(reason[:500])}</faultstring></soapenv:Fault>")
    return 500, {"Content-Type": "text/xml; charset=utf-8"}, body.encode("utf-8")


# ── the client ─────────────────────────────────────────────────────────────

def _is_soap(response: Any) -> bool:
    """Un ``Fault`` arriva con HTTP 500, ed è una risposta da leggere."""
    return b"Envelope" in response.content


def _maybe_taken(operation: str, why: str, raw: dict[str, Any]) -> OutcomeUnknown:
    return OutcomeUnknown(
        f"SdICoop {operation}: esito sconosciuto ({why}). SdI potrebbe aver ricevuto il file: attendere "
        "le notifiche prima di ritrasmettere, e ritrasmettere solo con lo STESSO nome file (SdI scarta un "
        "nome ripetuto, 00002).", raw={**raw, "operation": operation})


class SdiCoopTransport(Transport):
    """Send files to SdI on SdIRiceviFile, over mutual TLS.

    ``config.base_url``: the SdIRiceviFile endpoint of your Accordo di servizio
    (test or production). ``extra``:

    ======================  ============================================================
    ``client_cert``         PEM of the client certificate issued by the Sistema di
                            Accreditamento (path)
    ``client_key``          its private key (path); ``client_key_password`` if any
    ``ca_file``             CA bundle that signs SdI's server certificate (path)
    ``notifica_url``        SdIRiceviNotifica endpoint, for :meth:`send_customer_outcome`
    ``mtom``                ``True`` (default, §3.1.2) or ``False`` for inline base64
    ``environment``         ``"test"``: ``base_url`` e ``notifica_url`` sono gli
                            indirizzi di prova dell'accordo. ``"production"``: sono
                            quelli veri
    ======================  ============================================================

    In prova l'indirizzo arriva con l'accreditamento: si passa come
    ``sandbox_base_url``, oppure come ``base_url`` con
    ``extra["environment"] = "test"``.

    There is no status to poll on SdICoop: SdI calls your TrasmissioneFatture
    endpoint. :meth:`fetch_status` says so instead of inventing one.
    """

    name = "sdicoop"
    #: Lo stato non si chiede: lo portano le chiamate di SdI.
    without = frozenset({"status"})
    preset_transports = ("sdicoop",)
    default_preset = "sdicoop"
    production_urls = tuple(url.replace("http://", "https://") for url in WSDL_ADDRESSES.values())
    simulator_defaults: ClassVar[dict[str, Any]] = {"client_cert": "simulator", "client_key": "simulator"}

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        config = self.config
        extra = config.extra
        stated = str(extra.get("environment") or "").lower()
        legacy = self._gate.legacy
        if stated == "production" and self._gate.environment is Environment.SANDBOX and not legacy:
            raise SandboxUnavailable(
                "SdICoop: extra['environment']='production' dice che base_url è l'indirizzo vero, "
                "e l'ambiente chiesto è una prova. Usare environment='production', oppure "
                "sandbox_base_url con l'indirizzo di prova dell'accordo.", provider="sdicoop",
                sandbox_status="private")
        endpoint = self.route(config.base_url, simulated=self.production_urls[0])
        if not endpoint:
            raise ProviderConfigError(
                "SdICoop: 'base_url' = l'indirizzo di SdIRiceviFile del tuo accordo di servizio "
                "(test o produzione). Non c'è un indirizzo predefinito: arriva con l'accreditamento.")
        if not endpoint.lower().startswith("https://"):
            raise ProviderConfigError("SdICoop: l'indirizzo deve essere https:// (TLS 1.2, §3.1.2)")
        if not (extra.get("client_cert") and extra.get("client_key")):
            raise ProviderConfigError(
                "SdICoop: 'client_cert' e 'client_key' (in extra) richiesti: il certificato "
                "rilasciato dal Sistema di Accreditamento")
        self.endpoint = endpoint
        if legacy:
            # Lo dice l'accordo, con le sue parole: riportato, mai indovinato.
            self.environment = stated if stated in _STATED else "unknown"
            if stated in _STATED:
                self._gate.settle(_STATED[stated])

    @classmethod
    def declared_sandbox_url(cls, config: TransportConfig) -> str | None:
        declared = super().declared_sandbox_url(config)
        if declared is None and str((config.extra or {}).get("environment") or "").lower() == "test":
            return config.base_url
        return declared

    def _tls(self) -> ssl.SSLContext:
        extra = self.config.extra
        ctx = ssl.create_default_context(cafile=extra.get("ca_file"))
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(str(extra["client_cert"]), str(extra["client_key"]),
                            password=extra.get("client_key_password"))
        return ctx

    async def _call(self, url: str, operation: str,
                    payload: list[tuple[str, bytes | str]]) -> ET.Element:
        body, headers = build_soap_request(operation, payload,
                                           mtom=bool(self.config.extra.get("mtom", True)))
        given = self.config.extra.get("http_client")
        wire = self.wire
        # Il certificato serve a chi apre TLS davvero: un filo simulato non
        # deve pretendere che i file esistano.
        client: Any = self._gate.guard(given) if given is not None else wire.http(
            timeout=self.config.timeout, verify=True if wire.simulated else self._tls())
        try:
            resp = await request("POST", url, content=body, headers=headers, client=client, keep=_is_soap)
        except OutcomeUnknown as exc:
            raise _maybe_taken(operation, str(exc), exc.raw) from None
        except ProviderError as exc:
            exc.raw["operation"] = operation
            raise
        finally:
            if given is None:
                await client.aclose()
        try:
            payload_el = _soap_payload(resp.content, resp.headers.get("content-type", ""))
        except SdiCoopFault as exc:
            raise _maybe_taken(operation, f"risposta HTTP {resp.status_code} non leggibile: {exc}",
                               {"status_code": resp.status_code}) from None
        if payload_el.tag.rsplit("}", 1)[-1] == "Fault":
            fault = _text(payload_el, "faultstring") or "Fault"
            raise ProviderError(f"SdICoop {operation}: SOAP Fault: {fault}",
                                raw={"status_code": resp.status_code, "fault": fault,
                                     "operation": operation})
        return payload_el

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Manda il file. ``sdi_id`` è l'``IdentificativoSdI``.

        Un ``Errore`` di SdI è un'eccezione, col codice in ``code``: il file non
        è stato preso. Senza ``environment=`` è un risultato ``error``, come nella
        0.12, con ``raw["retryable"]`` che dice se si può rimandare.

        :raises DocumentRejected: EI01 (file vuoto), EI04 (tipo non corretto).
        :raises ProviderUnreachable: EI02, il servizio non è disponibile: si può
            rimandare.
        :raises CredentialsRejected: EI03, il canale non è abilitato.
        :raises OutcomeUnknown: la risposta non è arrivata o non si legge.
        """
        invoice.validate()
        filename = check_sdi_filename(rendered.filename)
        if not rendered.content:
            raise ValidationError("SdICoop: file vuoto (SdI risponderebbe EI01)")
        if len(rendered.content) > SDICOOP_MAX_FILE_BYTES:
            raise ValidationError(
                f"SdICoop: il file pesa {len(rendered.content)} byte, oltre i 5 MB ammessi "
                "(specifiche tecniche SdI §3.1.2)")
        answer = await self._call(self.endpoint, "RiceviFile",
                                  [("NomeFile", filename), ("File", rendered.content)])
        sdi_id = _text(answer, "IdentificativoSdI")
        received = _text(answer, "DataOraRicezione")
        error = _text(answer, "Errore")
        raw: dict[str, Any] = {"IdentificativoSdI": sdi_id, "DataOraRicezione": received,
                               "Errore": error, "environment": str(self.environment)}
        if not error and not sdi_id:
            raise _maybe_taken("RiceviFile", "la risposta non porta né IdentificativoSdI né Errore", raw)
        if error:
            kind = _SEND_REFUSALS.get(error, ProviderError)
            meaning = SDICOOP_SEND_ERRORS.get(error, "codice non documentato")
            raw["retryable"] = kind.retryable
            if self._gate.legacy:
                return SubmissionResult(
                    transport=self.name, status=STATUS_ERROR, provider_id=filename, sdi_id=sdi_id,
                    filename=filename, message=f"SdI ha rifiutato l'invio: {error} {meaning}", raw=raw)
            raise kind(f"SdICoop: SdI non ha preso il file: {error}, {meaning}.", code=error, raw=raw)
        return SubmissionResult(
            transport=self.name, status=STATUS_SUBMITTED, provider_id=filename, sdi_id=sdi_id,
            filename=filename, message=f"Ricevuto da SdI il {received}", raw=raw)

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """SdI non ha un servizio di ricerca: lo dicono le sue ricevute."""
        return Recovery.unknown(
            f"SdICoop: se SdI ha ricevuto {rendered.filename}, le sue ricevute arrivano sul tuo endpoint "
            "TrasmissioneFatture. Se dopo qualche ora non c'è niente, ritrasmettere lo stesso file con lo "
            "stesso nome: SdI scarta un nome ripetuto (00002) e non ne crea una seconda.",
            safe_to_resend=True)

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        return TransportStatus(
            transport=self.name, provider_id=provider_id, status=STATUS_UNKNOWN,
            message="SdICoop non ha un servizio di stato: gli esiti arrivano sul tuo endpoint "
                    "TrasmissioneFatture (parse_sdicoop_request).")

    async def send_customer_outcome(self, sdi_id: str, filename: str, xml: bytes) -> dict[str, Any]:
        """Send the committente's outcome (``EC``) on SdIRiceviNotifica.

        Returns ``{"esito": "ES01", "meaning": …, "scarto": SdiReceipt | None}``;
        ``ES00`` carries SdI's ``ScartoEsito`` (the ``SE`` message), read.
        """
        extra = self.config.extra
        url = self.route(extra.get("notifica_url"), field="notifica_url",
                         declared=str(extra.get("environment") or "").lower() == "test",
                         simulated=self.production_urls[1])
        if not url:
            raise ProviderConfigError("SdICoop: 'notifica_url' (in extra) richiesto: "
                                      "l'indirizzo di SdIRiceviNotifica del tuo accordo")
        if not str(url).lower().startswith("https://"):
            raise ProviderConfigError("SdICoop: 'notifica_url' deve essere https:// (TLS 1.2 a "
                                      "mutua autenticazione, §3.1.2)")
        if not str(sdi_id).isdigit():
            raise ValidationError("SdICoop: IdentificativoSdI numerico richiesto")
        answer = await self._call(str(url), "NotificaEsito", [
            ("IdentificativoSdI", str(sdi_id)), ("NomeFile", filename), ("File", xml)])
        esito = _text(answer, "Esito") or ""
        scarto: SdiReceipt | None = None
        for child in answer:
            if child.tag.rsplit("}", 1)[-1] == "ScartoEsito":
                try:
                    scarto = parse_sdi_receipt(_binary(child, "File"))
                except (ValidationError, SdiCoopFault):
                    scarto = None
        return {"esito": esito, "meaning": SDICOOP_OUTCOME_ANSWERS.get(esito), "scarto": scarto,
                "at": datetime.now().astimezone().isoformat()}

    def parse_received(self, payload: dict) -> ReceivedDocument | None:
        """An invoice SdI delivered to your RicezioneFatture endpoint, with its file:
        ``{"body": bytes, "content_type": str}``. ``None`` if the call is a receipt.

        Answer with :func:`sdicoop_response` only once it is stored: until then SdI
        calls again. ``received_at`` is now: SdI's call is the delivery, and carries no
        date.

        :raises SdiCoopFault: not a call of SdI's.
        """
        body = payload.get("body")
        if not body:
            return None
        message = parse_sdicoop_request(body, str(payload.get("content_type") or "text/xml"))
        if message.operation != "RiceviFatture":
            return None
        told = message.receipt
        return ReceivedDocument(
            self.name, message.sdi_id, content=message.file, filename=storable_name(message.filename),
            sdi_id=message.sdi_id, received_at=self._now(),
            raw={"metadata": dict(told.raw) if told else None, "problem": message.problem},
            environment=self._stamp())

    def parse_notification(self, payload: dict) -> Notification | None:
        """``{"body": bytes, "content_type": str}`` of a call on your endpoint."""
        body = payload.get("body")
        if not body:
            return None
        return parse_sdicoop_request(body, str(payload.get("content_type") or "text/xml")).to_notification()
