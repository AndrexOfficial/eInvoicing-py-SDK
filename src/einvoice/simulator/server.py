"""Il simulatore come servizio locale, per chi non scrive in Python.

    python -m einvoice.simulator --provider aruba --port 8080

    with SimulatorServer("aruba") as server:      # da una prova, porta libera
        requests.post(server.url + "/auth/signin", …)

Risponde agli stessi percorsi del fornitore, con lo stesso codice del filo
simulato. In più ci sono i comandi, tutti sotto ``/_simulator/``:

=======  ====================  ==============================================
GET      ``/``                 fornitore, forma, scenario, operazioni
GET      ``/documents``        i documenti ricevuti e i passi accaduti
GET      ``/log``              il registro, senza dati personali
                               (``?personal_data=true`` li tiene)
GET      ``/webhooks``         le notifiche accadute, col corpo e le firme
                               (``?id=…`` per un documento solo)
POST     ``/webhooks``         le consegna a ``{"url": …}``, sulla macchina
                               (``"id"`` per un documento solo)
POST     ``/scenario``         gli scenari dei prossimi invii, in coda:
                               ``{"scenarios": ["timeout_after", "auto"]}``
POST     ``/advance``          fa passare il tempo: ``{"seconds": 3600}``
POST     ``/reset``            dimentica tutto
=======  ====================  ==============================================

**Resta sulla macchina.** Ascolta su ``127.0.0.1`` e rifiuta gli altri indirizzi
se non glielo si chiede per nome (``allow_remote``). Rifiuta anche le richieste
che un browser fa per conto di una pagina altrui (``Host`` e ``Origin``): il
registro contiene fatture. Ogni risposta porta l'intestazione ``X-Simulated``.

**I guasti del canale.** Un tempo scaduto è una connessione chiusa senza risposta,
dopo ``hang`` secondi. ``unreachable`` è una connessione interrotta: la porta è
aperta, quindi chi chiama non può sapere che niente è arrivato, e fa bene a dire
«esito sconosciuto». Per un collegamento rifiutato davvero basta spegnere il server.
"""
from __future__ import annotations

import contextlib
import http.client
import ipaddress
import re
import socket
import struct
import sys
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from ..errors import EInvoiceError, ProviderConfigError
from .ids import IdSource
from .model import AnswerLost, NotSent, SimRequest, SimResponse, json_response
from .services import Webhook
from .wire import SimulatedWire, simulated_wire

__all__ = ["SimulatorServer", "CONTROL", "is_local"]

#: Il prefisso dei comandi: nessun fornitore ha un percorso così.
CONTROL = "/_simulator"
#: Una FatturaPA sta in 5 MB, un messaggio PEC in 30.
_MAX_BODY = 40 * 1024 * 1024
_TOO_LARGE = "Corpo della richiesta troppo grande"
_NUMBER = re.compile(r"[0-9]{1,12}")
_CHUNK_SIZE = re.compile(rb"([0-9A-Fa-f]{1,8})\s*(?:;.*)?")


