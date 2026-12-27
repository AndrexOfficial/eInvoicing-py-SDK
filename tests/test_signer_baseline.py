"""La busta ``.p7m`` è CAdES Baseline B, il livello che SdI ammette.

Specifiche tecniche SdI 1.8.5 del 20/11/2026, §2.1: «CAdES Baseline B … Come
riferimento temporale il SdI intende la valorizzazione dell'attributo "signing time"».
ETSI EN 319 122-1 chiede al livello B-B anche ``signing-certificate-v2``: l'impronta del
certificato fra gli attributi firmati, che impedisce di presentare la stessa firma con un
altro certificato. La prova legge la busta con la libreria standard e, dove c'è, la fa
giudicare a OpenSSL.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID

from einvoice._asn1 import children, tlv
from einvoice.signer import extract_p7m, sign_cades

XML = b'<?xml version="1.0"?>\r\n<p:FatturaElettronica xmlns:p="x">riga\n</p:FatturaElettronica>'
NOW = dt.datetime.now(dt.UTC)

CONTENT_TYPE = bytes.fromhex("2a864886f70d010903")
MESSAGE_DIGEST = bytes.fromhex("2a864886f70d010904")
SIGNING_TIME = bytes.fromhex("2a864886f70d010905")
SIGNING_CERTIFICATE_V2 = bytes.fromhex("2a864886f70d010910022f")


def _name(text: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COUNTRY_NAME, "IT"),
                      x509.NameAttribute(NameOID.COMMON_NAME, text)])


def _certificate(key, subject: str, issuer: str, signer, *, ca: bool,
                 until: dt.timedelta = dt.timedelta(days=30)) -> x509.Certificate:
    algorithm = None if isinstance(signer, ed25519.Ed25519PrivateKey) else hashes.SHA256()
    return (x509.CertificateBuilder().subject_name(_name(subject)).issuer_name(_name(issuer))
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(NOW - dt.timedelta(days=60)).not_valid_after(NOW + until)
            .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
            .sign(signer, algorithm))


def _p12(key, *, until: dt.timedelta = dt.timedelta(days=30)):
    """Un certificato emesso da un'autorità di prova, con l'autorità nell'archivio."""
    authority = ec.generate_private_key(ec.SECP256R1())
    root = _certificate(authority, "Autorità di prova", "Autorità di prova", authority, ca=True)
    leaf = _certificate(key, "Firmatario di prova", "Autorità di prova", authority, ca=False,
                        until=until)
    archive = pkcs12.serialize_key_and_certificates(
        b"prova", key, leaf, [root], serialization.BestAvailableEncryption(b"pw"))
    return archive, leaf, root


KEYS = {
    "RSA": lambda: rsa.generate_private_key(public_exponent=65537, key_size=2048),
    "EC": lambda: ec.generate_private_key(ec.SECP256R1()),
}


def _content(der: bytes, node) -> bytes:
    return der[node.start:node.end]


def _signer_info(der: bytes):
    """I pezzi dell'unico ``SignerInfo`` della busta."""
    content_info = children(der, tlv(der, 0, len(der)), 0)
    signed_data = children(der, children(der, content_info[1], 1)[0], 2)
    signer, = children(der, signed_data[-1], 3)
    return children(der, signer, 4)


def _attributes(der: bytes) -> dict[bytes, bytes]:
    """Gli attributi firmati: l'identificatore e il primo valore, intero."""
    found = {}
    signed = next(n for n in _signer_info(der) if n.tag == 0xA0)
    for attribute in children(der, signed, 5):
        oid, values = children(der, attribute, 6)
        found[_content(der, oid)] = _content(der, values)
    return found


@pytest.fixture(params=KEYS)
def signed(request):
    key = KEYS[request.param]()
    archive, leaf, root = _p12(key)
    return sign_cades(XML, archive, "pw"), leaf, root


