"""Ciò che arriva da Aruba: le fatture ricevute, le ricevute di SdI, l'esito committente.

Da https://fatturazioneelettronica.aruba.it/apidoc/docs.html (1.25.0), letta il 26/12/2026:

* l'elenco è ``GET /services/invoice/in/findByUsername`` (§9.1), fino a 100 voci per pagina e
  senza i file. ``creationDate`` è «la data in cui la fattura è stata recepita dalla
  Fatturazione Elettronica Aruba»: è la data di ricezione, e ``startDate`` filtra su quella;
* il file sta in ``GET /services/invoice/in/getByFilename`` (§9.2), com'è arrivato, firma
  compresa;
* le notifiche di SdI, coi loro file, stanno in
  ``GET /services/notification/out/getByInvoiceFilename`` (§11.2) per le fatture inviate e in
  ``…/in/getByInvoiceFilename`` (§12.2) per quelle ricevute;
* l'esito committente è ``POST /services/invoice/in/sendEsitoCommittente`` (§10): solo per le
  fatture alla pubblica amministrazione (FPA12) ricevute da meno di 15 giorni;
* la callback ``createInvoice`` (§13.1) porta la fattura e la notifica dei metadati.

Un'utenza Premium lavora per più aziende e deve dire di quale chiede le fatture:
``company_id``, la partita IVA di chi riceve. Nessuna chiamata segna una fattura come letta.

Le ricerche sono 12 al minuto per indirizzo IP (§3), e anche scaricare un file è una ricerca.
``received``, arrivato al limite, aspetta un minuto e riprende; una chiamata sola solleva
:class:`~einvoice.errors.RateLimited`. Chi riceve molte fatture legge l'elenco e scarica solo
quelle che non ha ancora.
"""
from __future__ import annotations

import base64
import re
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any, ClassVar
from urllib.parse import quote, urlencode

from .._clock import european_clock, start_of
from ..errors import CredentialsRejected, ProviderError
from ..naming import storable_name
from ._fields import identifier, read_path
from ._http import require_api, require_list
from ._hub_inbound import moment
from ._paced_reading import PacedReading
from .inbound import RESPONSES, Evidence, ReceivedDocument, ReceivedPage

__all__ = ["ArubaInbox", "receiver_fields"]

_LARGEST_PAGE = 100
#: I codici dei controlli sincroni che parlano di chi chiama (§7.6.1), e quello dell'esito
#: committente (§10.1).
_ACCESS_CODES = frozenset({"0012", "0093", "003"})
#: Le risposte che SdI conosce, coi suoi codici.
_OUTCOMES = {"accepted": "EC01", "refused": "EC02"}
#: Il formato di una fattura alla pubblica amministrazione.
_PUBLIC = "FPA12"
#: Il codice fiscale di una persona: sei lettere e altri dieci caratteri.
_TAX_CODE = re.compile(r"[A-Z]{6}[0-9A-Z]{10}")
_VAT_NUMBER = re.compile(r"([A-Z]{2})?([0-9A-Z]{2,28})")
#: I campi che portano un file: nei dati grezzi di una risposta non servono.
_FILES = ("file", "pdfFile", "unsignedFile", "invoiceXmlBase64")


@dataclass(frozen=True)
class _Place:
    """A che punto è un elenco: l'inizio del periodo, la pagina, quante voci ha."""

    start: datetime | None
    page: int
    size: int

    def __str__(self) -> str:
        return f"{self.start.isoformat() if self.start else ''}~{self.page}~{self.size}"

    @classmethod
    def read(cls, mark: str) -> _Place:
        """:raises ValueError: non è il ``next`` di una pagina di Aruba."""
        try:
            start, page, size = mark.split("~")
            found = cls(datetime.fromisoformat(start) if start else None, int(page), int(size))
        except ValueError:
            found = None
        if found is None or found.page < 1 or not 1 <= found.size <= _LARGEST_PAGE:
            raise ValueError(f"Aruba: after non è il next di una pagina: {mark!r}")
        return found


def receiver_fields(company_id: str | None) -> dict[str, str]:
    """Chi riceve, coi nomi di Aruba: il paese e la partita IVA (senza paese è italiana), o il
    codice fiscale di chi non ne ha una. Vuoto se non si sa."""
    code = re.sub(r"[\s.\-]", "", company_id or "").upper()
    if _TAX_CODE.fullmatch(code):
        return {"countryReceiver": "IT", "fiscalcodeReceiver": code}
    found = _VAT_NUMBER.fullmatch(code)
    return {"countryReceiver": found[1] or "IT", "vatcodeReceiver": found[2]} if found else {}


def _accepted(answer: dict[str, Any], what: str) -> dict[str, Any]:
    """``answer``, se Aruba non ci ha scritto un codice d'errore: lo fa anche con un 200."""
    code = str(answer.get("errorCode") or "")
    if not code.strip("0"):
        return answer
    kind = CredentialsRejected if code in _ACCESS_CODES else ProviderError
    raise kind(f"Aruba: {what} ({code}): {answer.get('errorDescription') or 'errore senza descrizione'}",
               raw=_without_files(answer), code=code)


