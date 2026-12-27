"""e-Factura (ANAF): i servizi web dell'autorità romena, coi loro testi.

Percorsi, parametri, forme e messaggi sono quelli delle pagine ``upload``, ``staremesaj``,
``listamesaje`` e ``descarcare`` di https://mfinante.gov.ro/ro/web/efactura/informatii-tehnice,
lette il 2026-12-26. Quasi ogni errore arriva con un 200: in XML dall'invio e dallo stato, in
JSON dall'elenco e dallo scarico. Con ``provider_limits`` valgono anche i limiti di ogni giorno.

Nostro è ciò che lì non c'è: i nomi dei file nello ZIP, il file degli errori di una fattura
scartata, la risposta a un token sbagliato. Sono nostri anche due rifiuti, su cui ANAF non dice
che cosa succede: un cliente estero senza ``extern=DA`` e un consumatore senza codice su
``/upload``, che dal 31/03/2025 vanno al servizio loro.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterator, Mapping
from datetime import UTC, date, datetime, timedelta
from http import HTTPStatus
from typing import ClassVar
from xml.etree import ElementTree
from xml.sax.saxutils import quoteattr

from ..._clock import european_clock
from ..._xml import parse_untrusted
from ...errors import EInvoiceError
from ...models import Invoice, Party
from ...parsing import parse_invoice
from ...transport.base import STATUS_ACCEPTED, STATUS_DELIVERED, STATUS_ERROR, STATUS_REJECTED
from ..arrivals import ARRIVAL_MARK
from ..ids import TEXT_MARK
from ..model import SimRequest, SimResponse, json_response, xml_response
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import Plan
from .base import Limit, Settings
from .elements import fields_document, local_name
from .hub import HubService
from .hub_inbox import _archive, _download

__all__ = ["AnafService"]

_UPLOADED = "mfp:anaf:dgti:spv:respUploadFisier:v1"
_STATE = "mfp:anaf:dgti:efactura:stareMesajFactura:v1"
_MESSAGE = "{mfp:anaf:dgti:spv:reqMesaj:v1}header"
#: Il segno di uno ZIP da scaricare, e quello dell'indice di una fattura caricata da altri.
_ZIP_MARK, _INDEX_MARK = f"{TEXT_MARK}ZIP-", f"{TEXT_MARK}UP-"
_ROOTS = {"UBL": "Invoice", "CN": "CreditNote", "CII": "CrossIndustryInvoice", "RASP": "header"}
_FLAGS = {"extern": "extern", "autofactura": "autofacturare", "executare": "executare"}
_KINDS = {"E": "ERORI FACTURA", "T": "FACTURA TRIMISA", "P": "FACTURA PRIMITA",
          "R": "MESAJ CUMPARATOR TRANSMIS"}
_MAX_BYTES, _DAYS = 10 * 1024 * 1024, 60
_ANONYMOUS = "0" * 13
_VALID = (STATUS_DELIVERED, STATUS_ACCEPTED)


class _Refused(Exception):
    """Un no di ANAF, con le sue parole."""


def _header(kind: str, error: str = "", **attributes: str) -> SimResponse:
    """La risposta in XML dell'invio e dello stato."""
    told = "".join(f" {name}={quoteattr(value)}" for name, value in attributes.items())
    inside = f">\r\n    <Errors errorMessage={quoteattr(error)}/>\r\n</header>" if error else "/>"
    return xml_response(f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n'
                        f'<header xmlns="{kind}"{told}{inside}', mime="application/xml")


