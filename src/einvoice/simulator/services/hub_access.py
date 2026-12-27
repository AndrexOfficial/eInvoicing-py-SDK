"""Chi può entrare in un hub simulato, e come si ottiene un token.

I quattro modi dell'adattatore (``extra["auth_scheme"]``): ``bearer``,
``apikey``, ``basic`` e ``oauth2``; quando il preset non lo dice, la chiave in
``Bearer`` o utente e password in ``Basic``. L'ultimo è il *client credentials* di OAuth
2.0 (RFC 6749 §4.4), con le varianti che il preset descrive (``token_auth``,
``token_format``, ``token_field``, ``token_fields``). La risposta e gli errori
hanno la forma dell'RFC (§5.1 e §5.2), salvo il nome del campo del token.
"""
from __future__ import annotations

import base64
import binascii
import re
from typing import TYPE_CHECKING, Any

from ..ids import TEXT_MARK
from ..model import SimRequest, SimResponse, json_response
from .fields import Route, put, take

if TYPE_CHECKING:
    from .base import Service

__all__ = ["HubAccess"]

_TOKEN = "access"
_TOKEN_SECONDS = 3600
_PLACEHOLDER = re.compile(r"\{([A-Za-z][A-Za-z0-9_]*)\}")
_FORM, _JSON = "application/x-www-form-urlencoded", "application/json"
#: Stato HTTP → errore dell'RFC.
_ERRORS = {401: "invalid_client", 403: "unauthorized_client"}


def _basic(request: SimRequest) -> tuple[str, str] | None:
    """Utente e password di ``Authorization: Basic``."""
    scheme, value = request.credentials()
    try:
        user, _, password = base64.b64decode(value, validate=True).decode().partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return None
    return (user, password) if scheme == "basic" else None


