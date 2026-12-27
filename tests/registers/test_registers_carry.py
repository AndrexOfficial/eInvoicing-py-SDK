"""Portare davvero una richiesta: che cosa vuol dire ogni modo in cui la rete può fallire."""
from __future__ import annotations

import asyncio

import httpx
import pytest

from einvoice.registers import Failure, RegisterRequest, carry

REQUEST = RegisterRequest("/cgi-bin/fpmate.cgi?devid=local_printer", "<x>è</x>",
                          {"Content-Type": "text/xml; charset=utf-8"}, timeout=42.0, acts=True)


def _carried(handler, auth=None, base="http://192.168.1.40/"):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await carry(REQUEST, base, client=client, auth=auth)

    return asyncio.run(go())


def test_the_request_arrives_as_it_was_written():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, text="<ok/>")

    answer = _carried(handler)
    assert answer.status == 200 and answer.body == "<ok/>" and answer.failure is None
    [request] = seen
    assert str(request.url) == "http://192.168.1.40/cgi-bin/fpmate.cgi?devid=local_printer"
    assert request.method == "POST" and request.content == "<x>è</x>".encode()
    assert request.headers["content-type"] == "text/xml; charset=utf-8"
    assert request.extensions["timeout"]["read"] == 42.0 and request.extensions["timeout"]["connect"] == 8.0


@pytest.mark.parametrize(("error", "failure"), [
    (httpx.ConnectError("no"), Failure.NOT_SENT), (httpx.ConnectTimeout("no"), Failure.NOT_SENT),
    (httpx.PoolTimeout("no"), Failure.NOT_SENT), (httpx.UnsupportedProtocol("no"), Failure.NOT_SENT),
    # Da qui in poi il registratore può aver ricevuto il comando.
    (httpx.ReadTimeout("no"), Failure.LOST), (httpx.WriteTimeout("no"), Failure.LOST),
    (httpx.ReadError("no"), Failure.LOST), (httpx.WriteError("no"), Failure.LOST),
    (httpx.RemoteProtocolError("no"), Failure.LOST), (httpx.DecodingError("no"), Failure.LOST)])
def test_never_sent_or_lost(error, failure):
    def handler(request):
        raise error

    answer = _carried(handler)
    assert answer.failure is failure and answer.status is None and answer.detail == type(error).__name__


def test_a_malformed_address_is_never_sent():
    assert _carried(lambda request: httpx.Response(200), base="http://[::1").failure is Failure.NOT_SENT


def test_redirects_are_not_followed():
    answer = _carried(lambda request: httpx.Response(302, headers={"location": "http://altrove/"}))
    assert answer.status == 302


def test_digest_access():
    calls = []

    def handler(request):
        calls.append(request.headers.get("authorization", ""))
        if not calls[-1]:
            return httpx.Response(401, headers={"www-authenticate": 'Digest realm="fp", nonce="abc", qop="auth"'})
        return httpx.Response(200, text="<ok/>")

    assert _carried(handler, auth=("epson", "epson")).status == 200
    assert calls[0] == "" and calls[1].startswith("Digest ")


@pytest.mark.parametrize("challenge", [
    "Digest realm", 'Digest realm="fp"',                                        # scritta a metà
    'Digest realm="fp", nonce="abc", algorithm="SHA-3"',                        # non la conosce nessuno
    'Digest realm="fp", nonce="abc", qop="auth-int"'])
def test_a_challenge_nobody_understands_is_a_refusal(challenge):
    calls = []

    def handler(request):
        calls.append(request.headers.get("authorization"))
        return httpx.Response(401, headers={"www-authenticate": challenge})

    answer = _carried(handler, auth=("epson", "epson"))
    assert (answer.status, answer.failure) == (401, None)      # una risposta: non è uscito niente
    assert calls == [None]


def test_a_wrong_password_is_not_insisted_upon():
    calls = []

    def handler(request):
        calls.append(request.headers.get("authorization", ""))
        return httpx.Response(401, headers={"www-authenticate": 'Digest realm="fp", nonce="abc", qop="auth"'})

    assert _carried(handler, auth=("epson", "sbagliata")).status == 401
    assert [call[:7] for call in calls] == ["", "Digest "]


def test_basic_access_after_a_refusal():
    calls = []

    def handler(request):
        calls.append(request.headers.get("authorization", ""))
        if not calls[-1].startswith("Basic "):
            return httpx.Response(401, headers={"www-authenticate": 'Basic realm="RT"'})
        return httpx.Response(200, text="<ok/>")

    assert _carried(handler, auth=("user", "pw")).status == 200
    assert calls == ["", "Basic dXNlcjpwdw=="]


def test_an_endless_answer_is_cut():
    assert len(_carried(lambda request: httpx.Response(200, text="x" * 700_000)).body) == 512 * 1024
