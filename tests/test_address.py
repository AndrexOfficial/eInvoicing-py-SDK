"""Quando due indirizzi sono lo stesso posto: la base dei controlli sugli ambienti."""
import pytest

from einvoice.transport._address import SIMULATOR_DOMAIN, Address, is_loopback, simulator_address

BASE = Address.parse("https://api.example/v1")


@pytest.mark.parametrize("url", [
    "https://API.Example/v1", "https://api.example/v1/", "https://api.example:443/v1", "https://api.example./v1",
    "https://api.example//v1", "https://api.example/v1?chiave=1#fondo",
])
def test_the_same_place_written_in_another_way(url):
    assert Address.parse(url) == BASE


@pytest.mark.parametrize("url, inside", [
    ("https://api.example/v1/fatture", True),
    ("https://api.example/v10/fatture", False),       # comincia uguale, è un altro percorso
    ("https://api.example/", False),
    ("https://api.example:8443/v1/x", False),
    ("http://api.example/v1/x", False),
    ("https://api.example.altrove.example/v1/x", False),
    ("https://xapi.example/v1/x", False),
])
def test_what_is_under_an_address(url, inside):
    other = Address.parse(url)
    assert BASE.contains(other) is inside
    assert BASE.overlaps(other) is (inside or other.contains(BASE))


@pytest.mark.parametrize("url", [
    "https://test.example@api.example/v1",            # l'host è quello dopo la chiocciola
    "https://test.example:x@api.example/v1",
    "https://test.example\\@api.example/v1",          # due lettori, due host
    "https://api.example\\.test.example/", "https://api.example/v1\\fatture",
    "https://api.example/v1\nHost: altrove", "https://api .example/", "https://api.example/\x7f",
    "https://àpi.example/", "https://", "https:///v1", "//api.example/v1", "api.example/v1",
    "ftp://api.example/", "file:///etc/hosts", "https://api.example:99999/", "https://-api.example/",
])
def test_an_address_two_readers_could_read_differently_is_refused(url):
    with pytest.raises(ValueError):
        Address.parse(url)


@pytest.mark.parametrize("path", [
    "/../x", "/a/../../x", "/%2e%2e/x", "/..%2fx", "/%252e%252e/x", "/..;v=1/x", "/a\\..\\x".replace("\\", "%5c"),
])
def test_a_path_that_climbs_is_refused_however_it_is_written(path):
    with pytest.raises(ValueError, match="percorso"):
        Address.parse("https://api.example" + path)


@pytest.mark.parametrize("path", ["/a..b", "/...", "/fattura..xml", "/.well-known/x"])
def test_dots_that_do_not_climb_are_a_name(path):
    assert Address.parse("https://api.example" + path).path == path


def test_an_ip_address_is_read_too():
    assert str(Address.parse("http://[::1]:8080/x")) == "http://[::1]:8080/x"
    assert is_loopback("http://127.0.0.1:8080") and is_loopback("http://localhost") and is_loopback("http://[::1]/")
    assert not is_loopback("http://127.0.0.1.altrove.example") and not is_loopback("non un indirizzo")


@pytest.mark.parametrize("url, moved", [
    ("https://ws.fornitore.example/auth/signin", "https://ws.fornitore.example.simulator.invalid/auth/signin"),
    ("http://WS.Fornitore.example:8443/x", "https://ws.fornitore.example.simulator.invalid/x"),
    ("https://ws.example.simulator.invalid/x", "https://ws.example.simulator.invalid/x"),
    ("https://nome con spazi/x", "https://nome-con-spazi.simulator.invalid/x"),
])
def test_the_address_of_the_simulator_does_not_exist(url, moved):
    assert simulator_address(url) == moved
    assert Address.parse(moved).host.endswith("." + SIMULATOR_DOMAIN)
