"""ISDS, le caselle dati ceche (datové schránky): la fattura nella casella di chi la riceve.

Il contratto sono i servizi web allegati al regolamento del sistema, nella versione del 26/6/2026
(https://datovka.gov.cz/info/cs/80.html), letti il 2026-12-26: WSDL, XSD, e i manuali sui messaggi, sulla
ricerca delle caselle e sull'accesso.

* **Chi riceve** è una casella. Si cerca nell'elenco dall'IČO di chi compra (``registration_number``, o una partita
  IVA ceca di otto cifre); ``extra["boxes"]``, da IČO a casella, la dice senza cercarla. Di un ente che ne ha più
  d'una vale la principale.
* **Gratuito o a pagamento.** Verso un ente pubblico il messaggio è gratuito. Fra privati è una «poštovní datová
  zpráva», che si paga, e parte solo con ``extra["paid_messages"]=True``. Per una casella scritta in
  ``extra["boxes"]`` questo controllo non si fa: il tipo lo sceglie il sistema.
* **Lo stato** dice se il messaggio è nella casella e se qualcuno ci è entrato. Che cosa pensi della fattura chi
  la riceve, ISDS non lo sa.
* **Le prove** sono la ricevuta di consegna e il messaggio com'è partito, col sigillo del gestore (``.zfo``).

Qui non si riceve. L'unica chiamata che elenca i messaggi arrivati (``GetListOfReceivedMessages``) li fa risultare
notificati, e nella stessa casella arrivano gli atti del fisco e dei tribunali: da quel momento decorrono i termini.
"""
from __future__ import annotations

import base64
import re
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree as ET
from xml.sax.saxutils import quoteattr

from ..._clock import start_of
from ..._xml import parse_untrusted
from ...errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
    ValidationError,
)
from ...formats.base import RenderedDocument, xml_text
from ...models import Invoice, Party
from ...naming import storable_name
from .. import _http
from .._document import document_in
from .._fields import identifier, read_path, strings_at, xml_fields
from .._hub_inbound import document_bytes, moment
from .._legacy import Late
from ..base import (
    STATUS_DELIVERED,
    STATUS_NOT_DELIVERED,
    STATUS_SUBMITTED,
    STATUS_UNKNOWN,
    Recovery,
    SubmissionResult,
    Transport,
    TransportConfig,
    TransportStatus,
)
from ..inbound import Evidence
from ._wsse import blames_the_caller, element

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = ["IsdsTransport"]

#: Lo spazio dei nomi dei WSDL e degli XSD. Gli esempi del manuale della ricerca ne mostrano un altro (v30).
_NAMESPACE = "http://isds.czechpoint.cz/v20"
_SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
_INSTANCE = "http://www.w3.org/2001/XMLSchema-instance"
_PLACES = {
    **dict.fromkeys(("CreateMessage", "SignedSentMessageDownload", "DummyOperation"), "/DS/dz"),
    **dict.fromkeys(("GetDeliveryInfo", "GetSignedDeliveryInfo", "GetListOfSentMessages",
                     "GetMessageStateChanges"), "/DS/dx"),
    "ISDSSearch3": "/DS/df"}
#: Tutti i campi della busta, nell'ordine dello schema: ci devono essere anche vuoti.
_ENVELOPE = (
    "dmSenderOrgUnit", "dmSenderOrgUnitNum", "dbIDRecipient", "dmRecipientOrgUnit", "dmRecipientOrgUnitNum",
    "dmToHands", "dmAnnotation", "dmRecipientRefNumber", "dmSenderRefNumber", "dmRecipientIdent", "dmSenderIdent",
    "dmLegalTitleLaw", "dmLegalTitleYear", "dmLegalTitleSect", "dmLegalTitlePar", "dmLegalTitlePoint",
    "dmPersonalDelivery", "dmAllowSubstDelivery")
