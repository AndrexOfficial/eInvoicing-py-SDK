"""Che cosa un messaggio può ripetere di un valore sbagliato.

Un errore finisce nei log, negli strumenti che li raccolgono, nella schermata di un
operatore. Una cifra o un codice si ripetono, perché dicono subito che cosa non va;
di un testo si dice solo quanto è lungo: nella colonna sbagliata c'è spesso un nome.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from datetime import date
from decimal import Decimal

#: Cifre e ciò che le accompagna in un importo o in una data.
_FIGURE = re.compile(r"[\d\s.,'’+\-/:€$£%TZeE]{0,40}")
_CODE = re.compile(r"[A-Za-z0-9_.\-]{1,12}")

#: Come si chiama l'alfabeto di una lettera, dalla prima parola del suo nome Unicode.
_ALPHABETS = {
    "ARABIC": "arabo", "ARMENIAN": "armeno", "BENGALI": "bengalese",
    "CJK": "cinese o giapponese", "CYRILLIC": "cirillico", "DEVANAGARI": "devanagari",
    "GEORGIAN": "georgiano", "GREEK": "greco", "HANGUL": "coreano", "HEBREW": "ebraico",
    "HIRAGANA": "giapponese", "KATAKANA": "giapponese", "THAI": "thai",
}


def kind_of(value: object) -> str:
    """Che cosa è ``value``, senza dirne il contenuto."""
    if value is None:
        return "niente"
    if isinstance(value, str):
        return f"un testo di {len(value)} caratteri"
    if isinstance(value, Mapping):
        return "un oggetto"
    if isinstance(value, (list, tuple)):
        return "un elenco"
    return f"un {type(value).__name__}"


def shown(value: object) -> str:
    """Una cifra o una data come sono scritte; di ogni altra cosa, che cosa è.

    Anche una cifra si taglia: un file può dichiarare un numero di un milione di cifre.
    """
    if isinstance(value, str):
        return repr(value) if _FIGURE.fullmatch(value) else kind_of(value)
    if not isinstance(value, (int, float, Decimal, date)):
        return kind_of(value)
    try:
        text = str(value)
    except ValueError:      # un int oltre sys.get_int_max_str_digits()
        return f"un {type(value).__name__} troppo lungo"
    return text if len(text) <= 40 else f"{text[:40]}…"


def shown_code(value: object) -> str:
    """Un codice corto («TD99») come è scritto; di ogni altra cosa, che cosa è."""
    if isinstance(value, str) and _CODE.fullmatch(value):
        return repr(value)
    return shown(value)


def alphabets(characters: Iterable[str]) -> str:
    """Di che alfabeto sono questi caratteri, e quali: «cirillico: Б о р щ».

    I caratteri escono una volta sola, in ordine di alfabeto e al massimo dodici: chi
    compila il campo sa quali cambiare, e un registro non si ritrova il nome del cliente.
    """
    listed: dict[str, list[str]] = {}
    for ch in sorted(set(characters))[:12]:
        name, sign = "altri segni", repr(ch)
        if unicodedata.category(ch)[0] in "LM":
            script = unicodedata.name(ch, "sconosciuto").split(" ")[0].split("-")[0]
            name, sign = _ALPHABETS.get(script, script.lower()), ch
        listed.setdefault(name, []).append(sign)
    return "; ".join(f"{name}: {' '.join(signs)}" for name, signs in listed.items())
