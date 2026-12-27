"""Il simulatore dietro una porta: stesse risposte del filo, comandi, rifiuti."""
from __future__ import annotations

import base64
import http.client
import http.server
import json
import os
import signal
import socket
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import pytest
from sim_tools import BY_HAND, PROVIDERS, START, adapter, run, sale_for, send, shape_of, simulated

from einvoice.cli import main as einvoice_main
from einvoice.errors import OutcomeUnknown, ProviderConfigError
from einvoice.mock import MockClock
from einvoice.simulator import FAULTS, MODIFIERS, OUTCOMES
from einvoice.simulator.cli import main
from einvoice.simulator.server import CONTROL, SimulatorServer, is_local
from einvoice.transport.presets import PROVIDER_PRESETS

JSON = {"Content-Type": "application/json"}


def call(url: str, method: str = "GET", body: object = None, headers: dict | None = None) -> tuple[int, dict]:
    """Una chiamata senza le librerie degli adattatori, come da un altro linguaggio."""
    parts = urlsplit(url)
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=5)
    try:
        connection.request(method, parts.path + (f"?{parts.query}" if parts.query else ""),
                           json.dumps(body) if body is not None else None, headers if headers is not None else JSON)
        response = connection.getresponse()
        assert response.headers["X-Simulated"] == "einvoice"
        return response.status, json.loads(response.read() or b"null")
    finally:
        connection.close()


def raw(url: str, request: bytes) -> bytes:
    """Ciò che torna a una richiesta scritta a mano, anche sbagliata."""
    parts = urlsplit(url)
    with socket.create_connection((parts.hostname, parts.port), timeout=5) as connection:
        connection.sendall(request)
        connection.shutdown(socket.SHUT_WR)
        return b"".join(iter(lambda: connection.recv(65536), b""))


@pytest.fixture
def server():
    with SimulatorServer("aruba", clock=MockClock(START)) as running:
        yield running


# ── le stesse risposte ─────────────────────────────────────────────────────


#: Uno per forma, e quante chiamate fa. SdICoop, VERI*FACTU e Storecove non hanno una lettura
#: dello stato.
SAMPLES = {"openapi_it": 2, "b2brouter": 2, "storecove": 1, "aruba": 3, "fattureincloud": 5, "zucchetti": 2,
           "ksef": 6, "sdicoop": 1, "verifactu": 1}


@pytest.mark.parametrize(("key", "requests"), SAMPLES.items())
def test_the_port_and_the_wire_give_the_same_answers(key, requests):
    """Le richieste che l'adattatore vero fa sul filo, ripetute byte per byte alla porta."""
    options = {"ids": "stesso seme", "clock": MockClock(START.replace(year=2090)), "remembers": False}
    transport, wire = simulated(key, **options)
    seen, handle = [], wire.provider.handle
    wire.provider.handle = lambda request: seen.append((request, handle(request))) or seen[-1][1]
    result = send(transport, key)
    if requests > 1:
        run(transport.fetch_status(result.provider_id))
    assert len(seen) >= requests
    with SimulatorServer(key, **options) as running:
        parts = urlsplit(running.url)
        connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=5)
        for request, expected in seen:
            connection.request(request.method, f"{request.path}?{urlencode(request.query)}", request.body,
                               {**request.headers, "host": parts.netloc})
            answer = connection.getresponse()
            assert (answer.status, answer.read()) == (expected.status, expected.body), request.path
            assert answer.headers["X-Simulated"] == "einvoice"
        connection.close()


@pytest.mark.parametrize("key", ["aruba", "fattureincloud", "ksef", "storecove"])
def test_the_production_adapter_reaches_the_port(key):
    """Come lo usa chi ha già un programma: ``sandbox_base_url`` e niente altro."""
    with SimulatorServer(key) as running:
        transport = adapter(key, environment="simulator", sandbox_base_url=running.url)
        result = send(transport, key)
        status = run(transport.fetch_status(result.provider_id))
        assert result.environment == "simulator" and result.status == "submitted"
        assert status.status != "rejected"
        assert [d["id"] for d in call(f"{running.url}{CONTROL}/documents")[1]["documents"]] == [result.provider_id]


# ── i guasti del canale ────────────────────────────────────────────────────