def _without_files(fields: dict[str, Any]) -> dict[str, Any]:
    return {name: value for name, value in fields.items() if name not in _FILES}


def _decoded(value: Any) -> bytes | None:
    """Un file in base64; ``None`` se manca o non si legge."""
    if not isinstance(value, str):
        return None
    try:
        return base64.b64decode("".join(value.split()), validate=True) or None
    except ValueError:
        return None


def _issued(value: Any) -> date | None:
    """La data di una fattura. Aruba scrive un istante, e la mezzanotte italiana in UTC è il
    giorno prima."""
    when = moment(value)
    return european_clock(when, 1).date() if when else None


class ArubaInbox(PacedReading):
    """La parte di :class:`~.aruba.ArubaTransport` che riceve."""

    #: Le 12 ricerche del minuto (§3).
    _longest_wait: ClassVar[float] = 60.0
    #: L'indirizzo dei servizi, senza la barra finale.
    base: str

    # La chiamata è del resto del trasporto.
    async def _authorized(self, method: str, url: str, *, json: Any = None, document: bool = True,
                          searching: bool = False) -> dict:
        raise NotImplementedError  # pragma: no cover

    async def _search(self, path: str, **query: Any) -> dict[str, Any]:
        """La risposta a una ricerca."""
        answer = await self._authorized("GET", f"{self.base}{path}?{urlencode(query)}", searching=True)
        return _accepted(answer, "la ricerca non è riuscita")

    # ── le fatture ricevute ────────────────────────────────────────────
    async def list_received(self, *, after: str | None = None, since: date | datetime | None = None,
                            limit: int = 100) -> ReceivedPage:
        """Le fatture ricevute, senza i file. ``since`` guarda quando sono arrivate ad Aruba.

        Senza ``since`` ci sono tutte: chi legge ogni giorno lo indica. Un'utenza Premium
        indica anche ``company_id``, la partita IVA di chi riceve.
        """
        place = _Place.read(after) if after else _Place(
            start_of(since) if since is not None else None, 1, max(1, min(limit, _LARGEST_PAGE)))
        answer = await self._found(place)
        items = require_list("Aruba", answer, "content", "filename")
        following = None if answer.get("last", True) or not items else replace(place, page=place.page + 1)
        return ReceivedPage(self.name, [self._described(item) for item in items],
                            next=str(following) if following else None)

    async def _found(self, place: _Place) -> dict[str, Any]:
        """Una pagina dell'elenco, com'è."""
        period = {"startDate": place.start.strftime("%Y-%m-%dT%H:%M:%SZ")} if place.start else {}
        receiver = receiver_fields(self.config.company_id)
        try:
            return await self._search("/services/invoice/in/findByUsername", username=self.config.username,
                                      page=place.page, size=place.size, **period, **receiver)
        except ProviderError as exc:
            if receiver or exc.raw.get("status_code") != 400:
                raise
            raise ProviderError(f"{exc}. Un'utenza Premium deve dire di quale azienda chiede le fatture: company_id, "
                                "la partita IVA di chi riceve.", raw=exc.raw) from None

    def _described(self, fields: dict[str, Any], content: bytes | None = None) -> ReceivedDocument:
        name = identifier(fields.get("filename"))
        if name is None:
            raise ProviderError("Aruba: una fattura ricevuta è senza il nome del file, che la identifica.",
                                raw=_without_files(fields))
        known = (identifier(read_path(fields, f"sender.{field}")) for field in ("vatCode", "fiscalCode", "description"))
        return ReceivedDocument(
            self.name, name, content=content, filename=storable_name(name),
            received_at=moment(fields.get("creationDate")), sdi_id=identifier(fields.get("idSdi")),
            sender=next((sender for sender in known if sender), None),
            number=identifier(read_path(fields, "invoices.0.number")),
            issued_on=_issued(read_path(fields, "invoices.0.invoiceDate")), raw=_without_files(fields))

    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        """Una fattura ricevuta col suo file. ``provider_id`` è il nome del file, com'è
        nell'elenco e nella callback."""
        answer = await self._search("/services/invoice/in/getByFilename", filename=provider_id, includePdf="false")
        content = _decoded(answer.get("file"))
        if content is None:
            raise ProviderError("Aruba: la risposta non porta il file della fattura ricevuta.",
                                raw=_without_files(answer))
        return self._described({**answer, "filename": answer.get("filename") or provider_id}, content)

    def parse_received(self, payload: dict) -> ReceivedDocument | None:
        """La fattura che porta la callback ``createInvoice``, già col suo file.

        ``raw`` tiene la notifica dei metadati di SdI (``metadataXmlBase64``). La callback non
        dice quando la fattura è arrivata: lo dice :meth:`fetch_received`.
        """
        name, content = identifier(payload.get("sdiInvoiceFileName")), _decoded(payload.get("invoiceXmlBase64"))
        if name is None or content is None:
            return None
        return ReceivedDocument(self.name, name, content=content, filename=storable_name(name),
                                sdi_id=identifier(payload.get("sdiIdentification")), raw=_without_files(payload),
                                environment=self._stamp())

    # ── le notifiche di SdI ────────────────────────────────────────────
    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """Le ricevute di SdI di una fattura inviata (RC, NS, MC, NE, DT, AT)."""
        return await self._notifications("out", provider_id)

    async def fetch_received_notifications(self, provider_id: str) -> list[Evidence]:
        """Le notifiche di SdI di una fattura ricevuta: i metadati (MT) e, per la pubblica
        amministrazione, la decorrenza dei termini (DT)."""
        return await self._notifications("in", provider_id)

    async def _notifications(self, side: str, provider_id: str) -> list[Evidence]:
        answer = await self._search(f"/services/notification/{side}/getByInvoiceFilename",
                                    invoiceFilename=provider_id)
        listed = answer.get("notifications")
        if listed is None and "count" in answer:
            return []  # nessuna, per ora
        if not isinstance(listed, list):
            raise ProviderError("Aruba: la risposta non porta l'elenco delle notifiche.", raw=answer)
        return [self._proof(provider_id, item) for item in listed if isinstance(item, dict)]

    def _proof(self, provider_id: str, item: dict[str, Any]) -> Evidence:
        content = _decoded(item.get("file"))
        if content is None:
            raise ProviderError("Aruba: una notifica di SdI è senza il suo file.", raw=_without_files(item))
        return Evidence(self.name, provider_id, "receipt", content,
                        filename=storable_name(identifier(item.get("filename")) or "notifica.xml"),
                        at=moment(item.get("notificationDate")) or moment(item.get("date")),
                        raw=_without_files(item), environment=self._stamp())

    # ── l'esito committente ────────────────────────────────────────────
    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """L'esito committente su una fattura alla pubblica amministrazione: ``accepted`` è EC01,
        ``refused`` EC02. Vale per tutto il file; per una sola fattura di un lotto, e per
        sapere com'è finita, :meth:`send_outcome`.

        :raises NotSupported: una fattura fra privati: SdI non ne prende l'esito.
        :raises ProviderError: Aruba non l'ha preso, per esempio dopo 15 giorni (``001``).
        """
        if response not in RESPONSES:
            raise ValueError(f"risposta {response!r} sconosciuta: {', '.join(RESPONSES)}")
        if response not in _OUTCOMES:
            raise self._not_supported("respond", f"{RESPONSES[response]}» non c'è fra gli esiti di SdI: «"
                                      + "», «".join(RESPONSES[known] for known in _OUTCOMES))
        await self.send_outcome(provider_id, _OUTCOMES[response], description=note or reason)

    async def send_outcome(self, provider_id: str, outcome: str, *, description: str = "", number: str = "",
                           year: int | None = None, position: int | None = None, message_id: str = "") -> str:
        """Manda a SdI un esito committente (``EC01`` accettata, ``EC02`` rifiutata) e restituisce
        il nome che Aruba gli dà, da passare a :meth:`outcome_status`.

        ``number``, ``year`` e ``position`` indicano una fattura sola di un file che ne porta più
        d'una; ``message_id`` è l'identificativo che l'ufficio dà al messaggio.
        """
        if outcome not in _OUTCOMES.values():
            raise ValueError(f"esito {outcome!r} sconosciuto: {', '.join(_OUTCOMES.values())}")
        received = await self._search("/services/invoice/in/getByFilename", filename=provider_id,
                                      includeFile="false", includePdf="false")
        kind, sdi_id = identifier(received.get("invoiceType")), identifier(received.get("idSdi"))
        if kind not in (None, _PUBLIC):
            raise self._not_supported("respond", "l'esito committente c'è solo per le fatture alla pubblica "
                                                 f"amministrazione ({_PUBLIC}): questa è {kind}")
        if sdi_id is None or not sdi_id.isdigit():
            raise ProviderError("Aruba: la fattura ricevuta è senza l'identificativo di SdI, che l'esito vuole.",
                                raw=_without_files(received))
        said = {"numero": number, "anno": year, "posizione": position, "descrizione": description,
                "messageId": message_id}
        answer = _accepted(require_api("Aruba", await self._authorized(
            "POST", f"{self.base}/services/invoice/in/sendEsitoCommittente", document=False,
            json={"filename": provider_id, "sdiId": int(sdi_id), "esito": outcome,
                  **{name: value for name, value in said.items() if value not in (None, "")}})),
            "l'esito committente non è partito")
        return identifier(answer.get("esitoFileName")) or ""

    async def outcome_status(self, outcome_name: str) -> dict[str, Any]:
        """Com'è finito un esito committente (§10.2). ``status`` è «OK», «In elaborazione» o un
        errore: «Errore Creazione», «Errore SDI», «Errore Archiviazione», «Errore Elaborazione»."""
        return await self._authorized(
            "GET", f"{self.base}/services/invoice/in/sendEsitoCommittente/{quote(outcome_name, safe='')}",
            searching=True)
