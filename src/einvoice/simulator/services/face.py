"""FACe per gli integratori: il servizio web ``facturasspp2``.

Operazioni, campi, codici e testi sono quelli del manuale «SOAP Retrocompatible facturasspp», letto
il 2026-12-26; la forma dei messaggi è quella del suo WSDL (RPC-Literal). La firma della chiamata si
controlla sempre, quella della fattura con ``lxml``: senza, si guarda solo che ci sia.

Nostro è ciò che lì non c'è: lo stato HTTP di una richiesta che non è quella del servizio, il
``Fault`` per una busta che non si legge, come il testo del 415 dice il numero di registro, e che
una fattura rifiutata liberi il suo numero. Un file senza i centri DIR3 passa, perché quelli delle
prove non li hanno: FACe lo rifiuta col codice 416.
"""
from __future__ import annotations

from typing import ClassVar
from xml.etree import ElementTree
from xml.sax.saxutils import escape

from ..._clock import european_clock
from ..._xml import parse_untrusted
from ...errors import EInvoiceError, SigningUnavailable
from ...mock.model import MockEvent
from ...parsing import parse_invoice
from ...transport.base import STATUS_REJECTED
from ...xades import DS_NS, verify_xades
from ..model import SimRequest, SimResponse, decode_base64, text_response
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import Fault, Plan
from . import soap
from ._wsse import is_signed
from .base import Service, Settings, keep
from .elements import child, local_name, text

__all__ = ["FaceService"]

_NAMESPACE = "https://webservice.face.gob.es"
_NIL = ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:nil="true"'
_MAX_BYTES, _MAX_REASON = 8 * 1024 * 1024, 255
#: L'operazione del servizio → la parola con cui la nomina uno scenario.
_OPERATIONS = {"enviarFactura": "send", "consultarFactura": "status", "consultarEstados": "access",
               "anularFactura": "cancel"}
#: Codice, nome e descrizione degli stati (tabella 51), e i due di un annullamento chiesto o no (tabella 52).
_STATES = {
    "1200": ("Registrada", "La factura se ha registrado en el registro electrónico REC"),
    "1300": ("Registrada en RCF", "La factura se ha registrado en el RCF"),
    "2400": ("Contabilizada obligación de pago", "La factura se ha reconocido con obligación de pago"),
    "2500": ("Pagada", "Factura pagada"),
    "2600": ("Rechazada", "La unidad rechaza la factura"),
    "3100": ("Anulada", "La unidad aprueba la propuesta de anulación"),
}
_NOT_ASKED, _ASKED = ("4100", "No solicitada anulación"), ("4200", "Solicitada anulación")
_TEXTS = {
    "0": "Correcto",
    "100": "La firma de la petición SOAP no es válida",
    "102": "La petición SOAP no está bien construida: no se encuentra el SOAP Envelope",
    "200": "Afirma no ha podido obtener información del certificado",
    "300": "El certificado electrónico no está dado de alta en FACe. Para la presentación automatizada de facturas "
           "es necesario registrarse previamente en el Portal de Integradores",
    "302": "Debe especificarse un motivo de anulación",
    "303": "No existe factura con el número de registro especificado",
    "304": "La factura ya tiene aceptada su anulación",
    "305": "La factura fue rechazada, no se permite solicitar anulación",
    "306": "La factura fue pagada, no se permite solicitar anulación",
    "307": "La factura ya tiene solicitada su anulación",
    "310": "Algún parámetro obligatorio aparece vacío",
    "311": "El MIME de la factura es incorrecto",
    "408": "El formato de la factura es incorrecto",
    "428": "La firma de la factura es incorrecta",
    "436": "El email no tiene el formato correcto",
    "440": "La política de firma no es correcta",
    "900": "Se ha excedido del límite de caracteres",
}
#: Perché una fattura in questo stato non si annulla più.
_TOO_LATE = {"3100": "304", "2600": "305", "2500": "306"}


class _Refused(Exception):
    """Un no di FACe: il codice, e il testo se non è quello della tabella."""

    def __init__(self, code: str, told: str = "") -> None:
        super().__init__(code)
        self.code, self.told = code, told or _TEXTS[code]


