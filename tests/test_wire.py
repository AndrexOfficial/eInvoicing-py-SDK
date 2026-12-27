"""Le connessioni si aprono in un posto solo, e sempre cifrate.

La prima prova legge il sorgente: un adattatore che apre da sé una connessione
salta i controlli dell'ambiente, il simulatore e gli eventi, e nessun'altra
prova se ne accorgerebbe.
"""
import ast
from pathlib import Path

import httpx
import pytest

import einvoice
from einvoice.transport.wire import NETWORK, NetworkWire, Wire
from wire_tools import ScriptedWire

ROOT = Path(einvoice.__file__).parent

#: Ciò che apre una connessione, con i nomi delle librerie.
OPENERS = {"AsyncClient", "Client", "SMTP", "SMTP_SSL", "IMAP4", "IMAP4_SSL", "create_connection", "socket",
           "urlopen", "open_connection", "HTTPConnection", "HTTPSConnection", "create_server"}
#: Chi le apre, e perché può.
ALLOWED = {
    ("transport/wire.py", "AsyncClient"), ("transport/wire.py", "SMTP"), ("transport/wire.py", "SMTP_SSL"),
    ("transport/wire.py", "IMAP4"), ("transport/wire.py", "IMAP4_SSL"),
    # Il ``client_transport`` di chi chiama, dentro ``gate.guard``.
    ("transport/ksef.py", "AsyncClient"),
    # La conservazione, che non è un trasporto di fatture.
    ("conservation.py", "AsyncClient"),
}


def _opened_in(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call):
            called = node.func
            name = called.attr if isinstance(called, ast.Attribute) else getattr(called, "id", "")
            if name in OPENERS:
                yield path.relative_to(ROOT).as_posix(), name


def test_only_the_wire_opens_connections():
    sources = [p for p in ROOT.rglob("*.py") if "simulator" not in p.relative_to(ROOT).parts]
    found = {opened for path in sources for opened in _opened_in(path)}
    assert found <= ALLOWED, "una connessione nuova passa da self.wire"
    assert {name for file, name in found if file == "transport/wire.py"} == {
        "AsyncClient", "SMTP", "SMTP_SSL", "IMAP4", "IMAP4_SSL"}


def test_the_wires_have_one_shape():
    assert isinstance(NETWORK, Wire) and isinstance(ScriptedWire(), Wire)
    assert NETWORK.simulated is False


def test_the_real_client_never_follows_a_redirect():
    client = NetworkWire().http(timeout=7.0)
    assert client.follow_redirects is False and client.timeout == httpx.Timeout(7.0)


# ── la posta ────────────────────────────────────────────────────────────────


class _Server:
    """Il posto di ``smtplib.SMTP`` e ``imaplib.IMAP4``: ricorda come lo si apre."""

    def __init__(self, log, kind, broken):
        self.log, self.kind, self.broken = log, kind, broken

    def __call__(self, host, port, **options):
        self.log.append((self.kind, host, port, options))
        return self

    def starttls(self, **options):
        self.log.append(("STARTTLS", options))
        if self.broken:
            raise OSError("certificato rifiutato")

    def close(self):
        self.log.append(("chiusa",))

    shutdown = close


@pytest.fixture
def servers(monkeypatch):
    def install(broken=False):
        log = []
        for library, names in (("smtplib", ("SMTP", "SMTP_SSL")), ("imaplib", ("IMAP4", "IMAP4_SSL"))):
            for name in names:
                monkeypatch.setattr(f"einvoice.transport.wire.{library}.{name}", _Server(log, name, broken))
        return log
    return install


@pytest.mark.parametrize(("open_with", "plain", "tls", "argument"), [
    ("smtp", "SMTP", "SMTP_SSL", "context"), ("imap", "IMAP4", "IMAP4_SSL", "ssl_context")])
def test_mail_is_encrypted_with_the_context_it_is_given(servers, open_with, plain, tls, argument):
    log, connect = servers(), getattr(NetworkWire(), open_with)

    connect("posta.example", 1, timeout=3.0, security="ssl", context="CTX")
    assert log == [(tls, "posta.example", 1, {"timeout": 3.0, argument: "CTX"})]

    log.clear()
    connect("posta.example", 2, timeout=3.0, security="starttls", context="CTX")
    assert log == [(plain, "posta.example", 2, {"timeout": 3.0}), ("STARTTLS", {argument: "CTX"})]


@pytest.mark.parametrize("open_with", ["smtp", "imap"])
def test_mail_never_travels_in_clear_text(servers, open_with):
    """Una sicurezza sconosciuta non apre niente, e un STARTTLS fallito chiude."""
    log, connect = servers(broken=True), getattr(NetworkWire(), open_with)

    for wrong in ("", "none", "plain", "STARTTLS"):
        with pytest.raises(ValueError, match="starttls"):
            connect("posta.example", 25, timeout=3.0, security=wrong, context=None)
    assert log == []

    with pytest.raises(OSError, match="certificato rifiutato"):
        connect("posta.example", 25, timeout=3.0, security="starttls", context="CTX")
    assert log[-1] == ("chiusa",)