class AnafService(HubService):
    """I servizi web di e-Factura."""

    documented_limits = (Limit((), 1000, 60),)
    #: Quanti messaggi porta una pagina, e quanti al massimo l'elenco semplice.
    per_page: ClassVar[int] = 500

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self._day: date | None = None
        #: Le chiamate di oggi, per servizio e per messaggio o azienda.
        self._calls: Counter[tuple[str, str]] = Counter()

    def route(self, request: SimRequest) -> str | None:
        name, asked = request.path.rstrip("/").rpartition("/")[2], request.query
        if request.method == "POST" and name in ("upload", "uploadb2c"):
            return "respond" if asked.get("standard") == "RASP" else "send"
        if request.method != "GET":
            return None
        if name == "descarcare":
            return "file" if asked.get("id", "").startswith(ARRIVAL_MARK) else "evidence"
        if name == "listaMesajePaginatieFactura":
            return "inbox" if asked.get("filtru") == "P" else "lookup"
        if name == "listaMesajeFactura":
            return "access" if asked.get("zile") == "1" else "inbox"
        return "status" if name == "stareMesaj" else None

    # ── le risposte ───────────────────────────────────────────────────
    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        """La forma dei loro errori 400; per gli altri stati non è pubblicata."""
        return json_response({"timestamp": self._written(self.network.now(), "%d-%m-%Y %H:%M:%S"), "status": status,
                              "error": HTTPStatus(status).phrase, "message": message}, status)

    def account(self, request: SimRequest) -> SimResponse:
        return self._listing(request)

    def search(self, request: SimRequest) -> SimResponse:
        return self._listing(request)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation in ("send", "respond"):
            return self._upload(request, plan)
        if operation == "status":
            return self._state(request.query.get("id_incarcare", ""))
        return self._listing(request) if operation == "inbox" else self._file(request.query.get("id", ""))

    def _written(self, at: datetime, form: str) -> str:
        """Un istante come lo scrive ANAF, sull'orologio di Bucarest."""
        return european_clock(at, 2).strftime(form)

    def _count(self, service: str, key: str, limit: int, why: str) -> None:
        """Una chiamata in più di oggi. :raises _Refused: è oltre il limite del giorno."""
        today = european_clock(self.network.now(), 2).date()
        if today != self._day:
            self._day, self._calls = today, Counter()
        self._calls[service, key] += 1
        if self.settings.provider_limits and self._calls[service, key] > limit:
            raise _Refused(why.format(limit=limit))

    def _check_company(self, given: str) -> None:
        if not given.isdigit():
            raise _Refused(f"CIF introdus= {given} nu este un numar")
        if given != re.sub(r"\D", "", str(self.settings.credentials.get("company_id") or given)):
            raise _Refused(f"Nu aveti drept in SPV pentru CIF={given}")

    # ── l'invio ───────────────────────────────────────────────────────
    def _upload(self, request: SimRequest, plan: Plan) -> SimResponse:
        standard, company = request.query.get("standard", ""), request.query.get("cif", "")
        if not standard or not company:
            return self.error(400, "Parametrii standard si cif sunt obligatorii")
        if not request.body.strip():
            return self.error(400, "Trebuie sa aveti atasat in request un fisier de tip xml")
        at = self._written(self.network.now(), "%Y%m%d%H%M")
        try:
            self._check_upload(request, standard, company)
            if standard == "RASP":
                index = self._passed_on(request.body, company)
            else:
                index = self.remember(request.body, self.file_name(request.body), plan, standard="ubl",
                                      country="RO", b2g=True).key
        except _Refused as exc:
            return _header(_UPLOADED, str(exc), dateResponse=at, ExecutionStatus="1")
        return _header(_UPLOADED, dateResponse=at, ExecutionStatus="0", index_incarcare=index)

    def _check_upload(self, request: SimRequest, standard: str, company: str) -> None:
        """:raises _Refused: ANAF non prende questo file."""
        if standard not in _ROOTS:
            raise _Refused("Valorile acceptate pentru parametrul standard sunt UBL, CN, CII sau RASP")
        if len(request.body) > _MAX_BYTES:
            raise _Refused("Marime fisier transmis mai mare de 10 MB.")
        self._check_company(company)
        for name, theirs in _FLAGS.items():
            if request.query.get(name, "DA") != "DA":
                raise _Refused(f"Daca parametrul {theirs} trebuie completat, valoarea acceptata este DA")
        invalid = "Fisierul transmis nu este valid. org.xml.sax.SAXParseException; "
        try:
            root = local_name(parse_untrusted(request.body))
        except (ElementTree.ParseError, ValueError) as exc:
            raise _Refused(invalid + "Content is not allowed in prolog.") from exc
        if root != _ROOTS[standard]:
            raise _Refused(f"{invalid}cvc-elt.1.a: Cannot find the declaration of element '{root}'.")
        invoice = _read(request.body)
        if invoice is not None:
            _check_service(invoice.buyer, request)

    def _passed_on(self, content: bytes, company: str) -> str:
        """Un messaggio per chi ha emesso una fattura ricevuta, e l'indice che gli tocca."""
        self._count("RASP", company, 1000, "S-au incarcat deja {limit} de mesaje de tip RASP pentru cui="
                    + company + " in cursul zilei")
        root = parse_untrusted(content)
        index, said = root.get("index_incarcare"), root.get("message")
        if root.tag != _MESSAGE or not index or not said:
            raise _Refused("Fisierul transmis nu este valid. org.xml.sax.SAXParseException; "
                           "cvc-complex-type.4: Attribute must appear on element 'header'.")
        arrival = next((one for one in self.arrivals or () if _index_of(one.key) == index), None)
        if arrival is None:
            raise _Refused(f"Nu exista factura cu id_incarcare= {index}")
        arrival.responses.append({"word": "RASP", "note": said})
        return self.network.ids.text()

    # ── lo stato ──────────────────────────────────────────────────────
    def _state(self, key: str) -> SimResponse:
        try:
            self._count("stare", key, 100, "S-au facut deja {limit} descarcari de mesaj in cursul zilei")
            document = self.find(key)
            if document is None:
                raise _Refused(f"Nu exista factura cu id_incarcare= {key}")
        except _Refused as exc:
            return _header(_STATE, str(exc))
        status = self.network.read(document)[-1].status
        if status == STATUS_ERROR:
            return _header(_STATE, stare="XML cu erori nepreluat de sistem")
        if status not in (*_VALID, STATUS_REJECTED):
            return _header(_STATE, stare="in prelucrare")
        return _header(_STATE, stare="nok" if status == STATUS_REJECTED else "ok", id_descarcare=_ZIP_MARK + key)

    # ── l'elenco ──────────────────────────────────────────────────────
    def _listing(self, request: SimRequest) -> SimResponse:
        """Una pagina dei messaggi, o tutti quelli degli ultimi giorni."""
        asked = request.query
        wanted = ("startTime", "endTime", "cif", "pagina") if "Paginatie" in request.path else ("zile", "cif")
        if not all(asked.get(name) for name in wanted):
            return self.error(400, f"Parametrii {', '.join(wanted[:-1])} si {wanted[-1]} sunt obligatorii")
        try:
            self._count(wanted[0], asked["cif"], 1500 if "zile" in wanted else 100_000,
                        "S-au facut deja {limit} interogari de lista mesaje de catre utilizator in cursul zilei")
            self._check_company(asked["cif"])
            if asked.get("filtru", "E") not in _KINDS:
                raise _Refused("Valorile acceptate pentru parametrul filtru sunt E, T, P sau R")
            told = self._last_days(asked) if "zile" in wanted else self._numbered_page(asked)
        except _Refused as exc:
            return json_response({"eroare": str(exc), "titlu": "Lista Mesaje"})
        return json_response({**told, "serial": f"{TEXT_MARK}SERIAL", "cui": asked["cif"]})

    def _last_days(self, asked: Mapping[str, str]) -> dict[str, object]:
        days, now = asked["zile"], self.network.now()
        if not days.isdigit():
            raise _Refused(f"Numarul de zile introdus= {days} nu este un numar intreg")
        if not 1 <= int(days) <= _DAYS:
            raise _Refused(f"Numarul de zile trebuie sa fie intre 1 si {_DAYS}")
        found = self._messages(asked, now - timedelta(days=int(days)), now)
        if not found:
            raise _Refused(f"Nu exista mesaje in ultimele {days} zile")
        if len(found) > self.per_page:
            raise _Refused(f"Lista de mesaje este mai mare decat numarul de {self.per_page} elemente permise in "
                           "pagina. Folositi endpoint-ul cu paginatie.")
        return {"mesaje": found, "titlu": f"Lista Mesaje disponibile din ultimele {days} zile"}

    def _numbered_page(self, asked: Mapping[str, str]) -> dict[str, object]:
        for name in ("startTime", "endTime", "pagina"):
            if not asked[name].isdigit():
                raise _Refused(f"{name} = {asked[name]} nu este un numar sau nu are o valoare acceptata de sistem")
        start, end = (datetime.fromtimestamp(int(asked[name]) / 1000, UTC) for name in ("startTime", "endTime"))
        first, last = (self._written(at, "%d-%m-%Y %H:%M:%S") for at in (start, end))
        now, page = self.network.now(), int(asked["pagina"])
        if start < now - timedelta(days=_DAYS):
            raise _Refused(f"startTime = {first} nu poate fi mai vechi de {_DAYS} de zile fata de momentul requestului")
        if end <= start:
            raise _Refused(f"endTime = {last} nu poate fi <= startTime = {first}")
        if end > now:
            raise _Refused(f"endTime = {last} nu poate in viitor fata de momentul requestului")
        found = self._messages(asked, start, end)
        if not found:
            raise _Refused("Nu exista mesaje in intervalul selectat")
        pages = math.ceil(len(found) / self.per_page)
        if not 1 <= page <= pages:
            raise _Refused(f"Pagina solicitata {page} este mai mare decat numarul toatal de pagini {pages}")
        here = found[(page - 1) * self.per_page:page * self.per_page]
        return {"mesaje": here, "numar_inregistrari_in_pagina": len(here),
                "numar_total_inregistrari_per_pagina": self.per_page, "numar_total_inregistrari": len(found),
                "numar_total_pagini": pages, "index_pagina_curenta": page,
                "titlu": f"Lista Mesaje disponibile din intervalul {first} - {last}"}

    def _messages(self, asked: Mapping[str, str], start: datetime, end: datetime) -> list[dict[str, str]]:
        """I messaggi chiesti, dal più recente come negli esempi di ANAF."""
        found = [one for one in self._mailbox() if start <= one[0] <= end and asked.get("filtru", one[1]) == one[1]]
        return [{"data_creare": self._written(at, "%Y%m%d%H%M"), "cif": asked["cif"], "tip": _KINDS[kind], **told}
                for at, kind, told in sorted(found, key=lambda one: (one[0], one[2]["id"]), reverse=True)]

    def _mailbox(self) -> Iterator[tuple[datetime, str, dict[str, str]]]:
        """Ogni messaggio dell'azienda: quando, di che tipo, e ciò che ne racconta."""
        for arrival in self.arrivals or ():
            index = _index_of(arrival.key)
            yield arrival.at, "P", {
                "id_solicitare": index, "detalii": _about(index, arrival.invoice), "id": arrival.key}
        for document in self.network.documents.values():
            event = self.network.events(document)[-1]
            told = {"id_solicitare": document.key, "id": _ZIP_MARK + document.key}
            if event.status in _VALID:
                yield event.at, "T", {**told, "detalii": _about(document.key, _read(document.content))}
            elif event.status == STATUS_REJECTED:
                yield event.at, "E", {**told, "detalii": "Erori de validare identificate la factura primita cu "
                                                         f"id_incarcare={document.key}"}

    # ── lo scarico ────────────────────────────────────────────────────
    def _file(self, key: str) -> SimResponse:
        """Lo ZIP di un messaggio: la fattura, o i suoi errori, e il sigillo."""
        if not key:
            return self.error(400, "Parametrul id este obligatoriu")
        try:
            self._count("descarcare", key, 10, "S-au facut deja {limit} descarcari de mesaj in cursul zilei")
            index, content = self._kept(key)
        except _Refused as exc:
            return json_response({"eroare": str(exc), "titlu": "Descarcare mesaj"})
        return _download(_archive(index, content), f"{key}.zip")

    def _kept(self, key: str) -> tuple[str, bytes]:
        """L'indice e il file di un messaggio. :raises _Refused: non c'è."""
        arrival = self.arrivals.find(key) if self.arrivals else None
        if arrival is not None:
            return _index_of(key), arrival.content
        document = self.find(key.removeprefix(_ZIP_MARK)) if key.startswith(_ZIP_MARK) else None
        if document is not None and self.network.events(document)[-1].status == STATUS_REJECTED:
            return document.key, _errors_of(document)
        if document is None or not document.content:
            raise _Refused(f"Pentru id={key} nu exista inregistrata nici o factura")
        return document.key, document.content


