"""Transport adapter layer.

A transport delivers a :class:`~einvoice.formats.base.RenderedDocument` over a
channel — SdI (via intermediary/provider), a PEPPOL Access Point, a portal API,
or a plain file export — and normalizes outcomes (esiti) into
:class:`~einvoice.lifecycle.Notification`. Signing and conservazione are pluggable
via the :class:`Signer` / :class:`ArchiveStore` protocols.
"""
from __future__ import annotations

import os
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from ..formats.base import RenderedDocument
from ..lifecycle import Notification
from ..models import Invoice

# Normalized transport statuses.
STATUS_EXPORTED = "exported"
STATUS_SUBMITTED = "submitted"
STATUS_PENDING = "pending"
STATUS_DELIVERED = "delivered"
STATUS_ACCEPTED = "accepted"
STATUS_REJECTED = "rejected"
STATUS_NOT_DELIVERED = "not_delivered"
STATUS_ERROR = "error"
STATUS_UNKNOWN = "unknown"


#: ``extra`` keys whose value is a credential (``p12``, ``client_key_password``,
#: ``sign_credential``…): masked in ``repr``.
_SECRET_EXTRA = re.compile(
    r"pass(word|phrase)?|secret|token|api[_-]?key|credential|p12|pfx|private|pin\b",
    re.IGNORECASE,
)


@dataclass
class TransportConfig:
    name: str
    base_url: str | None = None
    api_key: str | None = None
    username: str | None = None
    password: str | None = None
    company_id: str | None = None
    sandbox: bool = True
    timeout: float = 30.0
    extra: dict = field(default_factory=dict)

    def __repr__(self) -> str:
        """Everything but the secrets.

        A configuration ends up in a log line, an exception or a debugger far
        more often than anyone plans, and the generated ``repr`` printed the API
        key, the mailbox password and the bytes of the PKCS#12 with its key.
        """
        def masked(key: object, value: object) -> object:
            if value in (None, "", b""):
                return value
            if isinstance(value, bytes | bytearray):
                return "***"
            name = str(key)
            # ``p12_path``, ``key_file``: where a secret is, not the secret.
            if _SECRET_EXTRA.search(name) and not name.endswith(("_path", "_file")):
                return "***"
            return value

        extra = {k: masked(k, v) for k, v in self.extra.items()}
        return (f"TransportConfig(name={self.name!r}, base_url={self.base_url!r}, "
                f"api_key={masked('api_key', self.api_key)!r}, username={self.username!r}, "
                f"password={masked('password', self.password)!r}, "
                f"company_id={self.company_id!r}, sandbox={self.sandbox!r}, "
                f"timeout={self.timeout!r}, extra={extra!r})")


# Back-compat alias.
ProviderConfig = TransportConfig


@dataclass
class SubmissionResult:
    transport: str
    status: str
    provider_id: str | None = None
    sdi_id: str | None = None
    filename: str | None = None
    message: str | None = None
    raw: dict = field(default_factory=dict)


@dataclass
class TransportStatus:
    transport: str
    provider_id: str | None
    status: str
    sdi_id: str | None = None
    sdi_status: str | None = None
    message: str | None = None
    raw: dict = field(default_factory=dict)


InvoiceStatus = TransportStatus  # back-compat alias


@runtime_checkable
class Signer(Protocol):
    """Applies a qualified electronic signature (CAdES ``.p7m`` / XAdES)."""

    def sign(self, content: bytes, *, filename: str) -> tuple[bytes, str]:
        """Return ``(signed_bytes, signed_filename)``."""
        ...


@runtime_checkable
class ArchiveStore(Protocol):
    """Stores the document for conservazione a norma / audit."""

    async def store(self, rendered: RenderedDocument, invoice: Invoice, *,
                    result: SubmissionResult | None = None) -> str:
        """Return an archive reference (path / id)."""
        ...


def plain_filename(name: str) -> str:
    """``name`` if it is a bare file name, else :class:`ValidationError`.

    The transports that write to disk join it to their folder: a name with a
    separator or ``..`` in it (a ``RenderedDocument`` built by hand, a number
    used as a name) would write somewhere else.
    """
    from ..errors import ValidationError

    text = str(name or "")
    if (not text or text in (".", "..") or os.path.basename(text) != text
            or "/" in text or "\\" in text or "\x00" in text):
        raise ValidationError(f"nome di file non ammesso: {text!r} (solo il nome, senza cartelle)")
    return text


class FileArchive:
    """Minimal :class:`ArchiveStore` — writes the document to a directory.

    NOT certified conservazione a norma (that's a regulated 10-year service);
    a usable default for dev / audit export and a template for a real adapter.
    """

    def __init__(self, directory: str):
        self.directory = directory

    async def store(self, rendered, invoice, *, result=None) -> str:
        os.makedirs(self.directory, exist_ok=True)
        path = os.path.join(self.directory, plain_filename(rendered.filename))
        with open(path, "wb") as fh:
            fh.write(rendered.content)
        return path


class Transport(ABC):
    name: str = "base"

    def __init__(self, config: TransportConfig):
        self.config = config

    @abstractmethod
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult: ...

    @abstractmethod
    async def fetch_status(self, provider_id: str) -> TransportStatus: ...

    def parse_notification(self, payload: dict) -> Notification | None:
        """Normalize a provider webhook/notification payload. Default: none."""
        return None
