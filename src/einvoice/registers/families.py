"""Di chi è un registratore, dalla sua matricola.

La marca scritta sulla scatola non basta a sapere che lingua parla: gli apparecchi venduti
come Coris e MCT parlano quella di RCH, quelli Italretail quella di Custom. La matricola è
certa: i primi due caratteri dicono chi ha ottenuto l'omologazione (Specifiche tecniche dei
registratori telematici, versione 11.2, e gli elenchi dei modelli approvati dell'Agenzia
delle Entrate)::

    family_of("99MEY012345").maker              # Maker.EPSON
    family_of("1BIP3000123").maker              # Maker.CUSTOM: un Italretail
    family_of("4CIDN000003").maker              # None: DTR ha un protocollo suo

Una sigla che non è in tabella non rende sbagliata la matricola: gli elenchi lasciano fuori
gli apparecchi con l'approvazione non prorogata. La marca la sceglie allora chi ha davanti
il registratore, e la conferma viene dalla prima lettura (:func:`~.job.identify`).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .model import Maker

__all__ = ["RegisterFamily", "family_of"]

#: Fabbricante, tipo, modello e numero.
_SERIAL = re.compile(r"([0-9A-Z]{2})([A-Z])([0-9A-Z]{2})\d{6}")


@dataclass(frozen=True)
class RegisterFamily:
    """Il costruttore di un registratore e la lingua che parla."""

    manufacturer: str
    #: La lingua, se è una di quelle di questo pacchetto.
    maker: Maker | None = None

    @property
    def supported(self) -> bool:
        return self.maker is not None


_FAMILIES = {
    "99": RegisterFamily("Epson", Maker.EPSON),
    "72": RegisterFamily("RCH", Maker.RCH),
    "96": RegisterFamily("Custom", Maker.CUSTOM),
    # Dichiara i protocolli di Custom, servizio web compreso, nelle schede di PR2 e PR3.
    "1B": RegisterFamily("Italretail", Maker.CUSTOM),
    "1D": RegisterFamily("Olivetti / Gruppo Buffetti"), "80": RegisterFamily("Olivetti"),
    "2C": RegisterFamily("Ditronetwork"), "45": RegisterFamily("Ditron"),
    "4C": RegisterFamily("DTR"), "8A": RegisterFamily("Axon / AP.ESSE"),
    "6B": RegisterFamily("E.D.IT"), "9A": RegisterFamily("Emotiq"), "57": RegisterFamily("Emotiq / OK Cash"),
    "3C": RegisterFamily("3i"), "17": RegisterFamily("3i"), "94": RegisterFamily("Labware"),
    "9C": RegisterFamily("NCR"), "53": RegisterFamily("NCR"), "88": RegisterFamily("Diebold Nixdorf"),
    "3B": RegisterFamily("Toshiba"), "76": RegisterFamily("SHS"), "2A": RegisterFamily("System Connection"),
    "5B": RegisterFamily("Dicashnet"), "6C": RegisterFamily("VDS Factory"), "2D": RegisterFamily("A-Tono"),
    "7B": RegisterFamily("4P"),
}


def family_of(serial: str) -> RegisterFamily | None:
    """La famiglia di una matricola, o ``None`` se non è una matricola o la sigla non è nota."""
    found = _SERIAL.fullmatch("".join((serial or "").split()).upper())
    return _FAMILIES.get(found[1]) if found else None