class _Unreadable(ValueError):
    """Una richiesta che non si riesce a leggere."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def is_local(host: str) -> bool:
    """Se un nome o un indirizzo è quello della macchina stessa."""
    name = host.strip().strip("[]").lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


#: I canali che nessuna porta può servire, con il perché.
_NO_PORT = {
    "pec": "la PEC usa SMTP e IMAP, non HTTP",
    "file": "il file lo consegna una persona, senza un indirizzo da chiamare",
}


class SimulatorServer:
    """Un fornitore simulato dietro una porta HTTP.

    Gli argomenti sono quelli di :func:`~einvoice.simulator.simulated_wire`.

    :param port: ``0`` ne prende una libera; :attr:`url` dice quale.
    :param allow_remote: permette un ``host`` che altri possono raggiungere.
    :param hang: quanti secondi aspettare prima di chiudere una connessione
        senza risposta, per provare il tempo scaduto di chi chiama.
    :raises ProviderConfigError: ``host`` non locale senza ``allow_remote``, o un
        canale che non parla HTTP (la PEC, un file consegnato a mano).
    """

    def __init__(self, provider: str, *, host: str = "127.0.0.1", port: int = 0,
                 allow_remote: bool = False, hang: float = 0.0, **options: Any) -> None:
        if not is_local(host) and not allow_remote:
            raise ProviderConfigError(
                f"Il simulatore ascolta solo sulla propria macchina: {host!r} è raggiungibile da altri. "
                "Per farlo davvero, dirlo con allow_remote=True (--allow-remote).")
        self._options = {"ids": IdSource.random(), "remembers": True, **options}
        self._provider = provider
        self.wire = self._new_wire()
        why = _NO_PORT.get(self.wire.provider.service.shape)
        if why:
            raise ProviderConfigError(
                f"{provider!r}: {why}, quindi il server locale non lo serve. In Python si prova con "
                "environment='simulator'.")
        self.hang = hang
        self.allow_remote = allow_remote
        self.stopping = threading.Event()
        self._http = _Listener((host, port), self)
        self._thread: threading.Thread | None = None

    def _new_wire(self) -> SimulatedWire:
        return simulated_wire(self._provider, **self._options)

    def reset(self) -> None:
        """Un fornitore nuovo, con gli scenari di partenza."""
        self.wire = self._new_wire()

    @property
    def url(self) -> str:
        """L'indirizzo da dare a chi chiama (``sandbox_base_url``)."""
        host, port = self._http.server_address[0], self._http.server_address[1]
        name = str(host)
        return f"http://{f'[{name}]' if ':' in name else name}:{port}"

    # ── accendere e spegnere ──────────────────────────────────────────
    def start(self) -> SimulatorServer:
        """Ascolta in un thread e torna subito."""
        self._thread = threading.Thread(target=self._http.serve_forever,
                                        kwargs={"poll_interval": 0.01}, daemon=True)
        self._thread.start()
        return self

    def serve_forever(self) -> None:
        """Ascolta finché qualcuno non lo ferma (``Ctrl+C``)."""
        try:
            self._http.serve_forever(poll_interval=0.2)
        finally:
            self.stopping.set()
            self._http.server_close()

    def stop(self) -> None:
        """Spegne il server acceso con :meth:`start` e libera la porta."""
        self.stopping.set()
        if self._thread is not None:
            self._http.shutdown()
            self._thread.join()
            self._thread = None
        self._http.server_close()

    def __enter__(self) -> SimulatorServer:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.stop()