def _tag(name: str, value: str = "") -> str:
    return f"<{name}>{escape(value)}</{name}>" if value else f"<{name}/>"


def _state(name: str, code: str, told: str, why: str = "") -> str:
    return f"<{name}>{_tag('codigo', code)}{_tag('descripcion', told)}{_tag('motivo', why)}</{name}>"


class FaceService(Service):
    """Il servizio web dei fornitori."""

    shape = "hub"
    operations: ClassVar[tuple[str, ...]] = ("any", *_OPERATIONS.values())

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        #: Chi emette, serie, numero e data di ogni fattura registrata.
        self._registered: dict[str, SimulatedDocument] = {}

    def operation(self, request: SimRequest) -> str | None:
        return self.route(request)

    def route(self, request: SimRequest) -> str | None:
        """L'operazione la dice il corpo. Un corpo che non si legge è una fattura mandata male."""
        if request.method != "POST" or not request.path.endswith("/facturasspp2"):
            return None
        asked = soap.read_payload(request.body, request.header("Content-Type"))
        return "send" if asked is None else _OPERATIONS.get(local_name(asked))

    def authorized(self, request: SimRequest) -> bool:
        return True  # chi chiama lo dice la firma, che si controlla nella risposta

    # ── le risposte ───────────────────────────────────────────────────
    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        return text_response(f"<html><body><h1>{status}</h1>{escape(message)}</body></html>", status)

    @staticmethod
    def _told(name: str, code: str, inside: str, told: str = "") -> SimResponse:
        return soap.answer(
            f'<ns1:{name}Response xmlns:ns1="{_NAMESPACE}"><return><resultado>{_tag("codigo", code)}'
            f'{_tag("descripcion", told or _TEXTS[code])}<codigoSeguimiento/></resultado>{inside}'
            f"</return></ns1:{name}Response>")

    def _no(self, name: str, refused: _Refused) -> SimResponse:
        return self._told(name, refused.code, f"<{'estados' if 'Estados' in name else 'factura'}{_NIL}/>", refused.told)

    def refuse(self, fault: Fault, operation: str) -> SimResponse:
        name = next(name for name, word in _OPERATIONS.items() if word == operation)
        if fault.name in ("bad_credentials", "forbidden"):
            return self._no(name, _Refused("300"))
        if fault.name == "expired_token":
            return self._no(name, _Refused("200"))
        return super().refuse(fault, operation)

    def respond(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        return self.answer(request, operation, plan)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if len(request.body) > _MAX_BYTES:
            return self.error(413, "Se admiten peticiones POST con un tamaño máximo de 8M")
        asked = soap.read_payload(request.body, request.header("Content-Type"))
        if asked is None:
            return soap.fault("Client", _TEXTS["102"])
        name = local_name(asked)
        if request.header("SOAPAction").strip('"') != f"{_NAMESPACE}#{name}" or asked.tag != f"{{{_NAMESPACE}}}{name}":
            return self.error(400, "SOAPAction e corpo non dicono la stessa operazione")
        try:
            if not is_signed(request.body):
                raise _Refused("100")
            if operation == "send":
                return self._told(name, "0", self._register(child(asked, "request"), plan))
            if operation == "access":
                return self._told(name, "0", "<estados>" + "".join(
                    f"<estado>{_tag('nombre', title)}{_tag('codigo', code)}{_tag('descripcion', told)}</estado>"
                    for code, (title, told) in _STATES.items()) + "</estados>")
            document = self.find(text(asked, "numeroRegistro"))
            if document is None:
                raise _Refused("303")
            return self._told(name, "0", self._cancel(document, asked) if operation == "cancel"
                              else self._status(document))
        except _Refused as refused:
            return self._no(name, refused)

    # ── la fattura ────────────────────────────────────────────────────
    def _register(self, asked: ElementTree.Element | None, plan: Plan) -> str:
        """Controlla la fattura e la registra. :raises _Refused: FACe non la prende."""
        told, given = text(asked, "correo"), text(asked, "factura", "nombre")
        if not told or not given or child(asked, "anexos") is None:
            raise _Refused("310")
        if "@" not in told:
            raise _Refused("436")
        if text(asked, "factura", "mime") != "application/xml":
            raise _Refused("311")
        content = decode_base64(text(asked, "factura", "factura"))
        root = _signed_invoice(content or b"")
        try:
            invoice = parse_invoice(content or b"")
        except (EInvoiceError, ValueError) as exc:
            raise _Refused("408") from exc
        series = next((found.text or "" for found in root.iter() if local_name(found) == "InvoiceSeriesCode"), "")
        issuer, day = invoice.seller.normalized_vat() or "", invoice.date.isoformat()
        key = "|".join((issuer, series, invoice.number, day))
        before = self._registered.get(key)
        if before is not None and not before.rejected:
            raise _Refused("415" if series else "414", _duplicate(before.key, invoice.number, series, day))
        document = keep(self._registered, key, self.remember(
            content or b"", given, plan, standard="facturae", country="ES", b2g=True))
        centres = {text(found, "RoleTypeCode"): text(found, "CentreCode") for found in root.iter()
                   if local_name(found) == "AdministrativeCentre"}
        at = european_clock(self.network.now(), 1).strftime("%Y-%m-%d %H:%M:%S")
        return (f"<factura>{_tag('numeroRegistro', document.key)}{_tag('organoGestor', centres.get('02', ''))}"
                f"{_tag('unidadTramitadora', centres.get('03', ''))}{_tag('oficinaContable', centres.get('01', ''))}"
                f"{_tag('identificadorEmisor', issuer)}{_tag('numeroFactura', invoice.number)}"
                f"{_tag('serieFactura', series)}{_tag('fechaRecepcion', at)}</factura>")

    def _status(self, document: SimulatedDocument) -> str:
        event = self.network.read(document)[-1]
        code, why = _code_of(event), document.notes.get("cancellation", "")
        refused = event.message if event.status == STATUS_REJECTED else ""
        return (f"<factura>{_tag('numeroRegistro', document.key)}"
                f"{_state('tramitacion', code, _STATES[code][1], refused)}"
                f"{_state('anulacion', *(_ASKED if why else _NOT_ASKED), why)}</factura>")

    def _cancel(self, document: SimulatedDocument, asked: ElementTree.Element) -> str:
        """Una richiesta di annullamento resta in attesa: a decidere è l'ente. :raises _Refused: non si può."""
        why = text(asked, "motivo")
        if not why:
            raise _Refused("302")
        if len(why) > _MAX_REASON:
            raise _Refused("900")
        code = _code_of(self.network.events(document)[-1])
        if code in _TOO_LATE or document.notes.get("cancellation"):
            raise _Refused(_TOO_LATE.get(code, "307"))
        document.notes["cancellation"] = why
        return (f"<factura>{_tag('numeroRegistro', document.key)}"
                f"{_tag('mensaje', 'Anulación solicitada correctamente')}</factura>")


def _code_of(event: MockEvent) -> str:
    """Lo stato di FACe per un passo della rete. Il file che l'ambiente di prova rifiuta in ingresso qui
    risulta rifiutato dall'ente: all'invio FACe lo aveva preso."""
    return event.key if event.key in _STATES else "2600" if event.key == "RECHAZO" else "1200"


def _signed_invoice(content: bytes) -> ElementTree.Element:
    """La radice della fattura, se è firmata. :raises _Refused: non è XML, o la firma non va."""
    try:
        root = parse_untrusted(content)
    except ElementTree.ParseError as exc:
        raise _Refused("408") from exc
    if next(root.iter(f"{{{DS_NS}}}Signature"), None) is None:
        raise _Refused("428")
    if local_name(root) == "Facturae":
        try:
            found = verify_xades(content)
        except SigningUnavailable:
            return root
        if not found.valid:
            raise _Refused("428")
        if not found.facturae_policy:
            raise _Refused("440")
    return root


def _duplicate(registered: str, number: str, series: str, day: str) -> str:
    """Il testo del 414 e del 415. Come dicano il numero di registro non è pubblicato."""
    named = f"serie {series}, número {number} y fecha de expedición {day}" if series else f"número {number}"
    return f"Ya existe una factura con {named} (número de registro {registered})"
