"""I messaggi di un gestore PEC, come li descrive l'RFC 6109.

Le intestazioni (``X-Ricevuta``, ``X-Trasporto``, ``X-Riferimento-Message-ID``),
gli oggetti e l'ordine delle parti sono quelli delle sezioni 3.1 e 3.3; il file
``daticert.xml`` segue il DTD della sezione 4.4. Manca la firma S/MIME del
gestore: questi messaggi non sono posta certificata e lo dicono nel testo.
"""
from __future__ import annotations

import email.policy
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage, Message
from email.utils import format_datetime, getaddresses
from xml.sax.saxutils import escape

__all__ = ["Original", "Stamp", "certification", "transport_envelope", "sdi_message"]

#: Un ``Message-ID`` lungo, spezzato su due righe, non si ritroverebbe più.
_ONE_LINE = email.policy.SMTP.clone(max_line_length=998)
_WARNING = "Messaggio scritto dal simulatore di einvoice: non è posta certificata."
#: ``X-Ricevuta`` → (inizio dell'oggetto, frase).
_KINDS = {
    "accettazione": ("ACCETTAZIONE", "è stato accettato dal sistema ed inoltrato"),
    "non-accettazione": ("AVVISO DI NON ACCETTAZIONE", "non è stato accettato"),
    "avvenuta-consegna": ("CONSEGNA", "è stato consegnato nella casella di destinazione"),
    "errore-consegna": ("AVVISO DI MANCATA CONSEGNA", "è stato rifiutato dal sistema"),
}


@dataclass(frozen=True)
class Stamp:
    """Chi certifica, quando, con quale identificativo."""

    domain: str
    at: datetime
    message_id: str


class Original:
    """Il messaggio di cui si parla."""

    def __init__(self, content: bytes) -> None:
        self.content = content
        self.message: Message = email.message_from_bytes(content, policy=email.policy.default)
        self.subject = str(self.message.get("Subject") or "")
        self.message_id = str(self.message.get("Message-ID") or "").strip()
        self.sender = next(iter(self.addresses("From")), "")

    def addresses(self, *headers: str) -> list[str]:
        values = [str(value) for header in headers for value in self.message.get_all(header, [])]
        return [address for _name, address in getaddresses(values) if address]


def certification(kind: str, original: Original, stamp: Stamp, *, to: str, recipient: str = "",
                  error: str = "nessuno", detail: str = "", attach: bool = False) -> bytes:
    """Una ricevuta del gestore su un messaggio.

    ``attach`` allega il messaggio intero, come fa la ricevuta completa di
    avvenuta consegna.
    """
    title, sentence = _KINDS[kind]
    return _message([
        ("X-Ricevuta", kind), ("Date", format_datetime(stamp.at)),
        ("Subject", f"{title}: {original.subject}"),
        ("From", f"posta-certificata@{stamp.domain}"), ("To", to),
        ("Message-ID", f"<{stamp.message_id}>"),
        ("X-Riferimento-Message-ID", original.message_id),
    ], _sentence(original, stamp, recipient, sentence, detail),
        _certdata(kind, original, stamp, recipient, error, detail),
        original.content if attach else None, stamp.message_id)


def transport_envelope(original: Original, stamp: Stamp, *, to: str) -> bytes:
    """La busta di trasporto: il messaggio di un altro, consegnato in questa casella."""
    return _message([
        ("X-Trasporto", "posta-certificata"), ("Date", format_datetime(stamp.at)),
        ("Subject", f"POSTA CERTIFICATA: {original.subject}"),
        ("From", f'"Per conto di: {original.sender}" <posta-certificata@{stamp.domain}>'),
        ("Reply-To", original.sender), ("To", to), ("Message-ID", f"<{stamp.message_id}>"),
        ("X-Riferimento-Message-ID", original.message_id), ("X-TipoRicevuta", "completa"),
    ], _sentence(original, stamp, "", "è stato inviato; il messaggio originale è in allegato", ""),
        _certdata("posta-certificata", original, stamp, "", "nessuno", ""),
        original.content, stamp.message_id)


def sdi_message(files: list[tuple[str, bytes]], stamp: Stamp, *, sender: str, to: str) -> bytes:
    """Un messaggio di SdI prima della busta: uno o più file XML in allegato.

    L'oggetto e il testo sono nostri: le specifiche dicono quali file arrivano e
    da quale indirizzo.
    """
    boundary = f"SDI-{stamp.message_id.partition('@')[0]}"
    fields = [("From", sender), ("To", to), ("Subject", ", ".join(name for name, _ in files)),
              ("Date", format_datetime(stamp.at)), ("Message-ID", f"<{stamp.message_id}>")]
    parts = [_text("Messaggio del Sistema di Interscambio, scritto dal simulatore di einvoice.")]
    return _assemble(fields, [*parts, *(_file(name, content) for name, content in files)], boundary)