_ALPHABET = "abcdefghijkmnpqrstuvwxyz23456789"
#: I codici che non cominciano per «00»: a chi chiama manca un diritto, o la sua casella è chiusa; ISDS chiede di
#: rallentare; il contenuto non è ancora pronto, o è già stato cancellato.
_NOT_ADMITTED = frozenset({"1004", "1201", "1218"})
_BUSY = frozenset({"3005", "3008", "3009"})
_NO_CONTENT = frozenset({"1219", "1229"})
#: Un messaggio cancellato o messo via: com'era finito lo dicono gli eventi. EV3 non recapitabile, EV8 antivirus.
_ARCHIVED, _STOPPED = frozenset({"9", "10"}), ("EV3", "EV8")
#: Le descrizioni degli eventi. Il manuale le mostra tutte in un ``dmEvent`` solo, lo schema uno per evento.
_EVENTS = "dmEvents.dmEvent.dmEventDescr"
#: Quanti messaggi porta un elenco quando non si chiede un numero, e dopo quanto un messaggio c'è di sicuro: il
#: controllo antivirus dura al massimo quattro minuti.
_PAGE, _SETTLED, _SLACK = 1000, timedelta(minutes=10), timedelta(minutes=5)
_BLOCKED = re.compile(r"blocked until:\s*([\d:]{4,8})")


