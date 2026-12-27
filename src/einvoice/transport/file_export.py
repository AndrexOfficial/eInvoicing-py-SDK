"""File export transport — the portal-independent "give me the file" channel.

Writes the rendered document (FatturaPA, UBL, …) to ``extra['output_dir']`` (if
set) and returns the bytes + SDI/UBL filename. Upload it anywhere — commercialista
software, the AdE portal, a generic SDI intermediary — or archive it.

Due fatture con lo stesso progressivo hanno lo stesso nome, e la seconda copre la
prima. ``extra['overwrite']`` dice che cosa fare quando nella cartella c'è già un
altro documento con quel nome:

=========  ===================================================================
``False``   non si tocca, e l'errore lo dice. È così anche senza scriverlo, per
            chi sceglie l'ambiente per nome (``environment=``)
``True``    si sostituisce, per chi rigenera apposta la cartella
assente     con il solo ``sandbox=``, come nella 0.12, si sostituisce con un
            avviso (:class:`~einvoice.errors.EInvoiceWarning`)
=========  ===================================================================

Riscrivere lo stesso contenuto va sempre bene.

**Nel simulatore** (``environment="test"`` o ``"simulator"``) il file non si scrive:
una fattura valida nella cartella di quelle vere prima o poi qualcuno la consegna.
La consegna la fa il simulatore, e con ``provider_id`` si legge com'è andata.
"""
from __future__ import annotations

import contextlib
import os
from typing import Any

from .._notice import notice
from ..errors import ValidationError
from ..formats.base import RenderedDocument
from ..models import Invoice
from .base import (
    STATUS_EXPORTED,
    STATUS_UNKNOWN,
    SubmissionResult,
    Transport,
    TransportStatus,
    plain_filename,
)
from .environment import Environment
from .trial import is_simulated


def _is_another(path: str, content: bytes) -> bool:
    """``path`` è già di un altro documento."""
    try:
        with open(path, "rb") as held:
            return held.read() != content
    except FileNotFoundError:
        return False


def _write_once(path: str, content: bytes) -> None:
    """Scrive ``path``, che non deve essere già di un altro documento."""
    created = False
    try:
        with open(path, "xb") as out:
            created = True
            out.write(content)
    except FileExistsError:
        if not _is_another(path, content):
            return
        raise ValidationError(
            f"Il file {path} esiste già e contiene un altro documento: non è stato toccato. Ogni fattura "
            "vuole un nome suo: dare al renderer un progressivo nuovo (FatturaPARenderer(progressivo_invio=…)), "
            "perché SdI scarta un nome ripetuto (00002). Per sostituirlo: extra['overwrite'] = True.") from None
    except BaseException:
        if created:  # a metà terrebbe occupato il nome del documento intero
            with contextlib.suppress(OSError):
                os.unlink(path)
        raise


class FileExportTransport(Transport):
    name = "file"
    #: In prova lo stato si legge, dal simulatore; in produzione non c'è a chi chiederlo.
    without = frozenset({"status"})
    preset_transports = ("file",)
    opens_connections = False

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Scrive il file.

        :raises ValidationError: nella cartella c'è già un altro documento con
            questo nome, e non va sostituito.
        """
        if self._person is not None:
            document = self._person.deliver(
                rendered.content, filename=plain_filename(rendered.filename), standard=rendered.standard)
            return SubmissionResult(
                transport=self.name, status=STATUS_EXPORTED, provider_id=document.key,
                filename=rendered.filename, raw=self._person.report(document.key),
                message="Prova: il file non è stato scritto e la consegna è simulata.")
        out_dir = self.config.extra.get("output_dir")
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
            path = os.path.join(out_dir, plain_filename(rendered.filename))
            replace = self.config.extra.get("overwrite")
            if replace is None and self._gate.legacy:
                replace = True
                if _is_another(path, rendered.content):
                    notice(f"Il file {path} conteneva un altro documento ed è stato sostituito: due fatture "
                           "con lo stesso nome. Con extra['overwrite'] = False il primo non si tocca.")
            if replace is True:
                with open(path, "wb") as fh:
                    fh.write(rendered.content)
            else:
                _write_once(path, rendered.content)
        return SubmissionResult(
            transport=self.name,
            status=STATUS_EXPORTED,
            filename=rendered.filename,
            message=f"{rendered.standard.upper()} esportato"
            + (f" in {out_dir}" if out_dir else "")
            # Il file lo consegna una persona: il canale non può fermarla, può
            # dirglielo. Solo se la prova è stata chiesta per nome.
            + (". Prova: questo file non va consegnato" if self._gate.by_name
               and self._gate.environment is not Environment.PRODUCTION else ""),
        )

    @property
    def _person(self) -> Any:
        """Chi consegna il file in una prova simulata; ``None`` se è una persona vera."""
        wire = self._gate.inner if self._gate.environment is Environment.SIMULATOR else None
        return wire if hasattr(wire, "deliver") else None

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        if self._person is not None and is_simulated(provider_id):
            told = self._person.report(provider_id)
            last = told["events"][-1]
            return TransportStatus(
                transport=self.name, provider_id=provider_id, status=last["status"],
                sdi_id=told["network_id"], sdi_status=last["key"], message=last["message"], raw=told)
        return TransportStatus(
            transport=self.name, provider_id=provider_id, status=STATUS_UNKNOWN,
            message="L'export su file non traccia lo stato SDI/PEPPOL.",
        )