# ── leggere ────────────────────────────────────────────────────────────────


def _index_of(key: str) -> str:
    """L'indice di caricamento di una fattura ricevuta: è un altro numero dal suo ``id``."""
    return _INDEX_MARK + key.removeprefix(TEXT_MARK)


def _read(content: bytes) -> Invoice | None:
    try:
        return parse_invoice(content)
    except (EInvoiceError, ValueError):
        return None


def _code_of(party: Party) -> str:
    return party.normalized_vat() or party.registration_number or party.tax_code or ""


def _about(index: str, invoice: Invoice | None) -> str:
    sender, receiver = (_code_of(invoice.seller), _code_of(invoice.buyer)) if invoice else ("", "")
    return f"Factura cu id_incarcare={index} emisa de cif_emitent={sender} pentru cif_beneficiar={receiver}"


def _check_service(buyer: Party, request: SimRequest) -> None:
    """:raises _Refused: la fattura è andata al servizio sbagliato (parole nostre)."""
    abroad = "RO" not in (buyer.country_code, buyer.address.country if buyer.address else "")
    if abroad and "extern" not in request.query:
        raise _Refused("Simulatore: chi compra non è in Romania e nella richiesta manca extern=DA")
    if _ANONYMOUS in (buyer.normalized_vat(), buyer.registration_number, buyer.tax_code) and not (
            request.path.endswith("b2c")):
        raise _Refused("Simulatore: la fattura è a un consumatore e va su /uploadb2c")


def _errors_of(document: SimulatedDocument) -> bytes:
    """Il file degli errori di una fattura scartata, in una forma nostra."""
    found = [f"{one.code}: {one.message}" for one in document.submission.blocking]
    told = found or [document.submission.events()[-1].message]
    return fields_document({"index_incarcare": document.key, "Errors": [{"errorMessage": one} for one in told]}).body
