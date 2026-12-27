"""Il poco ASN.1 che serve per aprire e per scrivere una busta di firma.

Si legge BER, che è ciò che arriva (lunghezze indefinite, testi spezzati in pezzi), e
si scrive DER, che è ciò che si firma.
"""
from __future__ import annotations

#: Oltre questa profondità un file non è una busta di firma, è un attacco.
_MAX_DEPTH = 32
#: Pezzi in cui un contenuto può essere spezzato. I programmi di firma ne fanno di
#: mille byte o più; un file di pezzi da un byte occupa cinquanta volte sé stesso.
_MAX_PIECES = 500_000


class Tlv:
    __slots__ = ("constructed", "end", "next", "start", "tag")

    def __init__(self, tag: int, constructed: bool, start: int, end: int, nxt: int):
        self.tag, self.constructed, self.start, self.end, self.next = tag, constructed, start, end, nxt


def tlv(buf: bytes, pos: int, limit: int, depth: int = 0) -> Tlv:
    """One BER element at ``pos``, without reading past ``limit``."""
    if depth > _MAX_DEPTH:
        raise ValueError(".p7m: struttura ASN.1 troppo profonda")
    if pos + 2 > limit:
        raise ValueError(".p7m: file troncato")
    first = buf[pos]
    pos += 1
    if first & 0x1F == 0x1F:  # numero di tag su più byte
        while True:
            if pos >= limit:
                raise ValueError(".p7m: tag troncato")
            more = buf[pos] & 0x80
            pos += 1
            if not more:
                break
    if pos >= limit:
        raise ValueError(".p7m: lunghezza mancante")
    first_len = buf[pos]
    pos += 1
    constructed = bool(first & 0x20)
    if first_len == 0x80:  # lunghezza indefinita: fino ai due zeri di chiusura
        if not constructed:
            raise ValueError(".p7m: lunghezza indefinita su un elemento primitivo")
        cursor = pos
        while True:
            if cursor + 2 > limit:
                raise ValueError(".p7m: fine dei contenuti mancante")
            if buf[cursor] == 0 and buf[cursor + 1] == 0:
                return Tlv(first, True, pos, cursor, cursor + 2)
            cursor = tlv(buf, cursor, limit, depth + 1).next
    if first_len & 0x80:
        count = first_len & 0x7F
        if not 1 <= count <= 4 or pos + count > limit:
            raise ValueError(".p7m: lunghezza non valida")
        length = int.from_bytes(buf[pos:pos + count], "big")
        pos += count
    else:
        length = first_len
    end = pos + length
    if end > limit:
        raise ValueError(".p7m: un elemento dichiara più byte di quelli che ci sono")
    return Tlv(first, constructed, pos, end, end)


def children(buf: bytes, parent: Tlv, depth: int) -> list[Tlv]:
    """The elements inside a constructed one."""
    out: list[Tlv] = []
    cursor = parent.start
    while cursor < parent.end:
        if len(out) >= _MAX_PIECES:
            raise ValueError(f".p7m: contenuto spezzato in più di {_MAX_PIECES} pezzi")
        child = tlv(buf, cursor, parent.end, depth + 1)
        out.append(child)
        cursor = child.next
    return out


def octets(buf: bytes, node: Tlv, depth: int) -> bytes:
    """Il contenuto di un OCTET STRING, anche spezzato in pezzi (BER)."""
    if node.tag == 0x04:
        return buf[node.start:node.end]
    if node.tag == 0x24:
        return b"".join(octets(buf, c, depth + 1) for c in children(buf, node, depth))
    raise ValueError(".p7m: il contenuto firmato non è un OCTET STRING")


def der(tag: int, *parts: bytes) -> bytes:
    """One DER element: the tag, the length, and ``parts`` one after the other."""
    body = b"".join(parts)
    size = len(body)
    if size < 0x80:
        return bytes((tag, size)) + body
    length = size.to_bytes((size.bit_length() + 7) // 8, "big")
    return bytes((tag, 0x80 | len(length))) + length + body
