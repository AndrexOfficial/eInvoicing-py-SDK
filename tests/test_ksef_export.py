"""Le fatture ricevute da KSeF in un pacchetto, contro un KSeF finto che lo prepara davvero.

``POST /invoices/exports`` e ``GET /invoices/exports/{referenceNumber}`` dell'OpenAPI
2.11.1, e la guida https://github.com/CIRFMF/ksef-docs/blob/main/pobieranie-faktur/
przyrostowe-pobieranie-faktur.md, letti il 2026-12-26. Il server finto apre la chiave AES
con quella del Ministero, cifra le parti con codice suo e le tiene su un altro host, dove
il token non deve arrivare.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import zipfile
from datetime import datetime, timedelta

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7

from einvoice.errors import ProviderConfigError, ProviderError, ProviderUnreachable, RateLimited
from einvoice.transport import TransportConfig, _ksef_export, get_transport
from test_ksef_inbox import Archive, _all, _back, _hash, _number, _numbers
from test_ksef_transport import TOKEN, _oaep_decrypt, _transport

STORAGE = "https://ksef-api-storage.example"
#: La firma di un indirizzo, coi caratteri che nella query vanno scritti in codice.
SIGNATURE = "8mKZEU8Reuz/n7wHi4T+Y8BzLeD5l8bR2xJsBxIgDEY="
STATUS = {
    100: "Eksport faktur w toku", 200: "Eksport faktur zakończony sukcesem",
    210: "Eksport faktur wygasł i nie jest już dostępny do pobrania",
    415: "Błąd odszyfrowania dostarczonego klucza",
    420: "Zakres filtrowania wykracza poza dostępny zakres danych",
    500: "Nieznany błąd (500)", 550: "Operacja została anulowana przez system"}


def _sealed(content: bytes, key: bytes, iv: bytes) -> bytes:
    padder = PKCS7(128).padder()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return encryptor.update(padder.update(content) + padder.finalize()) + encryptor.finalize()


def _zip(files: dict[str, bytes]) -> bytes:
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return packed.getvalue()


class Exporter(Archive):
    """KSeF che prepara pacchetti: ``most`` fatture al massimo, in parti di ``piece`` byte."""

    def __init__(self, dates: list[datetime], *, most: int = 10_000, piece: int = 700):
        super().__init__(dates)
        self.most, self.piece = most, piece
        self.orders: list[dict] = []
        #: Quante volte dire «in corso», e poi che cosa.
        self.polls, self.code = 0, 200
        self.links = 0
        #: Le parti scaricate, e le fatture chieste una per una.
        self.taken: list[httpx.Request] = []
        self.singles: list[str] = []
        self.stored: dict[str, tuple[bytes, str]] = {}
        # Per rovinare una cosa alla volta.
        self.files = lambda files: files
        self.told = lambda package: package
        self.sent = lambda sealed: sealed

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v2")
        if str(request.url).startswith(STORAGE):
            return self._part(request)
        if path == "/invoices/exports":
            self.calls.append((request.method, path))
            assert request.headers["Authorization"] == "Bearer access"
            self.orders.append(json.loads(request.content))
            return httpx.Response(201, json={"referenceNumber": f"20261226-EH-{len(self.orders):010X}-0000000000-00"})
        if path.startswith("/invoices/exports/"):
            self.calls.append((request.method, path))
            return httpx.Response(200, json=self._state(int(path.split("-")[2], 16)))
        return super().__call__(request)

    def _file(self, number: str, request: httpx.Request) -> httpx.Response:
        self.singles.append(number)
        return super()._file(number, request)

    def _state(self, order: int) -> dict:
        code = self.code
        if self.polls:
            self.polls, code = self.polls - 1, 100
        status = {"code": code, "description": STATUS[code], "details": None}
        if code != 200:
            return {"status": status, "completedDate": None, "packageExpirationDate": None, "package": None}
        return {"status": status, "completedDate": _back().isoformat(),
                "packageExpirationDate": _back(days=-1).isoformat(),
                "package": self.told(self._package(self.orders[order - 1]))}

    def _package(self, order: dict) -> dict:
        encryption, period = order["encryption"], order["filters"]["dateRange"]
        key = _oaep_decrypt(self.key, base64.b64decode(encryption["encryptedSymmetricKey"]))
        iv = base64.b64decode(encryption["initializationVector"])
        limits = {"sortOrder": "Asc", "pageOffset": 0, "pageSize": 250}
        most, self.most = self.most, 10_000  # il taglio di un pacchetto è suo, non dell'elenco
        listed = self._list({"dateRange": period}, limits).json()
        self.most = most
        self.asked.pop()
        items = [{**item, "invoiceHash": _hash(self.content)} for item in listed["invoices"]]
        kept, cut = items[:most], len(items) > most
        archive = _zip(self.files({**{f"{item['ksefNumber']}.xml": self.content for item in kept},
                                   "_metadata.json": json.dumps({"invoices": kept}).encode()}))
        self.links += 1
        parts = []
        for number, start in enumerate(range(0, len(archive), self.piece), 1):
            plain = archive[start:start + self.piece]
            sealed, name = _sealed(plain, key, iv), f"{len(self.orders)}-{number:03d}.zip.aes"
            self.stored[name] = (sealed, str(self.links))
            parts.append({
                "ordinalNumber": number, "partName": name, "method": "GET",
                "url": str(httpx.URL(f"{STORAGE}/storage/00/invoice-part/{name}",
                                     params={"skt": str(self.links), "sig": SIGNATURE})),
                "partSize": len(plain), "partHash": _hash(plain),
                "encryptedPartSize": len(sealed), "encryptedPartHash": _hash(sealed),
                "expirationDate": _back(minutes=-30).isoformat()})
        return {"invoiceCount": len(kept), "size": len(archive), "parts": parts[::-1], "isTruncated": cut,
                "lastPermanentStorageDate": kept[-1]["permanentStorageDate"] if cut else None,
                "permanentStorageHwmDate": listed["permanentStorageHwmDate"], "compressionType": "Zip"}

    def _part(self, request: httpx.Request) -> httpx.Response:
        self.taken.append(request)
        sealed, link = self.stored[request.url.path.rpartition("/")[2]]
        # Ogni lettura dello stato dà indirizzi nuovi, e quelli di prima qui non valgono più.
        if dict(request.url.params) != {"skt": link, "sig": SIGNATURE}:
            return httpx.Response(403, content=b"<Error><Code>AuthenticationFailed</Code></Error>")
        return httpx.Response(200, content=self.sent(sealed), headers={"x-ms-meta-hash": _hash(sealed)})


@pytest.fixture(autouse=True)
def pauses(monkeypatch):
    """Le attese si contano, non si fanno."""
    waited: list[float] = []

    async def pause(seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setattr(_ksef_export, "_sleep", pause)
    return waited


def _export(server, **options):
    since = options.pop("since", None)
    return asyncio.run(_transport(server, **options).export_received(since=since))


# ── la domanda e la risposta ───────────────────────────────────────────────


def test_the_order_is_the_one_of_the_guide():
    server = Exporter([])
    since = _back(days=3)
    _export(server, since=since)
    order, = server.orders
    assert set(order) == {"encryption", "filters"}
    assert order["filters"] == {"subjectType": "Subject2", "dateRange": {
        "dateType": "PermanentStorage", "from": since.isoformat(), "restrictToPermanentStorageHwmDate": True}}
    encryption = order["encryption"]
    assert len(_oaep_decrypt(server.key, base64.b64decode(encryption["encryptedSymmetricKey"]))) == 32
    assert len(base64.b64decode(encryption["initializationVector"])) == 16 and encryption["publicKeyId"] == "k" * 44


def test_the_documents_are_those_of_the_list_with_their_files():
    server = Exporter([_back(days=2), _back(days=5)])
    page = _export(server)
    listed = asyncio.run(_transport(server).list_received())
    assert _numbers(page) == [_number(0), _number(1)] == _numbers(listed)
    for found, entry in zip(page, listed, strict=True):
        assert found.content == server.content and found.invoices()[0].number
        for name in ("filename", "received_at", "sdi_id", "sender", "number", "issued_on", "transport"):
            assert getattr(found, name) == getattr(entry, name), name
    assert page.next is None and "30 giorni" in page.message
    assert _back(minutes=3) < page.complete_until < _back(minutes=1)
    assert server.singles == []


def test_the_parts_are_put_in_order_and_each_has_a_fresh_address():
    server = Exporter([_back(days=1)], piece=300)
    assert _export(server).documents[0].content == server.content
    assert len(server.taken) > 3, "il pacchetto ha più parti, elencate al contrario"
    assert [request.url.params["skt"] for request in server.taken] == [
        str(number + 1) for number in range(len(server.taken))]


def test_the_token_does_not_travel_to_the_storage_and_the_signature_is_not_told():
    server = Exporter([_back(days=1)])
    transport = _transport(server)
    asyncio.run(transport.export_received())
    assert server.taken and all("Authorization" not in request.headers for request in server.taken)
    assert STORAGE in transport.addresses()
    assert not [address for address in transport.addresses() if "sig=" in address or "?" in address]


def test_a_cut_package_starts_again_from_the_last_one():
    server = Exporter([_back(hours=100 - n) for n in range(7)], most=3)
    first = _export(server)
    assert _numbers(first) == [_number(n) for n in range(3)]
    assert first.next == server.dates[2].isoformat() and first.complete_until == server.dates[2]
    found = asyncio.run(_all(_transport(server, use_exports=True).received(since=_back(days=20))))
    assert _numbers(found) == [_number(n) for n in range(7)], "tutte, e una volta sola"
    assert all(document.content for document in found)


def test_a_cut_package_that_does_not_say_where_is_an_error():
    server = Exporter([_back(hours=100 - n) for n in range(5)], most=3)
    server.told = lambda package: {**package, "lastPermanentStorageDate": None}
    with pytest.raises(ProviderError, match="da dove riprendere"):
        _export(server)


def test_a_long_period_is_asked_in_pieces_without_a_gap():
    server = Exporter([_back(days=days) for days in (299, 200, 98, 1)])
    since = _back(days=300)
    found = asyncio.run(_all(_transport(server, use_exports=True).received(since=since)))
    assert _numbers(found) == [_number(n) for n in range(4)]
    periods = [order["filters"]["dateRange"] for order in server.orders]
    assert len(periods) == 4 and datetime.fromisoformat(periods[0]["from"]) == since
    assert [one["to"] for one in periods[:-1]] == [one["from"] for one in periods[1:]]
    assert "to" not in periods[-1]


def test_a_shorter_period_is_asked_for_by_name():
    server = Exporter([])
    page = _export(server, since=_back(days=30), export_days=10, subject_type="Subject3")
    order = server.orders[0]["filters"]
    period = order["dateRange"]
    assert order["subjectType"] == "Subject3" and page.next == period["to"]
    assert datetime.fromisoformat(period["to"]) - datetime.fromisoformat(period["from"]) == timedelta(days=10)
    _export(server, since=_back(days=300), export_days=400)
    period = server.orders[1]["filters"]["dateRange"]
    assert datetime.fromisoformat(period["to"]) - datetime.fromisoformat(period["from"]) == timedelta(days=99)


def test_a_period_past_the_mark_has_nothing_yet():
    server = Exporter([])
    server.code = 420
    since = _back(seconds=5)
    page = _export(server, since=since)
    assert len(page) == 0 and page.complete_until == since and page.next is None


def test_nothing_new_downloads_nothing():
    server = Exporter([])
    page = _export(server)
    assert len(page) == 0 and page.complete_until is not None and server.taken == []


@pytest.mark.parametrize("mark", ["2", "2026-12-01", "2026-12-01T00:00:00", "2026-12-01T00:00:00+00:00~0~100"])
def test_a_package_is_continued_with_its_own_mark(mark):
    with pytest.raises(ValueError, match="after"):
        asyncio.run(_transport(Exporter([])).export_received(after=mark))


# ── l'attesa ───────────────────────────────────────────────────────────────


def test_the_package_is_waited_for(pauses):
    server = Exporter([_back(days=1)])
    server.polls = 3
    assert len(_export(server)) == 1 and len(server.orders) == 1
    assert pauses == [5.0, 5.0, 5.0]


def test_a_package_not_ready_is_collected_later_by_whoever_asks_the_same(pauses):
    server = Exporter([_back(days=1)])
    server.polls = 1000
    since = _back(days=2)
    wire = httpx.MockTransport(server)
    for _ in range(2):
        with pytest.raises(ProviderUnreachable, match="ancora preparando") as caught:
            _export(server, since=since, export_wait=20, http_transport=wire)
        assert caught.value.status == "pending" and caught.value.retryable
    assert pauses == [5.0] * 8 and len(server.orders) == 1, "un altro trasporto, lo stesso ordine"
    server.polls = 0
    page = _export(server, since=since, http_transport=wire)
    assert page.documents[0].content == server.content and len(server.orders) == 1
    _export(server, since=since, http_transport=wire)
    assert len(server.orders) == 2, "ritirato quello, il prossimo è nuovo"


def test_an_interrupted_wait_keeps_the_order(monkeypatch):
    server = Exporter([_back(days=1)])
    server.polls = 1

    async def interrupted(seconds: float) -> None:
        raise asyncio.CancelledError

    wire = httpx.MockTransport(server)
    with monkeypatch.context() as patched:
        patched.setattr(_ksef_export, "_sleep", interrupted)
        with pytest.raises(asyncio.CancelledError):
            _export(server, http_transport=wire)
    assert len(_export(server, http_transport=wire)) == 1 and len(server.orders) == 1


def test_an_order_left_for_an_hour_is_made_again(monkeypatch):
    server = Exporter([_back(days=1)])
    server.polls = 1
    wire = httpx.MockTransport(server)
    with pytest.raises(ProviderUnreachable):
        _export(server, export_wait=0, http_transport=wire)
    later = _ksef_export.time.monotonic() + 3601
    monkeypatch.setattr(_ksef_export.time, "monotonic", lambda: later)
    assert len(_export(server, http_transport=wire)) == 1 and len(server.orders) == 2


@pytest.mark.parametrize(("code", "kind"), [
    (210, ProviderUnreachable), (500, ProviderUnreachable), (550, ProviderUnreachable), (415, ProviderError)])
def test_a_package_that_will_not_come_is_ordered_again(code, kind):
    server = Exporter([_back(days=1)])
    server.code = code
    wire = httpx.MockTransport(server)
    with pytest.raises(ProviderError, match=str(code)) as caught:
        _export(server, http_transport=wire)
    assert type(caught.value) is kind and STATUS[code] in str(caught.value)
    server.code = 200
    assert len(_export(server, http_transport=wire)) == 1 and len(server.orders) == 2


def test_too_many_requests_do_not_lose_the_order():
    server = Exporter([_back(days=1)])
    busy = [True]

    def answer(request: httpx.Request) -> httpx.Response:
        if busy and "/invoices/exports/" in request.url.path:
            return httpx.Response(429, headers={"Retry-After": "60"}, json={"status": {
                "code": 429, "description": "Too Many Requests", "details": ["60 żądań na minutę"]}})
        return server(request)

    wire = httpx.MockTransport(answer)
    with pytest.raises(RateLimited) as caught:
        _export(server, http_transport=wire)
    assert caught.value.retry_after == 60
    busy.clear()
    assert len(_export(server, http_transport=wire)) == 1 and len(server.orders) == 1


def test_a_lost_answer_to_the_order_can_be_asked_again():
    server = Exporter([_back(days=1)])
    broken = [True]

    def answer(request: httpx.Request) -> httpx.Response:
        if broken and request.url.path.endswith("/invoices/exports"):
            raise httpx.ReadTimeout("simulato", request=request)
        return server(request)

    wire = httpx.MockTransport(answer)
    with pytest.raises(ProviderUnreachable, match="Nessun documento è partito"):
        _export(server, http_transport=wire)
    broken.clear()
    assert len(_export(server, http_transport=wire)) == 1


# ── ciò che può andare storto nel pacchetto ────────────────────────────────


def test_an_address_that_expired_is_asked_for_again():
    server = Exporter([_back(days=1)])
    wire = httpx.MockTransport(server)
    given = server.told
    server.told = lambda package: {**package, "parts": [
        {**part, "url": part["url"].replace("skt=", "skt=0")} for part in package["parts"]]}
    with pytest.raises(ProviderUnreachable, match="non vale più") as caught:
        _export(server, http_transport=wire)
    told = f"{caught.value} {caught.value.raw}"
    assert "sig" not in told and SIGNATURE[:12] not in told
    server.told = given
    assert len(_export(server, http_transport=wire)) == 1 and len(server.orders) == 1


def _changed(name, value):
    return lambda package: {**package, "parts": [{**part, name: value} for part in package["parts"]]}


@pytest.mark.parametrize(("damage", "said"), [
    ({"sent": lambda sealed: sealed[:-16]}, "non è intero"),
    ({"told": _changed("encryptedPartHash", "A" * 43 + "=")}, "non è intera"),
    ({"told": _changed("encryptedPartSize", 7)}, "non è intera"),
    ({"told": _changed("partHash", "A" * 43 + "=")}, "non è intera"),
    ({"files": lambda files: {}}, "elenco"),
    ({"files": lambda files: {**files, "_metadata.json": b"{"}}, "elenco"),
    ({"told": lambda package: {**package, "invoiceCount": 5}}, "5 fatture e ne elenca 1"),
    ({"told": lambda package: {**package, "parts": []}}, "non si apre"),
    ({"told": lambda package: {**package, "parts": [{}]}}, "forma attesa"),
])
def test_a_damaged_package_is_an_error_and_another_is_ordered(damage, said):
    server = Exporter([_back(days=1)], piece=10_000)
    healthy = {name: getattr(server, name) for name in damage}
    wire = httpx.MockTransport(server)
    vars(server).update(damage)
    with pytest.raises(ProviderError, match=said):
        _export(server, http_transport=wire)
    vars(server).update(healthy)
    assert len(_export(server, http_transport=wire)) == 1 and len(server.orders) == 2


def test_a_package_sealed_with_another_vector_does_not_open():
    server = Exporter([_back(days=1)])
    package = server._package
    other = base64.b64encode(b"0" * 16).decode()
    server._package = lambda order: package(
        {**order, "encryption": {**order["encryption"], "initializationVector": other}})
    with pytest.raises(ProviderError, match="non si decifra"):
        _export(server)


def test_a_missing_or_altered_file_is_downloaded_by_itself():
    server = Exporter([_back(days=3), _back(days=2), _back(days=1)])
    server.files = lambda files: {name: content + b" " if name == f"{_number(1)}.xml" else content
                                  for name, content in files.items() if name != f"{_number(0)}.xml"}
    page = _export(server)
    assert [bool(document.content) for document in page] == [False, False, True]
    assert ["manca" in page.documents[0].problem, "impronta" in page.documents[1].problem] == [True, True]
    found = asyncio.run(_all(_transport(server, use_exports=True).received()))
    assert [document.content for document in found] == [server.content] * 3
    assert not [document.problem for document in found if document.problem]
    assert [document.number for document in found] == ["FV/0", "FV/1", "FV/2"]
    assert server.singles == [_number(0), _number(1)]


@pytest.mark.parametrize("declared", [True, False])
def test_a_package_too_big_for_the_memory_is_not_opened(declared):
    server = Exporter([_back(days=1)])
    if not declared:
        server.told = lambda package: {**package, "size": 1}
    with pytest.raises(ProviderError, match="export_days"):
        _export(server, export_max_bytes=len(server.content) if not declared else 100)
    assert bool(server.taken) is not declared, "quello dichiarato grande non si scarica nemmeno"


def test_an_address_in_clear_is_not_followed():
    server = Exporter([_back(days=1)])
    server.told = lambda package: {**package, "parts": [
        {**part, "url": part["url"].replace("https://", "http://")} for part in package["parts"]]}
    with pytest.raises(ProviderConfigError, match="TLS"):
        _export(server)
    assert server.taken == []


def test_in_the_sandbox_the_storage_is_the_one_ksef_names():
    server = Exporter([_back(days=1)])
    transport = get_transport("ksef", TransportConfig(
        name="ksef", api_key=TOKEN, company_id="5260001246", environment="sandbox",
        extra={"http_transport": httpx.MockTransport(server), "poll_interval": 0}))
    page = asyncio.run(transport.export_received())
    assert page.documents[0].content == server.content and server.taken
    assert page.environment == page.documents[0].environment == "sandbox"
