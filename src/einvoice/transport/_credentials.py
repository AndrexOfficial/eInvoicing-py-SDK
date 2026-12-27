"""La parte del cancello che guarda la credenziale e il parametro di prova.

Serve ai fornitori con un indirizzo solo per la prova e per la produzione: lì
l'indirizzo non dice niente, e decide ciò che la richiesta porta con sé. Che
aspetto ha una credenziale di prova lo dice il preset (``sandbox_credential``).
"""
from __future__ import annotations

import base64
import contextlib
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode, urlsplit

from ..errors import ProviderConfigError, SandboxUnavailable
from ._fields import merged, read_path, write_path
from ._refusals import cited, unavailable
from .environment import Environment

if TYPE_CHECKING:
    from .base import TransportConfig
    from .presets.model import ProviderPreset

__all__ = ["CredentialRules"]


def _credential_parts(value: object) -> list[str]:
    """Ciò che un'intestazione porta di segreto: di ``Basic`` utente e password,
    altrimenti il valore senza la parola che lo precede (``Bearer``)."""
    scheme, _, rest = str(value or "").strip().partition(" ")
    if scheme.lower() == "basic":
        with contextlib.suppress(ValueError):
            return base64.b64decode(rest, validate=True).decode("utf-8", "replace").split(":", 1)
    return [rest.strip() or scheme]


def _carries(place: object, mark: Any) -> bool:
    """``place`` ha il parametro col suo valore di prova. Un booleano dev'essere
    proprio quello: scritto come testo il fornitore può non leggerlo."""
    if not isinstance(place, dict):
        return False
    found = read_path(place, mark.parameter)
    if found is None:  # le intestazioni non distinguono le maiuscole
        found = {str(k).lower(): v for k, v in place.items()}.get(mark.parameter.lower())
    return found is mark.value if isinstance(mark.value, bool) else str(found) == mark.value


def _confirm(preset: ProviderPreset) -> str:
    """Perché serve una dichiarazione di chi chiama, e quale."""
    mark = preset.sandbox_credential
    if mark is not None:
        return (f"in prova il documento non viene consegnato ({mark.parameter}, {mark.source}), ma resta "
                "nell'account. Se è un account di prova, dichiararlo con confirm_test_credentials=True.")
    return ("usa lo stesso indirizzo per la prova e per la produzione: decide la credenziale"
            f"{cited(preset)}. La documentazione non dice come riconoscerne una di prova: se queste lo sono, "
            "dichiararlo con confirm_test_credentials=True.")


