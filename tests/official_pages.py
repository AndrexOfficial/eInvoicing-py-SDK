"""Da quale sito viene una pagina citata da un preset.

Un fatto vale se lo dice chi eroga il servizio: le prove dei preset confrontano
ogni pagina con i siti del fornitore o dell'autorità, e ogni data con il giorno
della lettura.
"""
from __future__ import annotations

import dataclasses
import re
from collections.abc import Iterable, Iterator
from urllib.parse import urlsplit

from einvoice.transport.presets.facts import Fact
from einvoice.transport.presets.model import ProviderPreset

#: Una copia d'archivio vale per il sito che ha copiato.
_ARCHIVED = re.compile(r"https://web\.archive\.org/web/\d{14}/(https://.+)")
#: Siti che ospitano le pagine di molti: conta anche l'inizio del percorso.
_SHARED = {"github.com": 1, "gitlab.com": 1, "app.swaggerhub.com": 2}
_PAGES = ("docs_url", "sandbox_source", "sandbox_signup_url", "webhook_docs_url", "service_status_url",
          "document_states_url")


def publisher(url: str) -> str:
    """Chi pubblica una pagina: l'host, e l'account dove l'host è di tutti."""
    copied = _ARCHIVED.fullmatch(url)
    parts = urlsplit(copied[1] if copied else url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError(f"serve una pagina https: {url!r}")
    return "/".join([parts.hostname, *parts.path.split("/")[1:_SHARED.get(parts.hostname, 0) + 1]])


def is_official(url: str, sites: Iterable[str]) -> bool:
    """La pagina sta su uno dei ``sites``, o su un loro sottodominio."""
    found = publisher(url)
    return any(found == site or found.endswith("." + site) for site in sites)


def facts(preset: ProviderPreset) -> Iterator[tuple[str, Fact]]:
    """I fatti di un preset, col campo che li tiene."""
    for field in dataclasses.fields(preset):
        value = getattr(preset, field.name)
        for fact in value if isinstance(value, tuple) else (value,):
            if isinstance(fact, Fact):
                yield field.name, fact


def cited(preset: ProviderPreset) -> Iterator[tuple[str, str]]:
    """Ogni pagina che un preset cita, col campo che la cita."""
    for name in _PAGES:
        if url := getattr(preset, name):
            yield name, url
    for name, fact in facts(preset):
        yield name, fact.source