class IsdsTransport(Transport):
    """I servizi web di ISDS, con il nome e la password di un utente della casella."""

    name = "isds"
    preset_transports = ("hub",)
    default_preset = "isds"
    merges_preset_extra = True

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        config, preset = self.config, self.preset
        self.name = config.name or self.name
        self._url = (self.route(config.base_url, live=preset.base_url if preset else None,
                                test=preset.sandbox_url if preset else None) or "").rstrip("/")
        self._words = {**((preset.extra if preset else {}).get("status_map") or {}),
                       **(config.extra.get("status_map") or {})}
        self._boxes: dict[str, str] = {}
        self._late = Late(self._gate.legacy)
        with self._late:
            _http.require_tls(self._url)
            self._boxes = self._known_boxes()

    def _known_boxes(self) -> dict[str, str]:
        """``extra["boxes"]``. :raises ProviderConfigError: una voce non è un IČO con la sua casella."""
        given = self.config.extra.get("boxes") or {}
        if not isinstance(given, Mapping):
            raise ProviderConfigError(f"{self.name}: extra['boxes'] è un dizionario, da IČO a casella dati")
        found: dict[str, str] = {}
        for position, (subject, box) in enumerate(given.items(), start=1):
            key, place = _ico(subject), str(box or "").strip().lower()
            if key is None or not _is_box(place):
                raise ProviderConfigError(f"{self.name}: extra['boxes'], voce {position}: servono un IČO, fino a otto "
                                          "cifre, e una casella di sette caratteri, l'ultimo di controllo")
            found[key] = place
        return found

    # ── le chiamate ────────────────────────────────────────────────────
    async def _call(self, operation: str, content: str = "", *, document: bool = False) -> dict[str, Any]:
        """Una chiamata, e ciò che ISDS risponde.

        :raises ProviderError: ISDS ha detto di no; ``code`` è il suo codice, e la classe dice che cosa farne.
        """
        self._late.tell()
        envelope = (
            f'<?xml version="1.0" encoding="UTF-8"?><soapenv:Envelope xmlns:soapenv="{_SOAP}"><soapenv:Header/>'
            f'<soapenv:Body><{operation} xmlns="{_NAMESPACE}" xmlns:xsi="{_INSTANCE}">{content}</{operation}>'
            "</soapenv:Body></soapenv:Envelope>").encode()
        named = f"{self.config.username or ''}:{self.config.password or ''}".encode()
        response = await _http.request(
            "POST", self._url + _PLACES[operation], content=envelope, timeout=self.config.timeout, wire=self.wire,
            document=document, explain=_why_not_admitted, keep=_is_envelope,
            headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": '""',
                     "Authorization": f"Basic {base64.b64encode(named).decode('ascii')}"})
        body = read_path(xml_fields(response.content), "Body")
        answer = read_path(body, f"{operation}Response")
        code, told = _status(answer)
        if code is not None and isinstance(answer, dict):
            if code.startswith("00"):
                return answer
            raise self._refusal(code, told, answer, document=document)
        raw = {"status_code": response.status_code, "body": response.content[:1000].decode("utf-8", "replace")}
        why = str(read_path(body, "Fault.faultstring") or "la risposta non è quella del servizio")
        if document and not blames_the_caller(body):
            raise OutcomeUnknown(f"{self.name}: {why}. Il messaggio potrebbe essere partito: verificare prima di "
                                 "ritrasmettere.", raw=raw)
        raise ProviderError(f"{self.name}: {why}", raw=raw)

    async def _ask(self, operation: str, content: str = "") -> dict[str, Any]:
        """Una lettura. In SOAP è una POST come le altre, ma ripeterla non cambia niente."""
        for attempt in range(_http.DEFAULT_RETRIES):
            try:
                return await self._call(operation, content)
            except ProviderUnreachable:
                await _http._sleep(_http._backoff(attempt))
        return await self._call(operation, content)

    def _refusal(self, code: str, told: str, answer: dict[str, Any], *, document: bool) -> ProviderError:
        kind = (CredentialsRejected if code in _NOT_ADMITTED else RateLimited if code in _BUSY
                else DocumentRejected if document else ProviderError)
        return kind(f"{self.name}: {told or 'ISDS non dice perché'} [{code}]", raw=answer, code=code)

    # ── la casella di chi riceve ───────────────────────────────────────
    async def find_boxes(self, registration_number: str) -> list[dict[str, Any]]:
        """Le caselle di un soggetto, dal suo IČO: ``dbID``, ``dbType``, ``dbName``, ``dbAddress``, e in
        ``dbSendOptions`` che cosa ci si può mandare: ``DZ`` messaggi gratuiti, ``PDZ`` e ``ALL`` a pagamento,
        ``NONE`` e ``DISABLED`` niente. L'elenco di ISDS si aggiorna ogni tre ore.

        :raises ValueError: non è un IČO.
        """
        key = _ico(registration_number)
        if key is None:
            raise ValueError(f"{self.name}: un IČO è un numero, fino a otto cifre")
        answer = await self._ask("ISDSSearch3", _filled(
            ("searchText", "searchType", "searchScope", "page", "pageSize"),
            {"searchText": key, "searchType": "ICO", "page": "0", "pageSize": "100"}))
        return _rows(answer, "dbResults.dbResult")

    async def _box_of(self, buyer: Party) -> str:
        """La casella di chi compra.

        :raises ValidationError: non si sa quale sia, o scriverle si paga e nessuno l'ha chiesto.
        :raises DocumentRejected: per l'elenco di ISDS una casella che riceve non c'è.
        """
        key = _ico_of(buyer)
        if key is None:
            raise ValidationError(f"{self.name}: la casella si trova dall'IČO di chi compra, un soggetto ceco: in "
                                  "registration_number, o in una partita IVA di otto cifre")
        if key in self._boxes:
            return self._boxes[key]
        found = await self.find_boxes(key)
        # Le caselle «na žádost» (…_REQ) sono in più: uffici, sedi. La principale non lo è.
        main = [one for one in found if not str(one.get("dbType")).strip().endswith("_REQ")] if found[1:] else found
        if len(main) != 1 and found:
            raise ValidationError(f"{self.name}: chi compra ha {len(found)} caselle, e nessuna è di sicuro la "
                                  "principale: dire quale in extra['boxes']. Le elenca find_boxes.")
        admits = str(main[0].get("dbSendOptions")).strip() if main else ""
        box = str(main[0].get("dbID") or "").strip() if main else ""
        if admits not in ("DZ", "PDZ", "ALL") or not box:
            raise DocumentRejected(f"{self.name}: chi compra non ha una casella dati che può ricevere questo "
                                   "messaggio. Non è partito niente.", raw={"dbResults": found})
        if admits != "DZ" and not self.config.extra.get("paid_messages"):
            raise ValidationError(f"{self.name}: chi compra non è un ente pubblico, e un messaggio fra privati si paga "
                                  "(poštovní datová zpráva). Se va bene: extra['paid_messages']=True.")
        return box

    # ── l'invio ────────────────────────────────────────────────────────
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Manda la fattura alla casella di chi compra. ``provider_id`` è il numero del messaggio.

        I PDF allegati alla fattura viaggiano anche come file a parte: chi apre la casella legge quelli.

        :raises ValidationError: manca l'IČO di chi compra, o il messaggio sarebbe a pagamento.
        :raises DocumentRejected: ISDS non ha preso il messaggio, che non risulta da nessuna parte.
        """
        invoice.validate()
        self._late.tell()
        sale = document_in(rendered, invoice)
        files = self._files(rendered, sale)
        box, sent_at = await self._box_of(sale.buyer), self._now()
        named = "Dobropis" if sale.document_type.is_credit_note else "Faktura"
        about = _filled(_ENVELOPE, {
            "dbIDRecipient": box, "dmAnnotation": f"{named} {_plain(sale.number)}"[:255],
            "dmSenderRefNumber": _reference(sale), "dmPersonalDelivery": "false"})
        try:
            answer = await self._call(
                "CreateMessage", f"<dmEnvelope>{about}</dmEnvelope><dmFiles>{files}</dmFiles>", document=True)
            if identifier(answer.get("dmID")) is None:
                raise OutcomeUnknown(f"{self.name}: la risposta non porta il numero del messaggio, che potrebbe essere "
                                     "partito: verificare prima di ritrasmettere.", raw=answer)
        except OutcomeUnknown as exc:
            exc.raw.update({"sent_at": sent_at.isoformat(), "box": box})
            raise
        return self._sent(rendered, answer, "ISDS ha preso il messaggio. Lo stato dice quando è nella casella")

    def _sent(self, rendered: RenderedDocument, answer: dict[str, Any], message: str) -> SubmissionResult:
        return SubmissionResult(transport=self.name, status=STATUS_SUBMITTED, raw=answer, message=message,
                                provider_id=identifier(answer.get("dmID")), filename=rendered.filename)

    def _files(self, rendered: RenderedDocument, sale: Invoice) -> str:
        """La fattura e i suoi PDF. :raises ValidationError: la fattura non è un XML né un PDF."""
        try:
            readable = _is_pdf(rendered.content) or parse_untrusted(rendered.content) is not None
        except ET.ParseError:
            readable = False
        if not readable:
            raise ValidationError(f"{self.name}: il file non è un XML né un PDF")
        return _file("main", rendered.filename, rendered.content) + "".join(
            _file("enclosure", one.filename, one.content) for one in sale.attachments if _is_pdf(one.content))

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """Cerca il messaggio fra quelli mandati, dal numero della fattura e dalla casella di chi riceve.

        Nell'elenco un messaggio può comparire dopo qualche minuto: prima di dieci, che non ci sia non vuol dire niente.
        """
        sale, told = document_in(rendered, invoice), raw or {}
        sent_at, now = moment(told.get("sent_at")), self._now()
        since = sent_at - _SLACK if sent_at else min(start_of(sale.date), now - _SLACK)
        listed = _rows(await self._ask("GetListOfSentMessages", _filled(
            ("dmFromTime", "dmToTime", "dmSenderOrgUnitNum", "dmStatusFilter", "dmOffset", "dmLimit"),
            {"dmFromTime": _written(since), "dmStatusFilter": "-1", "dmOffset": "1"})), "dmRecords.dmRecord")
        for one in listed:
            if (_plain(one.get("dmSenderRefNumber")) == _reference(sale) and identifier(one.get("dmID"))
                    and told.get("box") in (None, one.get("dbIDRecipient"))):
                return Recovery.received(self._sent(rendered, one, "Trovato fra i messaggi mandati"))
        if sent_at is None or now - sent_at < _SETTLED or len(listed) >= _PAGE:
            return Recovery.unknown(
                f"{self.name}: il messaggio non è fra quelli mandati, ma non basta per dire che non sia partito. "
                "Guardare di nuovo quando sono passati dieci minuti dall'invio, prima di ritrasmettere.")
        return Recovery.not_received(f"{self.name}: dopo dieci minuti il messaggio non è fra quelli mandati. Si può "
                                     "ritrasmettere.")

    # ── dopo l'invio ───────────────────────────────────────────────────
    async def check_access(self) -> bool:
        """L'operazione che non fa niente (``DummyOperation``): basta a provare il nome e la password."""
        await self._ask("DummyOperation")
        return True

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """Dov'è il messaggio, con l'ultimo evento a parole. ``delivered`` vuol dire nella casella. Per la legge è
        notificato da subito a chi riceve come autorità pubblica, agli altri quando qualcuno ci entra o dopo dieci
        giorni.

        Per controllare molti messaggi ISDS vuole :meth:`fetch_statuses`.
        """
        answer = await self._ask("GetDeliveryInfo", element("dmID", provider_id))
        delivery = read_path(answer, "dmDelivery")
        state, told = identifier(read_path(delivery, "dmMessageStatus")), list(strings_at(delivery, _EVENTS))
        if state is None:
            raise ProviderError(f"{self.name}: la risposta non porta lo stato del messaggio", raw=answer)
        status = self._words.get(state, STATUS_UNKNOWN)
        if state in _ARCHIVED:
            arrived = moment(read_path(delivery, "dmDeliveryTime")) and not any(
                one.startswith(_STOPPED) for one in told)
            status = STATUS_DELIVERED if arrived else STATUS_NOT_DELIVERED
        return TransportStatus(transport=self.name, provider_id=provider_id, status=status, sdi_status=state,
                               message=_plain(told[-1]) if told else None, raw=delivery)

    async def fetch_statuses(self, *, since: date | datetime) -> list[TransportStatus]:
        """I messaggi mandati che hanno cambiato stato da quel momento, ognuno col suo ultimo stato.

        ISDS ricorda quindici giorni. Un cambiamento può comparire con un po' di ritardo: ripartire da qualche minuto
        prima dell'ultima lettura. Un messaggio fermato dall'antivirus qui non c'è, e lo dice :meth:`fetch_status`.
        """
        answer = await self._ask("GetMessageStateChanges", _filled(
            ("dmFromTime", "dmToTime"), {"dmFromTime": _written(start_of(since))}))
        last: dict[str, tuple[datetime, dict[str, Any]]] = {}
        for one in _rows(answer, "dmRecords.dmRecord"):
            key, at = identifier(one.get("dmID")), moment(one.get("dmEventTime"))
            if key and at and (key not in last or last[key][0] <= at):
                last[key] = (at, one)
        return [self._changed(key, one) for key, (_, one) in last.items()]

    def _changed(self, key: str, change: dict[str, Any]) -> TransportStatus:
        state = identifier(change.get("dmMessageStatus"))
        return TransportStatus(transport=self.name, provider_id=key, sdi_status=state, raw=change,
                               status=self._words.get(state or "", STATUS_UNKNOWN))

    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """La ricevuta di consegna e il messaggio com'è partito, col sigillo del gestore di ISDS.

        Il messaggio si scarica finché ISDS lo tiene: novanta giorni da quando chi riceve è entrato nella casella, tre
        anni se non c'è mai entrato. La ricevuta resta anche dopo. Vuoto finché il messaggio non è nella casella.
        """
        seen = await self.fetch_status(provider_id)
        if seen.status == STATUS_SUBMITTED:
            return []
        arrived_at = moment(read_path(seen.raw, "dmDeliveryTime"))
        kind = "delivery" if seen.status == STATUS_DELIVERED else "receipt"
        wanted = [(kind, "GetSignedDeliveryInfo", "dorucenka")]
        if arrived_at is not None:  # ciò che l'antivirus ha fermato non si scarica
            wanted.append(("original", "SignedSentMessageDownload", "zprava"))
        found = [await self._sealed(provider_id, *one, at=arrived_at) for one in wanted]
        return [one for one in found if one is not None]

    async def _sealed(self, provider_id: str, kind: str, operation: str, called: str, *,
                      at: datetime | None) -> Evidence | None:
        """Un file firmato da ISDS; ``None`` se non c'è ancora, o non c'è più."""
        try:
            answer = await self._ask(operation, element("dmID", provider_id))
        except ProviderError as exc:
            if exc.code in _NO_CONTENT:
                return None
            raise
        content = document_bytes(answer.get("dmSignature"))
        if content is None:
            raise ProviderError(f"{self.name}: la risposta non porta il file firmato", raw=answer)
        return Evidence(self.name, provider_id, kind, content, at=at, environment=self._stamp(),
                        filename=storable_name(f"{provider_id}-{called}.zfo"))


