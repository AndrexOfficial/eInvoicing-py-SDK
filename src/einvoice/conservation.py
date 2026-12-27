"""Conservazione a norma: il pacchetto da consegnare a chi conserva, e la consegna.

Una fattura elettronica si conserva in modo elettronico (art. 39 DPR 633/72, dal 2027 art. 95
D.Lgs. 10/2026) secondo gli artt. 43 e 44 del CAD e le Linee guida AgID, con pacchetti firmati
e marcati. **Questo modulo non lo fa.** Prepara i file con un ``manifest.json`` e un indice
``pdd_index.xml`` ispirato alla UNI SInCRO 11386, senza firma né marca temporale: chi conserva
lo prende in carico, lo indicizza e lo firma.

:class:`ConservationProvider` è l'interfaccia di consegna.
:class:`WebhookConservationProvider` manda lo ZIP a un indirizzo HTTP.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import os
import unicodedata
import uuid
import zipfile
from abc import ABC, abstractmethod
from collections.abc import Iterable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

from ._notice import notice
from .errors import OutcomeUnknown, ProviderConfigError, ProviderError, ProviderUnreachable
from .formats.base import xml_text

if TYPE_CHECKING:
    from .transport.environment import Environment

__all__ = [
    "build_conservation_package",
    "ConservationProvider",
    "WebhookConservationProvider",
]


#: Written by the package itself: a document with one of these names would
#: produce a ZIP with two entries of the same name.
_RESERVED = frozenset({"manifest.json", "pdd_index.xml"})


def _entry_name(filename: object, where: str) -> str:
    """The name of a document inside the ZIP, refused when it is a path.

    Whoever opens the package extracts it, and an entry called
    ``../../conservazione.xml`` or ``/etc/cron.d/x`` is written where its name
    says on every extractor that trusts names: a conservation package is the
    last place to ship that (the «zip slip»).
    """
    name = str(filename or "")
    parts = name.replace("\\", "/").split("/")
    if (not name or len(parts) > 1 or name in (".", "..") or ":" in name
            or any(ord(c) < 0x20 for c in name)):
        raise ValueError(f"{where}: nome di file non ammesso nel pacchetto (solo il "
                         "nome, senza cartelle)")
    if name.lower() in _RESERVED:
        raise ValueError(f"{where}: {name.lower()} è un nome riservato al pacchetto")
    return name


def _checked_names(records: list[dict]) -> list[str]:
    """The names of the documents, all different also where the disk makes no
    difference between ``A.xml`` and ``a.xml`` (Windows, macOS): extracted
    there, the second file would replace the first."""
    names: list[str] = []
    seen: dict[str, int] = {}
    for position, record in enumerate(records, start=1):
        if not record.get("filename"):
            raise ValueError(f"record {position}: manca 'filename'")
        name = _entry_name(record["filename"], f"record {position}")
        key = unicodedata.normalize("NFC", name).casefold()
        if key in seen:
            raise ValueError(
                f"record {position}: filename duplicato, lo ha già il record {seen[key]}")
        seen[key] = position
        names.append(name)
    return names


def _record_bytes(record: dict, position: int) -> bytes:
    if record.get("content") is not None:
        content = record["content"]
        return content.encode("utf-8") if isinstance(content, str) else content
    path = record.get("path")
    if not path:
        raise ValueError(f"record {position}: serve 'content' o 'path'")
    return Path(path).read_bytes()


def _pdd_index_xml(entries: list[dict], created: str) -> bytes:
    """Minimal IPdA-like index (UNI SInCRO 11386-inspired, NOT conformant)."""
    docs = "\n".join(
        "  <Documento>\n"
        f"    <NomeFile>{escape(xml_text(e['filename']))}</NomeFile>\n"
        f"    <Impronta algoritmo=\"SHA-256\">{e['sha256']}</Impronta>\n"
        f"    <NumeroFattura>{escape(xml_text(e.get('invoice_number') or ''))}</NumeroFattura>\n"
        f"    <DataFattura>{escape(xml_text(e.get('invoice_date') or ''))}</DataFattura>\n"
        f"    <IdFiscaleControparte>{escape(xml_text(e.get('counterpart_vat') or ''))}</IdFiscaleControparte>\n"
        "  </Documento>"
        for e in entries
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<!-- Indice IPdA-like (ispirato a UNI SInCRO 11386). NON è un IPdA conforme:\n"
        "     manca firma e marca temporale del responsabile della conservazione. -->\n"
        f'<PacchettoDiDistribuzione generato="{created}" documenti="{len(entries)}">\n'
        f"{docs}\n"
        "</PacchettoDiDistribuzione>\n"
    ).encode()


def _write_package(target: Path, records: list[dict], created: str) -> None:
    """The whole ZIP, on disk before anyone can see it under its name."""
    entries: list[dict] = []
    names = _checked_names(records)
    with target.open("xb") as handle:
        with zipfile.ZipFile(handle, "w", zipfile.ZIP_DEFLATED) as zf:
            for position, (filename, rec) in enumerate(zip(names, records, strict=True), start=1):
                content = _record_bytes(rec, position)
                entries.append({
                    "filename": filename,
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "size": len(content),
                    "invoice_number": rec.get("invoice_number"),
                    "invoice_date": str(rec["invoice_date"]) if rec.get("invoice_date") else None,
                    "counterpart_vat": rec.get("counterpart_vat"),
                })
                zf.writestr(filename, content)
            manifest = {
                "format": "einvoice-conservation/1",
                "created": created,
                "algorithm": "SHA-256",
                "documents": entries,
            }
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            zf.writestr("pdd_index.xml", _pdd_index_xml(entries, created))
        handle.flush()
        os.fsync(handle.fileno())


def _publish(written: Path, target: Path) -> bool:
    """Gives ``written`` its name, unless a file already has it.

    A hard link fails when the name is taken, which a rename does not; where the
    disk has no links the check and the rename are two steps.
    """
    try:
        os.link(written, target)
    except FileExistsError:
        return False
    except OSError:
        if target.exists():
            return False
        written.replace(target)
    return True


def build_conservation_package(
    records: list[dict],
    out_dir: str | os.PathLike,
    *,
    package_name: str | None = None,
    overwrite: bool | None = None,
) -> Path:
    """Build a conservazione export ZIP and return its path.

    Each *record* is a dict with:

    * ``filename`` (required) — name inside the package (``….xml`` / ``….xml.p7m``)
    * ``content`` (bytes) **or** ``path`` (filesystem path to read)
    * ``invoice_number``, ``invoice_date`` (ISO string), ``counterpart_vat`` — metadata

    The ZIP contains every file, a ``manifest.json`` index (filename, SHA-256,
    invoice number/date, counterpart VAT) and a minimal ``pdd_index.xml``
    (IPdA-like — see module docstring for what it is *not*).

    The package appears under its name only when it is complete: an error on the
    way leaves nothing behind. Without ``package_name`` the name is the moment it
    was made (``conservazione_20261231235959.zip``, then ``…_2.zip`` if taken).

    A package called ``package_name`` that is already in ``out_dir`` is replaced, with
    an :class:`~einvoice.errors.EInvoiceWarning`: ``overwrite=True`` says it is meant,
    ``overwrite=False`` keeps the one that is there.

    :raises FileExistsError: the package is already there and ``overwrite=False``.
    :raises ValueError: no records, a name that is a path, or used twice.
    """
    if not records:
        raise ValueError("nessun documento da conservare")
    now = datetime.now(UTC)
    names: Iterable[str]
    if package_name is None:
        stem = f"conservazione_{now:%Y%m%d%H%M%S}"
        names = itertools.chain([f"{stem}.zip"], (f"{stem}_{n}.zip" for n in itertools.count(2)))
    else:
        # The package goes in ``out_dir``: a name with folders in it would put it
        # somewhere else.
        name = _entry_name(package_name, "package_name")
        names = [name if name.endswith(".zip") else f"{name}.zip"]

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    written = out / f".{uuid.uuid4().hex}.part"
    try:
        _write_package(written, records, f"{now:%Y-%m-%dT%H:%M:%SZ}")
        for candidate in names:
            target = out / candidate
            if _publish(written, target):
                return target
            if package_name is not None and overwrite is not False:
                if overwrite is None:
                    notice(f"Il pacchetto {target.name} esisteva già in {out} ed è stato sostituito. "
                           "overwrite=True dice che è voluto, overwrite=False lo impedisce")
                written.replace(target)
                return target
    finally:
        with suppress(FileNotFoundError):
            written.unlink()
    raise FileExistsError(f"{target.name} esiste già in {out}: scegliere un altro nome, o "
                          "overwrite=True per sostituirlo")


class ConservationProvider(ABC):
    """Upload interface towards an accredited conservazione service.

    Concrete adapters (Aruba DocFly, InfoCert, …) implement :meth:`upload`
    and return a provider-side reference (ticket/package id).
    """

    @abstractmethod
    async def upload(self, package_path: str | os.PathLike) -> str:
        """Upload the package; return a provider reference id."""
        ...


class WebhookConservationProvider(ConservationProvider):
    """POSTs the ZIP (multipart) to a configured URL — honest scaffold.

    Useful as a bridge: point it at an internal endpoint that forwards to the
    real conservatore (DocFly API/SFTP, …). Requires ``httpx``
    (``pip install einvoice[providers]``).

    The address is a real archive unless ``environment="sandbox"`` says it is a
    test one: a process closed to production (``EINVOICE_ENVIRONMENT``,
    ``EINVOICE_BLOCK_PRODUCTION``) sends nothing to it.
    """

    def __init__(self, url: str, *, headers: dict | None = None, timeout: float = 60.0,
                 environment: Environment | str = "production"):
        if not url:
            raise ValueError("URL webhook conservazione mancante")
        self.url = url
        self.headers = headers or {}
        self.timeout = timeout
        self.environment = environment

    async def upload(self, package_path: str | os.PathLike) -> str:
        """Send the package; return the reference of whoever received it.

        :raises ProductionBlocked: this process may not reach a real archive.
        :raises ProviderUnreachable: no connection, nothing was sent.
        :raises OutcomeUnknown: the package left and no answer came back.
        :raises ProviderError: the receiver refused it (``raw["status_code"]``).
        """
        try:
            import httpx
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError(
                "l'upload conservazione richiede 'httpx': pip install einvoice[providers]"
            ) from exc

        from .transport._http import _secret_values, require_tls
        from .transport.environment import Environment, resolve_environment

        if resolve_environment(self.environment) is Environment.SIMULATOR:
            raise ProviderConfigError("Conservazione: non c'è un simulatore. Per una prova si dà un "
                                      "indirizzo di prova, con environment='sandbox'.")
        if _secret_values(self.headers, None):
            # The package is ten years of invoices, and the header its key.
            require_tls(self.url)
        path = Path(package_path)
        # httpx writes the whole address in its errors, and a webhook often has its
        # token there: the host is enough to know who did not answer.
        where = f"Conservazione, {urlsplit(self.url).hostname}"
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                with path.open("rb") as fh:
                    resp = await client.post(
                        self.url,
                        headers=self.headers,
                        files={"package": (path.name, fh, "application/zip")},
                    )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise ProviderUnreachable(f"{where}: non raggiungibile ({type(exc).__name__})") from None
        except httpx.HTTPError as exc:
            raise OutcomeUnknown(f"{where}: nessuna risposta dopo l'invio ({type(exc).__name__}). "
                                 "Verificare prima di rimandare") from None
        if not resp.is_success:
            raise ProviderError(f"{where}: pacchetto rifiutato (HTTP {resp.status_code})",
                                raw={"status_code": resp.status_code})
        with suppress(ValueError):
            data = resp.json()
            if isinstance(data, dict) and (ref := data.get("id") or data.get("reference")):
                return str(ref)
        return f"{resp.status_code}:{path.name}"
