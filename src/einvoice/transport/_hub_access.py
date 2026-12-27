"""L'accesso a un hub: le intestazioni di ogni richiesta e, dove serve, il token.

Quattro modi, scelti da ``extra["auth_scheme"]``: ``bearer``, ``apikey``,
``basic`` e ``oauth2``. L'ultimo è il *client credentials* di OAuth 2.0 (RFC
6749 §4.4): identificativo e segreto dell'applicazione si scambiano con un token
che dura da pochi minuti a un'ora, condiviso fra i trasporti del processo. Chi ha
un accesso simile ma suo (utente e password in JSON, il token in un altro campo)
si descrive con ``token_auth``, ``token_format`` e ``token_field``.
"""
from __future__ import annotations

import base64
import re
import time
from typing import TYPE_CHECKING, Any

from .._notice import notice
from ..errors import ProviderConfigError, ProviderError
from ._fields import read_path
from ._http import request_json
from ._tokens import AccessToken, TokenShelf
from .environment import Environment

if TYPE_CHECKING:
    from .base import Transport

__all__ = ["HubAccess", "one_of"]

_SCHEMES = ("bearer", "apikey", "basic", "oauth2")
#: Dove vanno identificativo e segreto: nel modulo, nell'intestazione, o solo
#: nei campi che ``token_fields`` dichiara.
_TOKEN_AUTH = ("body", "basic", "fields")
_TOKEN_FORMATS = ("form", "json")
_PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]*)\}", re.IGNORECASE)
#: Quanto dura un token quando la risposta non lo dice (è facoltativo, §5.1).
_USUAL_LIFETIME = 300.0


def one_of(extra: dict[str, Any], knob: str, allowed: tuple[str, ...], name: str, *,
           legacy: bool = False) -> str:
    """Una manopola che ammette solo alcune parole; la prima è quella di serie.
    ``legacy``: una parola sconosciuta vale quella, come nella 0.12."""
    value = str(extra.get(knob) or allowed[0]).lower()
    if value in allowed:
        return value
    wrong = f"{name}: extra[{knob!r}] {value!r} non previsto: {', '.join(allowed)}"
    if not legacy:
        raise ProviderConfigError(wrong)
    notice(f"{wrong}. Vale {allowed[0]!r}.")
    return allowed[0]


def _basic(user: str, password: str) -> str:
    return base64.b64encode(f"{user}:{password}".encode()).decode("ascii")


