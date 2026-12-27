"""I testi, come un registratore li sa stampare.

Il nome di un piatto o di un corso arriva da un telefono: apostrofi curvi, lineette
lunghe, faccine, a volte un altro alfabeto. Un registratore stampa molto meno, e qualche
parola gli è vietata. Un nome che non si può scrivere non deve fermare una vendita: qui
si scrive nel modo più vicino, e alla peggio con una parola generica.
"""
from __future__ import annotations

import re
import unicodedata

__all__ = ["printable"]

#: Lettere e segni che la scomposizione di Unicode non sa ridurre.
_NEAREST = {
    "‘": "'", "’": "'", "‚": "'", "′": "'", "ʼ": "'", "´": "'", "`": "'",
    "“": '"', "”": '"', "„": '"', "«": '"', "»": '"', "″": '"',
    "–": "-", "—": "-", "‐": "-", "‑": "-", "‒": "-", "−": "-", "•": "-", "·": "-",
    "×": "x", "÷": "/", "€": "EUR", "£": "GBP", "$": "USD", "&": "e", "№": "N.",
    "ß": "ss", "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE", "ø": "o", "Ø": "O",
    "ł": "l", "Ł": "L", "đ": "d", "Đ": "D", "ð": "d", "Ð": "D", "þ": "th", "Þ": "Th",
    "ı": "i", "ħ": "h", "Ħ": "H", "{": "(", "}": ")", "[": "(", "]": ")", "|": "/",
}

#: Vietata in ogni riga libera: chi legge la prenderebbe per il totale del documento.
#: Un registratore la altera, un altro rifiuta la riga.
_TOTAL = re.compile("total[ei]", re.IGNORECASE)


def _abbreviated(found: re.Match[str]) -> str:
    word = found.group()
    return "TOT." if word.isupper() else word[:3] + "."


def _nearest(char: str, keep: str) -> str:
    if char in keep:
        return char
    if char in _NEAREST:
        return _NEAREST[char]
    plain = "".join(_NEAREST.get(one, one) for one in unicodedata.normalize("NFKD", char)
                    if not unicodedata.combining(one))
    return "".join(one if " " <= one <= "~" else " " for one in plain)


def printable(text: str, limit: int, *, keep: str = "", without: str = "",
              fallback: str = "") -> str:
    """``text`` ridotto a ciò che il registratore stampa, lungo al più ``limit``.

    ``keep`` sono i caratteri oltre l'ASCII che l'apparecchio conosce, ``without`` quelli
    che nel suo linguaggio hanno un altro significato. Se non resta niente di leggibile,
    ``fallback``.
    """
    kept = unicodedata.normalize("NFC", text)
    kept = "".join(_nearest(char, keep) for char in kept)
    kept = "".join(" " if char in without else char for char in kept)
    kept = _TOTAL.sub(_abbreviated, " ".join(kept.split()))
    if not any(char.isalnum() for char in kept):
        return fallback[:limit]
    return kept[:limit].rstrip()