class _Listener(ThreadingHTTPServer):
    daemon_threads = True
    #: Due server sulla stessa porta sono un errore da vedere. Su Windows
    #: ``SO_REUSEADDR`` li permetterebbe.
    allow_reuse_address = sys.platform != "win32"
    allow_reuse_port = False

    def __init__(self, address: tuple[str, int], simulator: SimulatorServer) -> None:
        self.simulator = simulator
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, _Handler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Chi chiude la connessione a metà non è un errore da raccontare."""
        if not isinstance(sys.exception(), ConnectionError | TimeoutError):
            super().handle_error(request, client_address)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "einvoice-simulator"
    sys_version = ""
    #: Chi apre una connessione e non dice niente non la tiene per sempre.
    timeout = 60
    server: _Listener

    def log_message(self, format: str, *args: Any) -> None:
        """Niente su stderr: le richieste stanno nel registro."""

    def _answer(self) -> None:
        simulator = self.server.simulator
        try:
            if not self._is_welcome(simulator):
                raise _Unreadable("Il simulatore risponde solo a questa macchina.", 403)
            request = SimRequest.build(self.command, self.path, dict(self.headers.items()), self._body())
        except ValueError as exc:
            # Il resto del corpo è ancora da leggere: la connessione non serve più.
            self.close_connection = True
            self._send(json_response({"error": str(exc)}, getattr(exc, "status", 400)))
            return
        if request.path == CONTROL or request.path.startswith(CONTROL + "/"):
            self._send(_command(simulator, request))
            return
        try:
            self._send(simulator.wire.provider.handle(request))
        except NotSent:
            self._drop(reset=True)
        except AnswerLost:
            simulator.stopping.wait(simulator.hang)
            self._drop()

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _answer

    def _is_welcome(self, simulator: SimulatorServer) -> bool:
        """``False`` per ciò che una pagina web altrui chiede attraverso il browser."""
        if simulator.allow_remote:
            return True
        origin = self.headers.get("Origin")
        hosts = [urlsplit(f"//{self.headers.get('Host') or ''}").hostname or ""]
        hosts += [urlsplit(origin).hostname or ""] if origin else []
        return all(is_local(host) for host in hosts)

    def _body(self) -> bytes:
        """Il corpo della richiesta.

        :raises _Unreadable: non si legge, o è troppo grande.
        """
        if self.headers.get("Transfer-Encoding"):
            return self._chunks()
        length = self.headers.get("Content-Length") or "0"
        if not _NUMBER.fullmatch(length):
            raise _Unreadable("Content-Length non si legge")
        if int(length) > _MAX_BODY:
            raise _Unreadable(_TOO_LARGE, 413)
        return self._read(int(length))

    def _read(self, size: int) -> bytes:
        """``size`` byte: un invio interrotto a metà non è un documento."""
        content = self.rfile.read(size)
        if len(content) < size:
            raise _Unreadable("Corpo della richiesta incompleto")
        return content

    def _chunks(self) -> bytes:
        """Un corpo ``chunked``: http.server non lo legge da solo."""
        body = b""
        while True:
            found = _CHUNK_SIZE.fullmatch(self.rfile.readline(1024).strip())
            if found is None:
                raise _Unreadable("Corpo chunked illeggibile")
            size = int(found[1], 16)
            if len(body) + size > _MAX_BODY:
                raise _Unreadable(_TOO_LARGE, 413)
            body += self._read(size)
            self.rfile.readline(1024)
            if size == 0:
                return body

    def _send(self, response: SimResponse) -> None:
        self.send_response(response.status)
        self.send_header("X-Simulated", "einvoice")
        for name, value in response.headers.items():
            if name.lower() != "content-length":
                self.send_header(name, value)
        if response.status not in (204, 304):
            self.send_header("Content-Length", str(len(response.body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD" and response.status not in (204, 304):
            self.wfile.write(response.body)

    def _drop(self, *, reset: bool = False) -> None:
        """Chiude senza rispondere; ``reset`` come una porta che rifiuta."""
        self.close_connection = True
        if reset:
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            return
        with contextlib.suppress(OSError):  # chi chiama si era già stancato di aspettare
            self.connection.shutdown(socket.SHUT_RDWR)


# ── i comandi ──────────────────────────────────────────────────────────────


def _command(simulator: SimulatorServer, request: SimRequest) -> SimResponse:
    name = request.path.removeprefix(CONTROL).strip("/")
    handler = _COMMANDS.get((request.method, name))
    if handler is None:
        known = ", ".join(f"{method} {CONTROL}/{path}" for method, path in _COMMANDS)
        return json_response({"error": f"Comando sconosciuto. Disponibili: {known}"}, 404)
    if request.method == "POST" and "json" not in request.header("Content-Type").lower():
        # Un modulo HTML può mandare un POST a chiunque, ma non un JSON.
        return json_response({"error": "Serve Content-Type: application/json"}, 415)
    try:
        if handler is _deliver:
            # Chi riceve una notifica può chiedere subito lo stato: senza lucchetto.
            return json_response(handler(simulator, request))
        with simulator.wire.provider.lock:
            return json_response(handler(simulator, request))
    except (EInvoiceError, ValueError) as exc:
        return json_response({"error": str(exc)}, 400)
    except OSError as exc:
        return json_response({"error": f"Consegna non riuscita: {exc}"}, 502)


def _info(simulator: SimulatorServer, _request: SimRequest) -> dict[str, Any]:
    service = simulator.wire.provider.service
    return {"provider": service.settings.key, "shape": service.shape, "simulated": True,
            "url": simulator.url, "scenario": simulator.wire.provider.script.current.text,
            "next": simulator.wire.provider.script.waiting,
            "operations": list(service.operations), "now": service.network.now().isoformat(),
            "documents": len(simulator.wire.documents), "exchanges": len(simulator.wire.log)}


def _documents(simulator: SimulatorServer, _request: SimRequest) -> dict[str, Any]:
    network = simulator.wire.provider.network
    return {"documents": [
        {"id": d.key, "scenario": d.plan.text, "network_id": d.network_id, "rejected": d.rejected,
         "events": [{"step": e.key, "at": e.at.isoformat(), "status": e.status, "final": e.final}
                    for e in network.events(d)],
         "errors": [finding.to_dict() for finding in d.submission.blocking]}
        for d in simulator.wire.documents]}


def _log(simulator: SimulatorServer, request: SimRequest) -> dict[str, Any]:
    wanted = request.query.get("personal_data", "").lower() in ("1", "true", "yes")
    return simulator.wire.log.to_dict(personal_data=wanted)


def _hook(hook: Webhook) -> dict[str, Any]:
    return {"id": hook.provider_id, "step": hook.kind, "at": hook.at.isoformat(),
            "headers": dict(hook.headers), "body": hook.body.decode("utf-8", "replace")}


def _webhooks(simulator: SimulatorServer, request: SimRequest) -> dict[str, Any]:
    return {"webhooks": [_hook(h) for h in simulator.wire.webhooks(request.query.get("id"))]}


def _deliver(simulator: SimulatorServer, request: SimRequest) -> dict[str, Any]:
    """Manda le notifiche a chi le aspetta. Mai fuori dalla macchina: portano dati di fatture."""
    fields = request.json_object()
    parts = urlsplit(str(fields.get("url") or ""))
    if parts.scheme != "http" or not is_local(parts.hostname or ""):
        raise ValueError("url: serve un indirizzo http:// di questa macchina")
    answers = []
    for hook in simulator.wire.webhooks(fields.get("id")):
        connection = http.client.HTTPConnection(parts.hostname or "", parts.port or 80, timeout=10)
        try:
            connection.request("POST", (parts.path or "/") + (f"?{parts.query}" if parts.query else ""),
                               body=hook.body, headers=dict(hook.headers))
            answers.append({"id": hook.provider_id, "step": hook.kind,
                            "status": connection.getresponse().status})
        finally:
            connection.close()
    return {"delivered": answers}


def _scenario(simulator: SimulatorServer, request: SimRequest) -> dict[str, Any]:
    fields = request.json_object()
    given = fields.get("scenarios") or fields.get("scenario")
    names = [given] if isinstance(given, str) else given
    if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
        raise ValueError('serve {"scenarios": ["timeout_after", "auto"]}')
    simulator.wire.next_scenario(*names)
    return {"next": simulator.wire.provider.script.waiting}


def _advance(simulator: SimulatorServer, request: SimRequest) -> dict[str, Any]:
    seconds = request.json_object().get("seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, int | float) or seconds < 0:
        raise ValueError('serve {"seconds": 3600}, da 0 in su')
    return {"now": simulator.wire.advance(seconds=seconds).isoformat()}


def _reset(simulator: SimulatorServer, _request: SimRequest) -> dict[str, Any]:
    simulator.reset()
    return {"reset": True}


_COMMANDS: dict[tuple[str, str], Callable[[SimulatorServer, SimRequest], dict[str, Any]]] = {
    ("GET", ""): _info, ("GET", "documents"): _documents, ("GET", "log"): _log,
    ("GET", "webhooks"): _webhooks, ("POST", "webhooks"): _deliver, ("POST", "scenario"): _scenario,
    ("POST", "advance"): _advance, ("POST", "reset"): _reset}