class CredentialRules:
    """I controlli sulla credenziale, per :class:`~._gate.Gate`."""

    preset: ProviderPreset | None
    config: TransportConfig
    environment: Environment
    legacy: bool
    name: str
    _declared: str | None

    def _label(self) -> str:
        return self.preset.name if self.preset is not None else self.name

    @property
    def _by_credential(self) -> bool:
        """Stesso indirizzo per prova e produzione: decide la credenziale."""
        return (self.preset is not None and self.preset.sandbox_status == "credentials"
                and not self._declared)

    def _credential_value(self, key: str) -> str:
        config = self.config
        value = getattr(config, key, None) if key != "extra" else None
        return str(value or config.extra.get(key) or "")

    def credential_environment(self) -> Environment | None:
        """L'ambiente che la credenziale sceglie, dove decide lei. ``None`` se non
        si riconosce da come è scritta."""
        mark = self.preset.sandbox_credential if self.preset is not None else None
        if mark is None:
            return None
        value = self._credential_value(mark.credential) if mark.credential else ""
        if mark.prefix and value.startswith(mark.prefix):
            return Environment.SANDBOX
        # Una chiave senza il segno della prova, e una prova che si chiede con un
        # parametro che nessuno ha messo: il documento è vero.
        return Environment.PRODUCTION if mark.prefix or mark.parameter else None

    # ── quella della configurazione ────────────────────────────────────

    def check_credentials(self) -> None:
        """La credenziale è dell'ambiente chiesto, per quanto la
        documentazione permette di dirlo."""
        if self.legacy:
            return
        if self.environment is Environment.PRODUCTION:
            self._refuse_test_credentials()
        elif self.environment is Environment.SANDBOX:
            self._refuse_live_credentials()
            if self._by_credential:
                self._require_test_credentials()

    def _refuse_test_credentials(self) -> None:
        if self.config.confirm_test_credentials:
            raise ProviderConfigError(
                f"{self._label()}: environment='production' con confirm_test_credentials=True: le "
                "credenziali sono dichiarate di prova.")
        mark = self.preset.sandbox_credential if self.preset is not None else None
        if mark is not None and mark.prefix and (
                self._credential_value(mark.credential).startswith(mark.prefix)):
            raise ProviderConfigError(
                f"{self._label()}: {mark.credential} è una credenziale di prova (comincia per "
                f"{mark.prefix!r}) e l'ambiente chiesto è la produzione: il documento non "
                "sarebbe vero.")

    def _refuse_live_credentials(self) -> None:
        """Una chiave che si riconosce come vera non serve a nessuna prova,
        nemmeno a un indirizzo dichiarato: potrebbe essere l'altro nome della
        produzione."""
        mark = self.preset.sandbox_credential if self.preset is not None else None
        if mark is None or not mark.live_prefix or (
                not self._credential_value(mark.credential).startswith(mark.live_prefix)):
            return
        raise SandboxUnavailable(
            f"{self._label()}: {mark.credential} è una credenziale vera (comincia per {mark.live_prefix!r}, "
            f"{mark.source}): in prova non si usa, quindi il trasporto non parte."
            f"{f' Quelle di prova cominciano per {mark.prefix!r}.' if mark.prefix else ''}",
            provider=self.name, sandbox_status="credentials", source=mark.source)

    def _require_test_credentials(self) -> None:
        preset = self.preset
        assert preset is not None  # _by_credential
        mark = preset.sandbox_credential
        if mark is None or mark.confirm:
            if self.config.confirm_test_credentials:
                return
            raise unavailable(preset.name, preset, _confirm(preset), declare=False)
        value = self._credential_value(mark.credential)
        if mark.prefix and value and not value.startswith(mark.prefix):
            raise SandboxUnavailable(
                f"{preset.name}: in prova {mark.credential} comincia per {mark.prefix!r} "
                f"({mark.source}, letta il {mark.verified_on}). Quella passata non lo è: il "
                "documento sarebbe vero, quindi il trasporto non parte.",
                provider=preset.key, sandbox_status=preset.sandbox_status, source=mark.source)

    # ── quella della richiesta che parte ───────────────────────────────

    def check_key(self, headers: Any) -> None:
        """La credenziale che parte è dell'ambiente chiesto. Quella della
        configurazione è già controllata: un'intestazione di ``extra`` o un nome
        utente possono portarne un'altra."""
        mark = self.preset.sandbox_credential if self.preset is not None else None
        if self.legacy or mark is None or not mark.prefix or mark.credential != "api_key" or (
                not isinstance(headers, dict)):
            return
        proving = self.environment is Environment.SANDBOX
        signing = {"authorization", str(self.config.extra.get("auth_header") or "X-API-Key").lower()}
        for name, value in headers.items():
            parts = _credential_parts(value)
            test = any(part.startswith(mark.prefix) for part in parts)
            live = bool(mark.live_prefix) and any(part.startswith(mark.live_prefix) for part in parts)
            if self.environment is Environment.PRODUCTION and test:
                raise ProviderConfigError(
                    f"{self._label()}: la richiesta porta in {name} una credenziale di prova (comincia per "
                    f"{mark.prefix!r}) e l'ambiente chiesto è la produzione: non è partita.")
            if proving and (live or (self._by_credential and str(name).lower() in signing and not test)):
                raise SandboxUnavailable(
                    f"{self._label()}: in prova la credenziale comincia per {mark.prefix!r} ({mark.source}), e "
                    f"quella che la richiesta porta in {name} no: il documento sarebbe vero, quindi non è "
                    "partita.", provider=self.name, sandbox_status="credentials", source=mark.source)

    def check_parameter(self, method: str, url: str, headers: Any, params: Any, body: Any) -> None:
        """Il parametro che sceglie la prova è nella richiesta che parte."""
        mark = self._parameter_for(url)
        if mark is None or (mark.place == "body" and method.upper() in ("GET", "HEAD")):
            return
        place = {"header": headers, "query": params, "body": body}[mark.place]
        if not _carries(place, mark):
            raise SandboxUnavailable(
                f"{self._label()}: la prova si sceglie con {mark.parameter}={mark.value!r} "
                f"({mark.source}) e la richiesta non lo porta: non è partita.",
                provider=self.name, sandbox_status="credentials", source=mark.source)

    # ── il parametro di prova ──────────────────────────────────────────

    @property
    def sandbox_parameter(self) -> Any:
        """Il parametro da aggiungere a ogni richiesta di prova, o ``None``."""
        if self.environment is not Environment.SANDBOX or self.legacy or not self._by_credential:
            return None
        mark = self.preset.sandbox_credential if self.preset is not None else None
        return mark if mark is not None and mark.parameter else None

    def _parameter_for(self, url: str) -> Any:
        """:attr:`sandbox_parameter`, se questa richiesta lo vuole."""
        mark = self.sandbox_parameter
        if mark is None or not urlsplit(url).path.rstrip("/").endswith(mark.request):
            return None
        return mark

    def marked(self, url: str, sent: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Indirizzo e argomenti di una richiesta, col parametro che sceglie la
        prova dove il fornitore lo vuole."""
        mark = self._parameter_for(url)
        if mark is None:
            return url, sent
        pair = {mark.parameter: mark.value}
        if mark.place == "header":
            return url, {**sent, "headers": {**(sent.get("headers") or {}), **pair}}
        if mark.place == "query":
            return f"{url}{'&' if '?' in url else '?'}{urlencode(pair)}", sent
        for body in ("json", "data"):
            if isinstance(sent.get(body), dict):
                nested: dict[str, Any] = {}
                write_path(nested, mark.parameter, mark.value)
                return url, {**sent, body: merged(sent[body], nested)}
        return url, sent  # il corpo è il file: check_parameter ferma la richiesta