# ── i pezzi ────────────────────────────────────────────────────────────────


def _sentence(original: Original, stamp: Stamp, recipient: str, what: str, detail: str) -> str:
    recipients = [recipient] if recipient else original.addresses("To", "Cc")
    lines = [f"Il giorno {stamp.at:%d/%m/%Y} alle ore {stamp.at:%H:%M:%S} ({stamp.at:%z}) il messaggio",
             f'"{original.subject}" proveniente da "{original.sender}"', "ed indirizzato a:",
             *recipients, f"{what}.", *([detail] if detail else []),
             f"Identificativo messaggio: {stamp.message_id}", "", _WARNING]
    return "\n".join(lines)


def _certdata(kind: str, original: Original, stamp: Stamp, recipient: str, error: str,
              detail: str) -> bytes:
    """``daticert.xml``, nell'ordine del DTD."""
    to = "".join(f'<destinatari tipo="certificato">{escape(address)}</destinatari>'
                 for address in original.addresses("To", "Cc"))
    reply_to = next(iter(original.addresses("Reply-To")), original.sender)
    receipt = '<ricevuta tipo="completa"/>' if kind in (
        "posta-certificata", "avvenuta-consegna") else ""
    delivery = f"<consegna>{escape(recipient)}</consegna>" if recipient else ""
    failed = f"<errore-esteso>{escape(detail)}</errore-esteso>" if detail else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<postacert tipo="{kind}" errore="{error}"><intestazione>'
        f"<mittente>{escape(original.sender)}</mittente>{to}"
        f"<risposte>{escape(reply_to)}</risposte><oggetto>{escape(original.subject)}</oggetto>"
        "</intestazione><dati><gestore-emittente>Simulatore einvoice</gestore-emittente>"
        f'<data zona="{stamp.at:%z}"><giorno>{stamp.at:%d/%m/%Y}</giorno><ora>{stamp.at:%H:%M:%S}</ora></data>'
        f"<identificativo>{escape(stamp.message_id)}</identificativo>"
        f"<msgid>{escape(original.message_id)}</msgid>{receipt}{delivery}{failed}"
        "</dati></postacert>").encode()


def _message(fields: list[tuple[str, str]], text: str, certdata: bytes, original: bytes | None,
             message_id: str) -> bytes:
    parts = [_text(text)]
    if original is not None:
        coding = "7bit" if original.isascii() else "8bit"
        parts.append(b"Content-Type: message/rfc822; name=\"postacert.eml\"\r\n"
                     b"Content-Disposition: attachment; filename=\"postacert.eml\"\r\n"
                     b"Content-Transfer-Encoding: " + coding.encode() + b"\r\n\r\n" + original)
    return _assemble(fields, [*parts, _file("daticert.xml", certdata)],
                     f"PEC-{message_id.partition('@')[0]}")


def _text(text: str) -> bytes:
    part = EmailMessage(policy=email.policy.SMTP)
    part.set_content(text + "\n", charset="iso-8859-1")
    return _without_version(part)


def _file(name: str, content: bytes) -> bytes:
    part = EmailMessage(policy=email.policy.SMTP)
    part.set_content(content, maintype="application", subtype="xml", filename=name)
    return _without_version(part)


def _without_version(part: EmailMessage) -> bytes:
    del part["MIME-Version"]  # sta una volta sola, in testa al messaggio
    return part.as_bytes()


def _assemble(fields: list[tuple[str, str]], parts: list[bytes], boundary: str) -> bytes:
    """Le parti così come sono: il messaggio originale resta identico, byte per
    byte, come vuole la sezione 3.1.5. ``email`` lo riscriverebbe."""
    head = EmailMessage(policy=_ONE_LINE)
    for name, value in fields:
        if value:
            head[name] = value
    mark = boundary.encode("ascii")
    body = b"".join(b"--" + mark + b"\r\n" + part + b"\r\n" for part in parts)
    return (head.as_bytes().rstrip(b"\r\n") + b"\r\nMIME-Version: 1.0\r\n"
            b'Content-Type: multipart/mixed; boundary="' + mark + b'"\r\n\r\n'
            + body + b"--" + mark + b"--\r\n")