def test_a_lost_answer_is_a_closed_connection(server):
    transport = adapter("aruba", environment="simulator", sandbox_base_url=server.url)
    server.wire.next_scenario("timeout_after", "unreachable@send")
    with pytest.raises(OutcomeUnknown):
        send(transport, "aruba")
    assert len(server.wire.documents) == 1  # il fornitore l'ha preso
    with pytest.raises(OutcomeUnknown):
        send(transport, "aruba", number="108/A")
    assert len(server.wire.documents) == 1  # questo invece non è mai arrivato


def test_who_got_tired_of_waiting_leaves_no_trace_on_the_terminal(capfd):
    with SimulatorServer("aruba", scenario="timeout_before*always@auth", hang=0.15) as running:
        parts = urlsplit(running.url)
        connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=0.05)
        connection.request("POST", "/auth/signin", b"grant_type=password")
        with pytest.raises(TimeoutError):
            connection.getresponse()
        connection.close()
        threading.Event().wait(0.2)
    assert capfd.readouterr() == ("", "")


# ── i comandi ──────────────────────────────────────────────────────────────


def test_the_commands_tell_what_happened(server):
    control = server.url + CONTROL
    status, info = call(control + "/")
    assert status == 200 and info["simulated"] is True
    assert (info["provider"], info["shape"], info["documents"]) == ("aruba", "aruba", 0)
    result = send(adapter("aruba", environment="simulator", sandbox_base_url=server.url), "aruba")

    [document] = call(control + "/documents")[1]["documents"]
    assert document["id"] == result.provider_id and document["rejected"] is False
    assert [event["step"] for event in document["events"]][-1] == "RC"

    invoice = base64.b64encode(sale_for("aruba")[0].content).decode()
    assert invoice in json.dumps(call(control + "/log?personal_data=true")[1])
    log = json.dumps(call(control + "/log")[1])
    assert invoice not in log and "IT07643520567" not in log

    hooks = call(control + "/webhooks")[1]["webhooks"]
    assert hooks and {hook["id"] for hook in hooks} == {result.provider_id}
    assert call(f"{control}/webhooks?id=mai-visto")[0] == 400


def test_the_next_sends_take_the_scenarios_in_order(server):
    control = server.url + CONTROL
    assert call(control + "/scenario", "POST", {"scenarios": ["rejected:00404", "auto"]})[0] == 200
    assert call(control + "/")[1]["next"] == ["rejected:00404", "auto"]
    transport = adapter("aruba", environment="simulator", sandbox_base_url=server.url)
    first, second = (send(transport, "aruba", number=number) for number in ("1", "2"))
    assert run(transport.fetch_status(first.provider_id)).status == "rejected"
    assert run(transport.fetch_status(second.provider_id)).status == "delivered"
    status, answer = call(control + "/scenario", "POST", {"scenario": "timeout_afte"})
    assert status == 400 and "timeout_after" in answer["error"]
    assert call(control + "/scenario", "POST", {"scenarios": []})[0] == 400


def test_time_goes_by_on_request(server):
    control = server.url + CONTROL
    assert call(control + "/advance", "POST", {"seconds": 3600})[1] == {"now": "2026-12-04T10:00:00+00:00"}
    for wrong in (-1, True, "3600", None):
        assert call(control + "/advance", "POST", {"seconds": wrong})[0] == 400
    with SimulatorServer("aruba") as real_clock:
        status, answer = call(real_clock.url + CONTROL + "/advance", "POST", {"seconds": 1})
        assert status == 400 and "MockClock" in answer["error"]


def test_reset_forgets_everything(server):
    send(adapter("aruba", environment="simulator", sandbox_base_url=server.url), "aruba")
    assert call(server.url + CONTROL + "/reset", "POST", {})[1] == {"reset": True}
    assert call(server.url + CONTROL + "/documents")[1] == {"documents": []}
    assert call(server.url + CONTROL + "/log")[1]["exchanges"] == []