def _filled(names: Iterable[str], values: Mapping[str, str]) -> str:
    """Gli elementi in ordine. Quelli senza valore vanno scritti lo stesso, come ``nil``."""
    return "".join(element(name, values[name]) if name in values else f'<{name} xsi:nil="true"/>' for name in names)


def _status(answer: Any) -> tuple[str | None, str]:
    """Il codice e il testo con cui ISDS dice com'è andata: ``dmStatus`` dei messaggi, ``dbStatus`` delle caselle."""
    for kind in ("dm", "db"):
        code = identifier(read_path(answer, f"{kind}Status.{kind}StatusCode"))
        if code is not None:
            return code, str(read_path(answer, f"{kind}Status.{kind}StatusMessage") or "")
    return None, ""


def _rows(answer: Any, path: str) -> list[dict[str, Any]]:
    """Le voci di un elenco: nessuna, una da sola, o tante."""
    found = read_path(answer, path)
    return [one for one in (found if isinstance(found, list) else [found]) if isinstance(one, dict)]


def _written(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_envelope(response: Any) -> bool:
    """Un errore scritto in SOAP: il manuale non dice con quale stato HTTP arriva, SOAP 1.1 vuole 500."""
    return response.status_code in (400, 500) and b"Envelope" in response.content


def _why_not_admitted(response: Any) -> str:
    """Un 401 è una pagina web: che cosa dice di chi chiama."""
    if response.status_code != 401:
        return ""
    until = _BLOCKED.search(response.text)
    if until:
        return f"troppi accessi sbagliati: l'utente è bloccato fino alle {until[1]}, ora di Praga"
    if "neumoznil prihlaseni" in response.text:
        return "ISDS ha bloccato l'indirizzo da cui si chiama, per troppi accessi sbagliati"
    return "il nome o la password non sono giusti, o la password è scaduta: si cambia nel portale delle caselle"


def _is_pdf(content: bytes) -> bool:
    return content.startswith(b"%PDF")


def _file(role: str, name: str, content: bytes) -> str:
    """Un file del messaggio. ISDS confronta l'estensione e il tipo col contenuto, e non prende chi si contraddice."""
    mime, suffix = ("application/pdf", ".pdf") if _is_pdf(content) else ("application/xml", ".xml")
    shown = storable_name(name)
    shown = shown if shown.lower().endswith(suffix) else shown + suffix
    return (f'<dmFile dmMimeType="{mime}" dmFileMetaType="{role}" dmFileDescr={quoteattr(xml_text(shown))}>'
            f"<dmEncodedContent>{base64.b64encode(content).decode('ascii')}</dmEncodedContent></dmFile>")


def _plain(value: Any) -> str:
    """Un testo senza i caratteri che ISDS toglie, e con gli spazi come li riscrive (manuale dei messaggi, §1.3.5)."""
    return " ".join("".join(one for one in str(value or "") if one.isprintable() or one.isspace()).split())


def _reference(sale: Invoice) -> str:
    """Il numero della fattura nel campo «naše číslo jednací», da cui il messaggio si ritrova."""
    return _plain(sale.number)[:50].rstrip()


def _ico(value: Any) -> str | None:
    """Un IČO, con i suoi zeri davanti."""
    given = "".join(str(value or "").split())
    return given.zfill(8) if re.fullmatch(r"[0-9]{1,8}", given) else None


def _ico_of(buyer: Party) -> str | None:
    """L'IČO di chi compra. Una partita IVA ceca di otto cifre lo contiene; una più lunga è di una persona."""
    if buyer.country_code != "CZ":
        return None
    bare = buyer.normalized_vat() if buyer.vat_number else ""
    return _ico(buyer.registration_number) or (_ico(bare) if len(bare) == 8 else None)


def _is_box(value: str) -> bool:
    """L'identificativo di una casella: l'ultimo carattere è di controllo (Luhn in base 32, §1.3.4.1)."""
    if len(value) != 7 or not set(value) <= set(_ALPHABET):
        return False
    codes = [_ALPHABET.index(one) * (1 + position % 2) for position, one in enumerate(value[:6])]
    return _ALPHABET[-sum(code // 32 + code % 32 for code in codes) % 32] == value[6]
