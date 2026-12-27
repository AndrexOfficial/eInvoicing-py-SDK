"""Quando due indirizzi sono lo stesso posto.

Serve a dire se una prova finirebbe in produzione, quindi legge un indirizzo
in un modo solo e rifiuta quelli che due lettori capirebbero diversamente:
``https://demo.example\\@ws.example/`` è un host per una libreria e un altro per
la successiva.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from urllib.parse import unquote, urlsplit

__all__ = ["SIMULATOR_DOMAIN", "Address", "is_loopback", "shown_address", "simulator_address", "without_login"]

#: Un dominio che non esiste per definizione (RFC 6761, ``.invalid``).
SIMULATOR_DOMAIN = "simulator.invalid"

_LABEL = r"[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?"
_HOST = re.compile(rf"^{_LABEL}(?:\.{_LABEL})*$")
_IPV6 = re.compile(r"^[0-9a-f:.]+$")
_DEFAULT_PORT = {"https": 443, "http": 80}
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})
#: Ciò che in un indirizzo sta prima di una «@»: il nome utente e la password, o una casella di posta.
_LOGIN = re.compile(r"[^/\\\s]*@")


@dataclass(frozen=True)
class Address:
    """Schema, host, porta e percorso, in una forma sola."""

    scheme: str
    host: str
    port: int
    path: str

    @classmethod
    def parse(cls, url: str) -> Address:
        """L'indirizzo di ``url``.

        :raises ValueError: non è un indirizzo ``http(s)`` scritto in modo che
            si legga in un modo solo.
        """
        text = str(url)
        head = text.split("?", 1)[0].split("#", 1)[0]
        if any(ord(ch) <= 32 or ord(ch) == 127 for ch in head) or "\\" in head:
            raise ValueError("spazi, caratteri di controllo o barre rovesciate")
        parts = urlsplit(text)
        scheme = parts.scheme.lower()
        if scheme not in _DEFAULT_PORT:
            raise ValueError(f"schema {parts.scheme or '?'!r}")
        if "@" in parts.netloc:
            raise ValueError("credenziali o «@» nell'host")
        host = (parts.hostname or "").rstrip(".").lower()
        if not (_HOST.match(host) or (":" in host and _IPV6.match(host))):
            raise ValueError(f"host {parts.hostname or ''!r}")
        port = parts.port if parts.port is not None else _DEFAULT_PORT[scheme]
        return cls(scheme, host, port, cls._path(parts.path))

    @staticmethod
    def _path(raw: str) -> str:
        # «%2e%2e», «..%2f» e «..;» diventano «..» sul server: si guarda la
        # forma decodificata (due volte, per chi codifica due volte) e senza
        # i parametri del segmento. Anche «.» sparisce, e «/./v1» è «/v1».
        decoded = unquote(unquote(raw))
        if any(part.split(";", 1)[0].strip() in (".", "..") for part in re.split(r"[/\\]", decoded)):
            raise ValueError("«.» o «..» nel percorso")
        return re.sub(r"/+", "/", raw).rstrip("/")

    @property
    def origin(self) -> tuple[str, str, int]:
        return self.scheme, self.host, self.port

    def contains(self, other: Address) -> bool:
        """``other`` è questo indirizzo o sta sotto di lui."""
        return self.origin == other.origin and (
            other.path == self.path or other.path.startswith(self.path + "/"))

    def overlaps(self, other: Address) -> bool:
        """Uno dei due sta sotto l'altro. Serve a rifiutare, quindi legge il
        percorso come il server più tollerante: senza distinguere le maiuscole
        e con le lettere scritte in codice (``%41``) al loro posto."""
        mine, theirs = self._loose(), other._loose()
        return mine.contains(theirs) or theirs.contains(mine)

    def _loose(self) -> Address:
        return replace(self, path=unquote(unquote(self.path)).lower())

    def __str__(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        port = "" if self.port == _DEFAULT_PORT[self.scheme] else f":{self.port}"
        return f"{self.scheme}://{host}{port}{self.path}"


def without_login(text: str) -> str:
    """``https://utente:password@host`` diventa ``https://…@host``, dovunque sia nel testo."""
    return _LOGIN.sub("…@", text)


def shown_address(url: object) -> str:
    """``url`` come si mostra in un errore: senza la password che qualcuno ci ha scritto dentro, e
    senza i parametri, che possono portare una partita IVA, il nome di un file, il numero di una
    fattura."""
    return without_login(str(url or "").partition("?")[0])


def is_loopback(url: str) -> bool:
    """L'indirizzo resta su questa macchina."""
    try:
        return Address.parse(url).host in _LOOPBACK
    except ValueError:
        return False


def simulator_address(url: str) -> str:
    """``url`` con l'host sotto :data:`SIMULATOR_DOMAIN`, stesso percorso."""
    parts = urlsplit(str(url))
    host = (parts.hostname or "host").rstrip(".").lower()
    if host.endswith("." + SIMULATOR_DOMAIN):
        return str(url)
    safe = re.sub(r"[^a-z0-9.-]", "-", host).strip("-.") or "host"
    return f"https://{safe}.{SIMULATOR_DOMAIN}{parts.path}"