class HubAccess:
    """Le credenziali di un hub, richiesta per richiesta."""

    def __init__(self, hub: Transport, base: str):
        self._hub, self._extra = hub, hub.config.extra
        self._name, self._legacy = hub.config.name or hub.name, hub._gate.legacy
        self.scheme = self._chosen_scheme()
        self._own = {str(name): self.filled(str(value), "headers")
                     for name, value in (self._extra.get("headers") or {}).items()}
        self._client = (self._credential("client_id", "username"),
                        self._credential("client_secret", "password"))
        #: Il token si chiede da qui. ``False`` anche con ``oauth2`` se chi
        #: chiama ne ha già uno: lo passa come ``api_key``.
        self.signs_in = self.scheme == "oauth2" and all(self._client)
        self._require_credentials()
        if self.signs_in:
            self._prepare_sign_in(base)

    def _chosen_scheme(self) -> str:
        """Quello dichiarato. Altrimenti la chiave va come ``Bearer`` e, se ci
        sono solo utente e password, come ``Basic``."""
        config = self._hub.config
        usual = "basic" if config.username and not config.api_key else "bearer"
        return one_of({"auth_scheme": self._extra.get("auth_scheme") or usual}, "auth_scheme",
                      _SCHEMES, self._name, legacy=self._legacy)

    def _require_credentials(self) -> None:
        config = self._hub.config
        if config.api_key or self.signs_in or (self.scheme == "basic" and config.username):
            return
        if self.scheme == "oauth2":
            wanted = "'client_id' e 'client_secret'"
        elif config.username:
            wanted = f"'api_key': con auth_scheme {self.scheme!r} utente e password non bastano"
        else:
            wanted = "'api_key' oppure 'username' + 'password'"
        raise ProviderConfigError(f"{self._name}: serve {wanted}")

    # ── i valori della configurazione ──────────────────────────────────
    def _value(self, name: str) -> str:
        """Una credenziale per nome: un campo della configurazione o di ``extra``."""
        if name == "basic":
            user = self._value("username")
            return _basic(user, self._value("password")) if user else ""
        value = getattr(self._hub.config, name, None) if name in (
            "api_key", "username", "password", "company_id") else self._extra.get(name)
        if not value and self._hub._gate.environment is Environment.SIMULATOR:
            return "simulator"
        return str(value or "")

    def filled(self, value: Any, knob: str, **known: str) -> Any:
        """``value`` coi valori al posto dei segnaposto (``{company_id}``), a ogni
        livello. ``known`` sono quelli che la configurazione non ha.

        Con la forma della 0.12 ciò che ha scritto chi chiama viaggia com'è,
        graffe comprese."""
        preset = self._hub.preset
        as_written = self._legacy and (preset is None or preset.extra.get(knob) != self._extra.get(knob))
        if isinstance(value, dict):
            return {key: self.filled(child, knob, **known) for key, child in value.items()}
        if isinstance(value, list):
            return [self.filled(child, knob, **known) for child in value]
        if not isinstance(value, str):
            return value

        def found(name: re.Match[str]) -> str:
            text = known.get(name[1]) or self._value(name[1])
            if not text and not as_written:
                wanted = "username" if name[1] == "basic" else name[1]
                raise ProviderConfigError(f"{self._name}: extra[{knob!r}] vuole {wanted!r}, e nella "
                                          "configurazione non c'è")
            return text or name[0]
        return _PLACEHOLDER.sub(found, value)

    def _credential(self, name: str, usual: str) -> str:
        return str(self._extra.get(name) or getattr(self._hub.config, usual) or "")

    # ── le intestazioni ────────────────────────────────────────────────
    def headers(self, token: str) -> dict[str, str]:
        """Le intestazioni di una richiesta. Quelle dichiarate in ``extra`` valgono
        su tutte: chi scrive la sua ``Authorization`` manda quella."""
        if self.scheme == "apikey":
            auth = {str(self._extra.get("auth_header", "X-API-Key")): token}
        elif self.scheme == "basic":
            auth = {"Authorization": f"Basic {_basic(*self._basic_pair(token))}"}
        else:
            auth = {"Authorization": f"Bearer {token}"}
        kind = "application/xml" if self._extra.get("answer_format") == "xml" else "application/json"
        own = {name.lower() for name in self._own}
        return {**{name: value for name, value in {**auth, "Accept": kind}.items() if name.lower() not in own},
                **self._own}

    def _basic_pair(self, token: str) -> tuple[str, str]:
        """Utente e password di ``Basic``. Chi ha solo una chiave la vuole come
        nome utente: lì un utente scritto in più non prende il suo posto, se non
        con la forma della 0.12."""
        config, preset = self._hub.config, self._hub.preset
        if self._legacy and config.username:
            return config.username, config.password or ""
        listed = preset.credentials if preset is not None else ()
        if token and "api_key" in listed and "username" not in listed:
            return token, (config.password or "") if "password" in listed else ""
        return config.username or token, config.password or ""

    # ── OAuth 2.0, client credentials ──────────────────────────────────
    def _prepare_sign_in(self, base: str) -> None:
        extra, preset = self._extra, self._hub.preset
        path = str(extra.get("token_path") or "")
        if not path.startswith("/"):
            raise ProviderConfigError(f"{self._name}: con auth_scheme 'oauth2' serve extra['token_path'], "
                                      "il percorso che rilascia il token (comincia con /)")
        live, test = (preset.auth_url, preset.sandbox_auth_url) if preset else (None, None)
        sandboxed = self._hub._gate.environment is Environment.SANDBOX
        declared = extra.get("sandbox_auth_url") if sandboxed else None
        # Un accesso di prova su un host suo dice che anche quello vero ce l'ha:
        # se non è pubblicato non si indovina, e le credenziali non partono.
        live, test = live or (None if test else base), test or base
        if self._legacy:  # lì decide l'indirizzo dell'API, non l'interruttore
            testing = preset is not None and base == (preset.sandbox_url or "").rstrip("/")
            live, test = (test if testing else live), None
        host = self._hub.route(declared or extra.get("auth_url"), live=live, test=test,
                               field="auth_url", declared=bool(declared), simulated=test or base)
        if not host:
            raise ProviderConfigError(
                f"{self._name}: l'indirizzo di accesso in produzione non è pubblicato. Chiederlo al "
                "fornitore e passarlo in extra['auth_url'].")
        self._url = host.rstrip("/") + path
        self._token_auth = one_of(extra, "token_auth", _TOKEN_AUTH, self._name, legacy=self._legacy)
        self._token_format = one_of(extra, "token_format", _TOKEN_FORMATS, self._name, legacy=self._legacy)
        self._fields = {str(name): self.filled(str(value), "token_fields")
                        for name, value in (extra.get("token_fields") or {}).items()}
        self._shelf = TokenShelf(self._hub._gate.inner, self._url, *self._client,
                                 *sorted(self._fields.items()))

    async def token(self, *, rejected: str | None = None) -> str:
        """La credenziale delle richieste: quella fissa, o un token che vale.
        ``rejected`` è quello appena rifiutato: se ne chiede un altro."""
        if not self.signs_in:
            return self._hub.config.api_key or ""
        async with self._shelf.lock():
            token = self._shelf.token
            if token is None or not token.usable or token.value == rejected:
                token = self._shelf.token = await self._sign_in()
            return token.value

    async def _sign_in(self) -> AccessToken:
        fields, headers = dict(self._fields), {"Accept": "application/json"}
        client, secret = self._client
        if self._token_auth != "fields":
            fields.setdefault("grant_type", "client_credentials")
        if self._token_auth == "body":
            fields.update(client_id=client, client_secret=secret)
        elif self._token_auth == "basic":
            headers["Authorization"] = f"Basic {_basic(client, secret)}"
        asked = time.monotonic()
        url, sent = self._hub._gate.marked(self._url, {
            "headers": headers, "json" if self._token_format == "json" else "data": fields})
        answer = await request_json("POST", url, access=True, timeout=self._hub.config.timeout,
                                    wire=self._hub.wire, **sent)
        value = read_path(answer, str(self._extra.get("token_field") or "access_token"))
        if not value:
            raise ProviderError(f"{self._name}: l'accesso è riuscito e la risposta non porta un token",
                                raw={k: v for k, v in answer.items() if "token" not in k.lower()})
        try:
            lifetime = float(answer.get("expires_in") or _USUAL_LIFETIME)
        except (TypeError, ValueError):
            lifetime = _USUAL_LIFETIME
        # Un token di cinque minuti non può perderne uno di margine.
        return AccessToken(str(value), asked + lifetime - min(60.0, lifetime / 10))
