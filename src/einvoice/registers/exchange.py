"""Una richiesta da portare al registratore, e la risposta che ne torna.

Il server di un gestionale sta altrove e il registratore sta nella rete del negozio:
fra i due c'è sempre qualcuno che porta. È il server stesso quando è nella stessa rete,
un piccolo programma sul computer della cassa, oppure la pagina aperta nel browser. Chi
porta non deve sapere niente di Epson, RCH o Custom: riceve un :class:`RegisterRequest`,
lo consegna com'è, e riporta un :class:`RegisterAnswer`.

La differenza che conta è fra una richiesta **mai partita** e una **partita senza
risposta**: nel primo caso si può ripetere, nel secondo lo scontrino può essere uscito.
:func:`carry` la decide una volta per tutte.
"""
from __future__ import annotations

import base64
from collections.abc import Generator, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any

from .._fields import Fields, optional_member

__all__ = ["Failure", "RegisterAnswer", "RegisterRequest", "carry"]

#: Oltre, la risposta non è di un registratore: la più lunga documentata è una lista di
#: righe di giornale di qualche decina di kilobyte.
MAX_ANSWER = 512 * 1024


@dataclass(frozen=True)
class RegisterRequest:
    """Una richiesta HTTP al servizio web del registratore, già scritta."""

    path: str
    body: str
    headers: Mapping[str, str] = field(default_factory=dict)
    #: Quanti secondi aspettare la risposta. Una chiusura parla con l'Agenzia prima di
    #: rispondere e ne vuole più di sessanta.
    timeout: float = 20.0
    #: Quanti secondi lasciar passare prima di mandarla: il registratore stava stampando.
    pause: float = 0.0
    #: ``True`` se può cambiare qualcosa sul registratore: senza risposta l'esito è incerto.
    acts: bool = False
    #: Che cosa sta facendo, in una parola, per chi mostra l'avanzamento.
    step: str = ""
    method: str = "POST"
    #: ``True`` se nel corpo c'è una password: si porta, ma non si scrive da nessuna parte.
    secret: bool = False

    def after(self, pause: float) -> RegisterRequest:
        """La stessa richiesta, da mandare dopo ``pause`` secondi."""
        return replace(self, pause=pause)

    def to_dict(self) -> dict[str, Any]:
        return {"method": self.method, "path": self.path, "headers": dict(self.headers),
                "body": self.body, "timeout": self.timeout, "pause": self.pause,
                "acts": self.acts, "step": self.step, "secret": self.secret}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RegisterRequest:
        read = Fields(data, "richiesta", root=True)
        headers = data.get("headers") or {}
        return cls(path=read.required_text("path"), body=read.text("body") or "",
                   headers={str(k): str(v) for k, v in dict(headers).items()},
                   timeout=float(read.amount("timeout") or 20), pause=float(read.amount("pause") or 0),
                   acts=read.flag("acts"), step=read.text("step") or "",
                   method=read.text("method") or "POST", secret=read.flag("secret"))


class Failure(str, Enum):
    """Perché non c'è una risposta."""

    #: La richiesta non è mai arrivata al registratore: ripeterla è sicuro.
    NOT_SENT = "not_sent"
    #: È partita, e la risposta non è tornata: il documento può essere uscito.
    LOST = "lost"


@dataclass(frozen=True)
class RegisterAnswer:
    """Ciò che è tornato indietro: uno stato HTTP con il suo corpo, o il perché di niente."""

    status: int | None = None
    body: str = ""
    failure: Failure | None = None
    #: Una nota tecnica di chi portava («ConnectTimeout»). Non la legge nessuna regola.
    detail: str = ""

    def __post_init__(self) -> None:
        failure = optional_member(Failure, self.failure, "Esito della consegna")
        if self.status is None and failure is None:
            failure = Failure.LOST          # nel dubbio, l'ipotesi che non fa ristampare
        object.__setattr__(self, "failure", None if self.status is not None else failure)

    @property
    def arrived(self) -> bool:
        return self.status is not None

    @classmethod
    def not_sent(cls, detail: str = "") -> RegisterAnswer:
        return cls(failure=Failure.NOT_SENT, detail=detail)

    @classmethod
    def lost(cls, detail: str = "") -> RegisterAnswer:
        return cls(failure=Failure.LOST, detail=detail)

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status, "body": self.body, "detail": self.detail,
                "failure": self.failure.value if self.failure else None}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RegisterAnswer:
        """Una risposta scritta da chi portava, che può essere una pagina web: ogni campo
        si legge per tipo, e un corpo smisurato si taglia."""
        read = Fields(data, "risposta", root=True)
        return cls(status=read.whole("status"), body=(read.text("body") or "")[:MAX_ANSWER],
                   failure=optional_member(Failure, read.text("failure"), "failure"),
                   detail=(read.text("detail") or "")[:200])


def basic_authorization(user: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def _digest(user: str, password: str) -> Any:
    """Il digest di ``httpx``, che di suo solleva se non capisce la sfida. Qui ci si ferma al
    401: è una risposta, e il registratore non ha eseguito niente."""
    import httpx

    class Digest(httpx.DigestAuth):
        def auth_flow(self, request: Any) -> Generator[Any, Any, None]:
            flow = super().auth_flow(request)
            refused = yield next(flow)
            try:
                again = flow.send(refused)
            except (StopIteration, ValueError, KeyError, NotImplementedError, httpx.ProtocolError):
                return
            yield again

    return Digest(user, password)


async def carry(request: RegisterRequest, base_url: str, *, client: Any,
                auth: Any = None) -> RegisterAnswer:
    """Porta una richiesta al registratore con un ``httpx.AsyncClient``.

    Per chi sta nella stessa rete: il server del negozio, o il programma sul computer
    della cassa. ``base_url`` è l'indirizzo del registratore (``http://192.168.1.40``);
    ``auth`` è la coppia utente e password delle pagine web dell'apparecchio, o ciò che
    httpx accetta al suo posto.

    Non solleva: chi porta non decide, racconta. La pausa della richiesta la rispetta chi
    chiama, che sa come si aspetta da lui.
    """
    import httpx

    access = _digest(*auth) if isinstance(auth, (tuple, list)) and all(auth) else auth or None

    async def send(**more: Any) -> Any:
        return await client.request(
            request.method, base_url.rstrip("/") + request.path,
            content=request.body.encode("utf-8"), headers=dict(request.headers),
            timeout=httpx.Timeout(request.timeout, connect=min(8.0, request.timeout)),
            follow_redirects=False, **more)

    try:
        reply = await send(**({} if access is None else {"auth": access}))
        asks = reply.headers.get("www-authenticate", "").lower()
        if reply.status_code == 401 and asks.startswith("basic") and access is not auth:
            reply = await send(auth=httpx.BasicAuth(*auth))    # con un 401 non ha eseguito niente
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout,
            httpx.UnsupportedProtocol, httpx.InvalidURL) as exc:
        return RegisterAnswer.not_sent(type(exc).__name__)
    except httpx.HTTPError as exc:
        return RegisterAnswer.lost(type(exc).__name__)
    return RegisterAnswer(status=reply.status_code, body=reply.text[:MAX_ANSWER])