class HubAccess:
    """Le credenziali che un hub accetta."""

    def __init__(self, service: Service) -> None:
        self._service = service
        self._extra = service.settings.extra
        self._declared = service.settings.credentials
        self.scheme = str(self._extra.get("auth_scheme") or self._usual_scheme()).lower()
        path = str(self._extra.get("token_path") or "")
        self._sign_in = Route(path) if self.scheme == "oauth2" and path else None
        #: Un token è stato rifiutato: il prossimo accesso è un rinnovo.
        self.expired = False

    def _usual_scheme(self) -> str:
        """Il preset non dice quale: la chiave va in ``Bearer``, utente e password
        in ``Basic``. Senza credenziali dichiarate vanno bene tutti e due."""
        if "api_key" in self._declared:
            return "bearer"
        return "basic" if "username" in self._declared else "any"

    def operation(self, request: SimRequest) -> str | None:
        """``auth`` per il primo accesso, ``refresh`` per quello dopo un 401."""
        if request.method != "POST" or self._sign_in is None or self._sign_in.match(request) is None:
            return None
        return "refresh" if self.expired else "auth"

    # ── ogni richiesta ────────────────────────────────────────────────
    def allows(self, request: SimRequest) -> bool:
        accepts = self._service.accepts
        for name, value in (self._extra.get("headers") or {}).items():
            if str(name).lower() == "authorization":  # il preset ne scrive una sua
                return self.matches(str(value), request.header("Authorization"))
        if self.scheme == "apikey":
            return accepts("api_key", request.header(str(self._extra.get("auth_header", "X-API-Key"))))
        scheme, value = request.credentials()
        if self.scheme == "basic" or (self.scheme == "any" and scheme == "basic"):
            return self._allows_basic(request)
        if self.scheme == "oauth2" and value.startswith(TEXT_MARK):
            return scheme == "bearer" and self._service.token_is_valid(value, _TOKEN)
        # Con ``oauth2`` arriva qui chi un token lo ha già, avuto altrove.
        return scheme == "bearer" and accepts("api_key", value)

    def _allows_basic(self, request: SimRequest) -> bool:
        user, password = _basic(request) or ("", "")
        if not password and "api_key" in self._declared:
            # Chi ha solo una chiave la manda come nome utente, con la password vuota.
            return self._service.accepts("api_key", user)
        return (self._service.accepts("username", user)
                and password == str(self._declared.get("password", password)))

    def missing_header(self, request: SimRequest) -> str:
        """Le intestazioni che il preset dichiara, se una non arriva o è un'altra."""
        for name, value in (self._extra.get("headers") or {}).items():
            if not self.matches(str(value), request.header(str(name))):
                return f"manca l'intestazione «{name}», o non è quella dichiarata"
        return ""

    def _known(self, name: str) -> str | None:
        """Una credenziale dichiarata, o ``None`` se una qualunque va bene."""
        if name == "basic":
            user, password = self._known("username"), self._known("password")
            if user is None or password is None:
                return None
            return base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
        value = self._declared.get(name)
        return None if value is None else str(value)

    def matches(self, template: str, given: str) -> bool:
        """``given`` è ``template`` coi segnaposto (``{company_id}``) riempiti."""
        def filled(found: re.Match[str]) -> str:
            known = self._known(found[1])
            return ".+" if known is None else re.escape(known)

        pieces, last = [], 0
        for found in _PLACEHOLDER.finditer(template):
            pieces += [re.escape(template[last:found.start()]), filled(found)]
            last = found.end()
        return re.fullmatch("".join(pieces) + re.escape(template[last:]), given, re.DOTALL) is not None

    # ── l'accesso ─────────────────────────────────────────────────────
    def sign_in(self, request: SimRequest) -> SimResponse:
        """Il token in cambio di identificativo e segreto."""
        extra = self._extra
        as_json = str(extra.get("token_format") or "form").lower() == "json"
        wanted = _JSON if as_json else _FORM
        if not request.header("Content-Type").lower().startswith(wanted):
            return self.refused("invalid_request", f"serve Content-Type: {wanted}")
        fields: dict[str, Any] = request.json_object() if as_json else dict(request.form())
        for name, value in (extra.get("token_fields") or {}).items():
            if not self.matches(str(value), str(take(fields, str(name)) or "")):
                return self.refused("invalid_request", f"il campo «{name}» manca, o non è quello dichiarato")
        how = str(extra.get("token_auth") or "body").lower()
        if how != "fields":
            if fields.get("grant_type") != "client_credentials":
                return self.refused("unsupported_grant_type", "serve grant_type=client_credentials")
            sent = _basic(request) if how == "basic" else (
                str(fields.get("client_id") or ""), str(fields.get("client_secret") or ""))
            if not self._is_client(sent or ("", "")):
                return self.refused("invalid_client", "applicazione sconosciuta, o segreto sbagliato", 401)
        self.expired = False
        answer: dict[str, Any] = {"token_type": "Bearer", "expires_in": _TOKEN_SECONDS}
        put(answer, str(extra.get("token_field") or "access_token"),
            self._service.issue_token(_TOKEN, _TOKEN_SECONDS))
        return json_response(answer).with_headers(Cache_Control="no-store")

    def _is_client(self, sent: tuple[str, str]) -> bool:
        """Identificativo e segreto hanno due nomi: quelli di OAuth e i nostri."""
        names = (("client_id", "username"), ("client_secret", "password"))
        return all(self._service.accepts(own if own in self._declared else usual, value)
                   for (own, usual), value in zip(names, sent, strict=True))

    @staticmethod
    def refused(error: str, message: str, status: int = 400) -> SimResponse:
        """Un errore dell'accesso, nella forma dell'RFC 6749 §5.2."""
        return json_response({"error": error, "error_description": message}, status)

    def error(self, status: int, message: str) -> SimResponse:
        """Un guasto messo in scena sull'accesso."""
        return self.refused(_ERRORS.get(status, "temporarily_unavailable"), message, status)