def test_the_signed_attributes_are_those_of_the_baseline(signed):
    der, leaf, _ = signed
    attributes = _attributes(der)
    assert set(attributes) == {CONTENT_TYPE, MESSAGE_DIGEST, SIGNING_TIME, SIGNING_CERTIFICATE_V2}
    assert hashlib.sha256(XML).digest() in attributes[MESSAGE_DIGEST]
    fingerprint = hashlib.sha256(leaf.public_bytes(serialization.Encoding.DER)).digest()
    assert fingerprint in attributes[SIGNING_CERTIFICATE_V2]
    when = dt.datetime.strptime(attributes[SIGNING_TIME][2:].decode(), "%y%m%d%H%M%SZ")
    assert abs(when.replace(tzinfo=dt.UTC) - dt.datetime.now(dt.UTC)) < dt.timedelta(minutes=2)


def test_the_signature_covers_the_attributes(signed):
    der, leaf, _ = signed
    info = _signer_info(der)
    attributes = next(n for n in info if n.tag == 0xA0)
    # RFC 5652 §5.4: si firma l'insieme col suo tag (SET), non con quello che ha nel file.
    head = der.rindex(b"\xa0", 0, attributes.start)
    message = b"\x31" + der[head + 1:attributes.end]
    signature = _content(der, info[-1])
    public = leaf.public_key()
    if isinstance(public, rsa.RSAPublicKey):
        public.verify(signature, message, padding.PKCS1v15(), hashes.SHA256())
    else:
        public.verify(signature, message, ec.ECDSA(hashes.SHA256()))


def test_the_attributes_are_in_the_order_of_der(signed):
    """Chi verifica può riscrivere l'insieme in DER prima di controllare la firma: se
    l'ordine non è già quello, i byte firmati non sono più gli stessi."""
    der, _, _ = signed
    attributes = next(n for n in _signer_info(der) if n.tag == 0xA0)
    previous, written = attributes.start, []
    for node in children(der, attributes, 5):
        written.append(der[previous:node.next])
        previous = node.next
    assert written == sorted(written)


def test_the_file_and_the_chain_are_inside(signed):
    der, leaf, root = signed
    assert extract_p7m(der) == XML
    for certificate in (leaf, root):
        assert certificate.public_bytes(serialization.Encoding.DER) in der


def _openssl() -> str | None:
    """Un OpenSSL che sa giudicare una firma CAdES (LibreSSL non lo sa)."""
    for path in (shutil.which("openssl"), "/opt/homebrew/bin/openssl"):
        if path and Path(path).exists():
            out = subprocess.run([path, "cms", "-help"], capture_output=True, text=True, check=False)
            if "-cades" in out.stdout + out.stderr:
                return path
    return None


@pytest.mark.skipif(_openssl() is None, reason="serve OpenSSL 3 con cms -cades")
def test_openssl_accepts_it_as_cades(signed, tmp_path):
    der, _, root = signed
    (tmp_path / "file.p7m").write_bytes(der)
    (tmp_path / "ca.pem").write_bytes(root.public_bytes(serialization.Encoding.PEM))
    command = [_openssl(), "cms", "-verify", "-cades", "-binary", "-inform", "DER",
               "-in", "file.p7m", "-CAfile", "ca.pem", "-purpose", "any", "-out", "file.xml"]
    done = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "file.xml").read_bytes() == XML


def test_an_expired_certificate_does_not_sign():
    """SdI scarterebbe il file con 00100, giorni dopo."""
    archive, _, _ = _p12(KEYS["EC"](), until=-dt.timedelta(days=2))
    with pytest.raises(ValueError, match="scaduto"):
        sign_cades(XML, archive, "pw")


def test_a_key_that_cannot_make_this_signature_is_named():
    archive, _, _ = _p12(ed25519.Ed25519PrivateKey.generate())
    with pytest.raises(ValueError, match="RSA"):
        sign_cades(XML, archive, "pw")