def test_the_notifications_reach_a_receiver_on_this_machine(server):
    received = []

    class Receiver(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            received.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    listener = http.server.HTTPServer(("127.0.0.1", 0), Receiver)
    threading.Thread(target=listener.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    try:
        transport = adapter("aruba", environment="simulator", sandbox_base_url=server.url)
        result = send(transport, "aruba")
        status, answer = call(server.url + CONTROL + "/webhooks", "POST", {
            "url": f"http://127.0.0.1:{listener.server_port}/aruba?chiave=1", "id": result.provider_id})
    finally:
        listener.shutdown()
        listener.server_close()
    assert status == 200 and {item["status"] for item in answer["delivered"]} == {204}
    assert [path for path, _body in received] == ["/aruba?chiave=1"] * len(answer["delivered"])
    assert received and transport.parse_notification(json.loads(received[-1][1])) is not None


@pytest.mark.parametrize("url", ["http://example.org/x", "https://127.0.0.1/x", "http://192.168.1.5/x", "", "file:///etc",
                                 "http://127.0.0.1.example.org/"])
def test_a_notification_never_leaves_the_machine(server, url):
    send(adapter("aruba", environment="simulator", sandbox_base_url=server.url), "aruba")
    assert call(server.url + CONTROL + "/webhooks", "POST", {"url": url})[0] == 400


def test_a_receiver_that_is_not_there_is_said(server):
    send(adapter("aruba", environment="simulator", sandbox_base_url=server.url), "aruba")
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    status, answer = call(server.url + CONTROL + "/webhooks", "POST", {"url": f"http://127.0.0.1:{port}/"})
    assert status == 502 and "Consegna non riuscita" in answer["error"]


# ── ciò che rifiuta ────────────────────────────────────────────────────────


@pytest.mark.parametrize("headers", [
    {"Host": "pagina.example"}, {"Origin": "https://pagina.example"}, {"Origin": "null"}, {"Host": ""},
    {"Host": "127.0.0.1.pagina.example"}])
def test_a_page_in_the_browser_reads_nothing(server, headers):
    """Un sito altrui non legge il registro, nemmeno facendo puntare il suo nome qui."""
    for path in (CONTROL + "/log", "/auth/userInfo"):
        assert call(server.url + path, headers=headers)[0] == 403
    assert len(server.wire.log) == 0


def test_a_form_in_a_page_commands_nothing(server):
    for kind in ("text/plain", "application/x-www-form-urlencoded", ""):
        assert call(server.url + CONTROL + "/reset", "POST", {}, headers={"Content-Type": kind})[0] == 415
    status, answer = call(server.url + CONTROL + "/niente")
    assert status == 404 and f"GET {CONTROL}/log" in answer["error"]


@pytest.mark.parametrize(("lines", "status"), [
    ("Content-Length: abc\r\n\r\n", 400), ("Content-Length: -5\r\n\r\n", 400),
    ("Content-Length: 99999999999\r\n\r\n", 413), ("Content-Length: 50\r\n\r\ntroppo corto", 400),
    ("Transfer-Encoding: chunked\r\n\r\nzz\r\n", 400), ("Transfer-Encoding: chunked\r\n\r\nffffffff\r\n", 413),
    ("Transfer-Encoding: chunked\r\n\r\n20\r\ntroppo corto", 400)])
def test_a_body_that_cannot_be_read_is_refused(server, lines, status):
    answer = raw(server.url, b"POST /auth/signin HTTP/1.1\r\nHost: 127.0.0.1\r\n" + lines.encode())
    assert answer.startswith(f"HTTP/1.1 {status} ".encode()) and answer.count(b"HTTP/1.1") == 1
    assert len(server.wire.log) == 0


def test_a_malformed_address_does_not_break_the_server(server):
    assert raw(server.url, b"GET / HTTP/1.1\r\nHost: [\r\n\r\n").startswith(b"HTTP/1.1 400 ")
    assert raw(server.url, b"GET http://[/ HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n").startswith(b"HTTP/1.1 400 ")


def test_a_chunked_body_is_read_whole(server):
    form = b"grant_type=password&username=u&password=p"
    chunks = b"".join(b"%x;nota=1\r\n%s\r\n" % (len(part), part) for part in (form[:10], form[10:])) + b"0\r\n\r\n"
    answer = raw(server.url, b"POST /auth/signin HTTP/1.1\r\nHost: localhost\r\nContent-Type: "
                             b"application/x-www-form-urlencoded\r\nTransfer-Encoding: chunked\r\n\r\n" + chunks)
    assert answer.startswith(b"HTTP/1.1 200 ") and b"access_token" in answer


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.5", "", "::", "simulatore.example", "127.0.0.1.example"])
def test_it_listens_only_on_this_machine(host):
    assert not is_local(host)
    with pytest.raises(ProviderConfigError, match="allow_remote"):
        SimulatorServer("aruba", host=host)


def test_another_address_must_be_asked_by_name():
    with SimulatorServer("aruba", host="0.0.0.0", allow_remote=True) as running:
        port = urlsplit(running.url).port
        assert call(f"http://127.0.0.1:{port}{CONTROL}/", headers={"Host": "altra-macchina.example"})[0] == 200


@pytest.mark.parametrize(("host", "local"), [
    ("127.0.0.1", True), ("127.8.8.8", True), ("localhost", True), ("LOCALHOST", True), ("[::1]", True),
    ("::1", True), ("10.0.0.1", False), ("localhost.example", False), ("0", False)])
def test_what_counts_as_this_machine(host, local):
    assert is_local(host) is local


@pytest.mark.parametrize(("provider", "why"), [
    ("sdi_pec", "SMTP"), *((key, "lo consegna una persona") for key in BY_HAND)])
def test_who_does_not_speak_http_has_no_port(provider, why):
    with pytest.raises(ProviderConfigError, match=why):
        SimulatorServer(provider)


# ── il comando ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("command", [main, lambda argv: einvoice_main(["simulator", *argv])])
def test_the_command_lists_providers_and_scenarios(command, capsys):
    assert command(["--list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    listed = dict(line.split()[:2] for line in lines)
    assert {key: listed.get(key) for key in PROVIDERS} == {key: shape_of(key) for key in PROVIDERS}
    generic = {line.split()[0] for line in lines if "forma generica" in line}
    assert generic == {key for key in PROVIDERS if PROVIDER_PRESETS[key].missing_adapter}
    assert command(["--scenarios"]) == 0
    text = capsys.readouterr().out
    assert all(f"  {name} " in text for name in [*OUTCOMES, *FAULTS, *MODIFIERS])


@pytest.mark.parametrize(("arguments", "code", "words"), [
    ([], 2, "--provider"), (["--provider", "inesistente"], 1, "inesistente"), (["--provider", "sdi_pec"], 1, "SMTP"),
    (["--provider", "aruba", "--host", "0.0.0.0"], 1, "--allow-remote"),
    (["--provider", "aruba", "--scenario", "timeout_afte"], 1, "timeout_after"),
    (["--provider", "aruba", "--step", "presto"], 1, "presto"),
    (["--provider", "face"], 1, "face")])
def test_what_cannot_start_says_why(arguments, code, words, capsys):
    assert main(arguments) == code
    assert words.lower() in capsys.readouterr().err.lower()


@pytest.mark.parametrize("arguments", [
    ["--port", "70000"], ["--port", "ottanta"], ["--hang", "-1"], ["--hang", "nan"], ["--credential", "api_key"],
    ["--credential", "=x"]])
def test_a_wrong_argument_is_an_argument_error(arguments, capsys):
    with pytest.raises(SystemExit) as raised:
        main(["--provider", "aruba", *arguments])
    assert raised.value.code == 2 and arguments[1] in capsys.readouterr().err


def test_a_busy_port_is_said(server, capsys):
    assert main(["--provider", "aruba", "--port", str(urlsplit(server.url).port)]) == 1
    assert "Impossibile ascoltare" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM su Windows non si può prendere")
def test_the_command_runs_until_it_is_stopped(tmp_path):
    """Da capo a fondo: parte, risponde, si ferma con SIGTERM e salva il registro."""
    source = Path(__file__).resolve().parents[2] / "src"
    log = tmp_path / "registro.json"
    process = subprocess.Popen(
        [sys.executable, "-m", "einvoice.simulator", "--provider", "storecove", "--port", "0", "--seed", "x",
         "--credential", "api_key=prova", "--log", str(log)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env={**os.environ, "PYTHONPATH": str(source)})
    try:
        url = process.stdout.readline().split()[-1]
        rendered, _invoice = sale_for("storecove")
        for key, status in (("sbagliata", 401), ("prova", 200)):
            assert call(url + "/api/v2/document_submissions/x/evidence", headers={
                "Authorization": f"Bearer {key}"})[0] in (status, 404)
        assert rendered.content
    finally:
        process.send_signal(signal.SIGTERM)
        out, err = process.communicate(timeout=10)
    assert (process.returncode, err) == (0, "")
    assert "Richieste ricevute: 2" in out
    saved = log.read_text(encoding="utf-8")
    assert json.loads(saved)["provider"] == "storecove" and json.loads(saved)["personal_data"] is False
    assert "sbagliata" not in saved and "prova" not in saved
