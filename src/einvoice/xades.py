"""XAdES-EPES signature of Facturae files, with the Facturae signature policy.

FACe accepts an invoice only if it carries «firma electrónica avanzada basada
en un certificado reconocido» (Ley 25/2013, art. 5.1) in XAdES with the
Facturae policy — FACe answers 428 to a broken signature and 440 to a wrong
policy. This module writes that signature and checks one.

What the policy asks (Política de firma formato Facturae v3.1, facturae.gob.es,
read on 2026-12-08), and what is written here:

* an *enveloped* signature, the last child of ``Facturae``;
* three references in ``SignedInfo``: the whole document (``URI=""`` with the
  enveloped-signature transform), the ``SignedProperties`` (type
  ``http://uri.etsi.org/01903#SignedProperties``) and the ``KeyInfo`` holding
  the certificate — so the certificate cannot be swapped;
* ``SigningTime``, ``SigningCertificate``, ``SignaturePolicyIdentifier`` with
  the policy's URL and its hash, and ``SignerRole`` («emisor», «receptor» or
  «tercero»);
* algorithms from XMLDSig: C14N 1.0, RSA-SHA256, SHA-256 digests.

**The policy hash.** The identifier and the SHA-1 digest are the ones
facturae.gob.es publishes next to the policy (``politica_firma_v3_1_sha1.txt``:
``Ohixl6upD6av8N7pEvDABhEL6hM=``) and the ones FACe's own sample invoice
carries (``factura-prueba-v1-2-0.xsig``, CTT/PAe, FACe downloads). The PDF
served today from facturae.gob.es hashes to something else — it has been
re-saved since — so the digest is taken from the published file, not computed
from the PDF.

**Why two extra libraries.** XMLDSig signs the *canonical* form of the XML
(C14N 1.0), which the standard library does not implement — ``xml.etree``
only has C14N 2.0, a different algorithm. ``lxml`` provides C14N 1.0 and
``cryptography`` the RSA signature: both are in the ``[xades]`` extra and
imported inside the functions, so the core stays without dependencies.

What :func:`verify_xades` does **not** do: it checks that the signature is
mathematically valid for the certificate it carries, that the signed
properties point at that certificate and which policy is declared. It does
not check that the certificate is *qualified*, trusted, or not revoked — that
needs the eIDAS trusted lists and OCSP/CRL access, which is FACe's (and @firma's)
job. A test certificate signs a file this function calls valid and FACe
refuses (codes 432, 439, 442).
"""
from __future__ import annotations

import base64
import os
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ._xml import ForbiddenXml, check_untrusted
from .errors import SigningUnavailable

__all__ = [
    "FACTURAE_POLICY_ID", "FACTURAE_POLICY_SHA1", "FACTURAE_POLICY_DESCRIPTION",
    "XADES_NS", "SIGNER_ROLES", "sign_facturae", "verify_xades", "XadesVerification",
    "signed_filename",
]

DS_NS = "http://www.w3.org/2000/09/xmldsig#"
XADES_NS = "http://uri.etsi.org/01903/v1.3.2#"

#: ``SigPolicyId/Identifier`` of the Facturae policy v3.1.
FACTURAE_POLICY_ID = (
    "http://www.facturae.es/politica_de_firma_formato_facturae/"
    "politica_de_firma_formato_facturae_v3_1.pdf"
)
#: SHA-1 of the policy document, base64, as facturae.gob.es publishes it.
FACTURAE_POLICY_SHA1 = "Ohixl6upD6av8N7pEvDABhEL6hM="
#: The description the policy's own example writes.
FACTURAE_POLICY_DESCRIPTION = (
    "Política de firma electrónica para facturación electrónica con formato Facturae"
)

#: ``ClaimedRole`` values the policy allows (one per signature).
SIGNER_ROLES = frozenset({"emisor", "supplier", "receptor", "customer", "tercero", "third party"})

_C14N = "http://www.w3.org/TR/2001/REC-xml-c14n-20010315"
_C14N_COMMENTS = "http://www.w3.org/TR/2001/REC-xml-c14n-20010315#WithComments"
_EXC_C14N = "http://www.w3.org/2001/10/xml-exc-c14n#"
_EXC_C14N_COMMENTS = "http://www.w3.org/2001/10/xml-exc-c14n#WithComments"
_ENVELOPED = "http://www.w3.org/2000/09/xmldsig#enveloped-signature"
_SIGNED_PROPERTIES_TYPE = "http://uri.etsi.org/01903#SignedProperties"

_DIGESTS = {
    "http://www.w3.org/2000/09/xmldsig#sha1": "SHA1",
    "http://www.w3.org/2001/04/xmlenc#sha256": "SHA256",
    "http://www.w3.org/2001/04/xmldsig-more#sha384": "SHA384",
    "http://www.w3.org/2001/04/xmlenc#sha512": "SHA512",
}
_SIGNATURES = {
    "http://www.w3.org/2000/09/xmldsig#rsa-sha1": "SHA1",
    "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256": "SHA256",
    "http://www.w3.org/2001/04/xmldsig-more#rsa-sha384": "SHA384",
    "http://www.w3.org/2001/04/xmldsig-more#rsa-sha512": "SHA512",
}
_SHA256 = "http://www.w3.org/2001/04/xmlenc#sha256"
_SHA1 = "http://www.w3.org/2000/09/xmldsig#sha1"
_RSA_SHA256 = "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"

#: References and certificates of the largest signature checked. A Facturae one
#: has three references; each costs a canonical form of what it points at.
_MAX_REFERENCES = 30
_MAX_CERTIFICATES = 50


def signed_filename(name: str) -> str:
    """``…-facturae.xml`` → ``…-facturae.xsig``: the extension FACe and the
    Facturae desktop application use for a signed file."""
    stem = name[:-4] if name.lower().endswith(".xml") else name
    return f"{stem}.xsig"


def _libs() -> tuple[Any, Any]:
    try:
        from cryptography.hazmat.primitives import hashes
        from lxml import etree
    except ImportError as exc:
        raise SigningUnavailable(
            "la firma XAdES richiede 'lxml' e 'cryptography': pip install einvoice[xades]"
        ) from exc
    return etree, hashes


def _load_p12(p12: bytes | str | os.PathLike, passphrase: str | bytes | None):
    from cryptography.hazmat.primitives.serialization import pkcs12

    data = Path(p12).read_bytes() if isinstance(p12, (str, os.PathLike)) else p12
    pw = passphrase.encode("utf-8") if isinstance(passphrase, str) else passphrase
    try:
        key, cert, extra = pkcs12.load_key_and_certificates(data, pw or None)
    except Exception as exc:
        raise ValueError(f"PKCS#12 non valido o passphrase errata: {exc}") from exc
    if key is None or cert is None:
        raise ValueError("il PKCS#12 non contiene chiave privata + certificato")
    return key, cert, list(extra or [])


def _hash(algorithm_uri: str, data: bytes, table: dict[str, str]) -> bytes:
    from cryptography.hazmat.primitives import hashes

    name = table.get(algorithm_uri)
    if name is None:
        raise ValueError(f"algoritmo non supportato: {algorithm_uri}")
    digest = hashes.Hash(getattr(hashes, name)())
    digest.update(data)
    return digest.finalize()


def _c14n(etree: Any, node: Any, algorithm: str = _C14N, *, comments: bool = True) -> bytes:
    """``comments=False`` for a reference inside the document: XMLDSig (4.4.3.3)
    drops the comments of what ``URI=""`` and ``URI="#id"`` point at, whatever
    the algorithm is called."""
    exclusive = algorithm in (_EXC_C14N, _EXC_C14N_COMMENTS)
    comments = comments and algorithm in (_C14N_COMMENTS, _EXC_C14N_COMMENTS)
    if algorithm not in (_C14N, _C14N_COMMENTS, _EXC_C14N, _EXC_C14N_COMMENTS):
        raise ValueError(f"canonicalizzazione non supportata: {algorithm}")
    result: bytes = etree.tostring(node, method="c14n", exclusive=exclusive,
                                   with_comments=comments)
    return result


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _from_b64(text: str | None) -> bytes:
    return base64.b64decode("".join((text or "").split()))


def _parse(etree: Any, xml: bytes) -> Any:
    """Entities are refused before lxml sees the file: the enveloped transform
    parses the document again, and that would expand what the first reading
    left alone — the bytes digested would not be the bytes read."""
    check_untrusted(xml)
    parser = etree.XMLParser(remove_blank_text=False, resolve_entities=False, no_network=True)
    return etree.fromstring(xml, parser)


def _issuer_name(cert: Any) -> str:
    """RFC 4514 string of the issuer, the form ``X509IssuerName`` expects."""
    return str(cert.issuer.rfc4514_string())


def sign_facturae(
    xml: bytes,
    p12: bytes | str | os.PathLike,
    passphrase: str | bytes | None = None,
    *,
    role: str = "emisor",
    signing_time: datetime | None = None,
) -> bytes:
    """Sign a Facturae file with XAdES-EPES and the Facturae policy v3.1.

    ``p12`` is the PKCS#12 archive (bytes or a path) of the **qualified**
    certificate of whoever issues the invoice. ``role`` is the policy's
    ``ClaimedRole``. The certificate chain in the archive is written in
    ``KeyInfo`` after the signing certificate.

    :raises SigningUnavailable: ``lxml`` or ``cryptography`` missing.
    :raises ValueError: wrong archive or passphrase, a role the policy does
        not know, a file that is already signed or is not XML.
    """
    etree, _ = _libs()
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    if role not in SIGNER_ROLES:
        raise ValueError(f"ruolo '{role}' non previsto dalla politica Facturae "
                         f"({', '.join(sorted(SIGNER_ROLES))})")
    key, cert, chain = _load_p12(p12, passphrase)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError("la firma Facturae qui supporta chiavi RSA (rsa-sha256)")
    try:
        root = _parse(etree, xml)
    except (ForbiddenXml, etree.XMLSyntaxError) as exc:
        raise ValueError(f"XML non valido: {exc}") from exc
    if root.find(f"{{{DS_NS}}}Signature") is not None:
        raise ValueError("il documento è già firmato")

    when = (signing_time or datetime.now(UTC)).astimezone()
    sid = f"Signature-{uuid.uuid4()}"
    ids = {
        "signed_info": f"{sid}-SignedInfo", "doc_ref": f"{sid}-Reference-Document",
        "props": f"{sid}-SignedProperties", "key_info": f"{sid}-KeyInfo",
        "value": f"{sid}-SignatureValue", "qp": f"{sid}-QualifyingProperties",
    }

    # 1. The document reference: everything but the signature, which does not
    #    exist yet — exactly what the enveloped transform yields later.
    doc_digest = _hash(_SHA256, _c14n(etree, root.getroottree()), _DIGESTS)

    def ds(parent: Any, tag: str, text: str | None = None, **attrib: str) -> Any:
        el = etree.SubElement(parent, f"{{{DS_NS}}}{tag}", attrib) if parent is not None \
            else etree.Element(f"{{{DS_NS}}}{tag}", attrib, nsmap={"ds": DS_NS})
        if text is not None:
            el.text = text
        return el

    def xa(parent: Any, tag: str, text: str | None = None, **attrib: str) -> Any:
        el = etree.SubElement(parent, f"{{{XADES_NS}}}{tag}", attrib)
        if text is not None:
            el.text = text
        return el

    # 2. The signature skeleton, appended to the document so that every
    #    canonical form below is computed in its final place (inclusive C14N
    #    carries the namespaces in scope there).
    signature = etree.SubElement(root, f"{{{DS_NS}}}Signature", {"Id": sid},
                                 nsmap={"ds": DS_NS})
    signed_info = ds(signature, "SignedInfo", Id=ids["signed_info"])
    ds(signed_info, "CanonicalizationMethod", Algorithm=_C14N)
    ds(signed_info, "SignatureMethod", Algorithm=_RSA_SHA256)
    ref_doc = ds(signed_info, "Reference", Id=ids["doc_ref"],
                 Type="http://www.w3.org/2000/09/xmldsig#Object", URI="")
    ds(ds(ref_doc, "Transforms"), "Transform", Algorithm=_ENVELOPED)
    ds(ref_doc, "DigestMethod", Algorithm=_SHA256)
    ds(ref_doc, "DigestValue", _b64(doc_digest))
    ref_props = ds(signed_info, "Reference", Type=_SIGNED_PROPERTIES_TYPE, URI=f"#{ids['props']}")
    ds(ref_props, "DigestMethod", Algorithm=_SHA256)
    props_digest = ds(ref_props, "DigestValue")
    ref_key = ds(signed_info, "Reference", URI=f"#{ids['key_info']}")
    ds(ref_key, "DigestMethod", Algorithm=_SHA256)
    key_digest = ds(ref_key, "DigestValue")
    signature_value = ds(signature, "SignatureValue", Id=ids["value"])

    key_info = ds(signature, "KeyInfo", Id=ids["key_info"])
    x509 = ds(key_info, "X509Data")
    for c in [cert, *chain]:
        ds(x509, "X509Certificate", _b64(c.public_bytes(serialization.Encoding.DER)))
    numbers = key.public_key().public_numbers()
    rsa_value = ds(ds(key_info, "KeyValue"), "RSAKeyValue")
    ds(rsa_value, "Modulus", _b64(numbers.n.to_bytes((numbers.n.bit_length() + 7) // 8, "big")))
    ds(rsa_value, "Exponent", _b64(numbers.e.to_bytes((numbers.e.bit_length() + 7) // 8, "big")))

    obj = ds(signature, "Object")
    qp = etree.SubElement(obj, f"{{{XADES_NS}}}QualifyingProperties",
                          {"Id": ids["qp"], "Target": f"#{sid}"}, nsmap={"xades": XADES_NS})
    sp = xa(qp, "SignedProperties", Id=ids["props"])
    ssp = xa(sp, "SignedSignatureProperties")
    xa(ssp, "SigningTime", when.isoformat(timespec="seconds"))
    cert_el = xa(xa(ssp, "SigningCertificate"), "Cert")
    cert_digest = xa(cert_el, "CertDigest")
    ds(cert_digest, "DigestMethod", Algorithm=_SHA256)
    ds(cert_digest, "DigestValue",
       _b64(_hash(_SHA256, cert.public_bytes(serialization.Encoding.DER), _DIGESTS)))
    issuer_serial = xa(cert_el, "IssuerSerial")
    ds(issuer_serial, "X509IssuerName", _issuer_name(cert))
    ds(issuer_serial, "X509SerialNumber", str(cert.serial_number))
    policy = xa(xa(ssp, "SignaturePolicyIdentifier"), "SignaturePolicyId")
    policy_id = xa(policy, "SigPolicyId")
    xa(policy_id, "Identifier", FACTURAE_POLICY_ID)
    xa(policy_id, "Description", FACTURAE_POLICY_DESCRIPTION)
    policy_hash = xa(policy, "SigPolicyHash")
    ds(policy_hash, "DigestMethod", Algorithm=_SHA1)
    ds(policy_hash, "DigestValue", FACTURAE_POLICY_SHA1)
    xa(xa(xa(ssp, "SignerRole"), "ClaimedRoles"), "ClaimedRole", role)
    data_format = xa(xa(sp, "SignedDataObjectProperties"), "DataObjectFormat",
                     ObjectReference=f"#{ids['doc_ref']}")
    xa(data_format, "Description", "Factura electrónica")
    xa(data_format, "MimeType", "text/xml")

    # 3. Digests of the signed properties and of the key info, in place.
    props_digest.text = _b64(_hash(_SHA256, _c14n(etree, sp), _DIGESTS))
    key_digest.text = _b64(_hash(_SHA256, _c14n(etree, key_info), _DIGESTS))

    # 4. The signature over the canonical SignedInfo.
    signature_value.text = _b64(key.sign(_c14n(etree, signed_info), padding.PKCS1v15(),
                                         hashes.SHA256()))
    result: bytes = etree.tostring(root.getroottree(), xml_declaration=True, encoding="UTF-8")
    return result


@dataclass
class XadesVerification:
    """What :func:`verify_xades` found.

    ``valid`` is the cryptographic answer *plus* the XAdES consistency: every
    reference digest matches, the signature value verifies with the
    certificate in ``KeyInfo``, ``SigningCertificate`` names that very
    certificate, and one of the references is the whole document.
    ``facturae_policy`` says whether the declared policy is the
    Facturae one with its published hash — FACe refuses any other (440).
    Neither says the certificate is qualified or trusted.
    """

    valid: bool
    facturae_policy: bool = False
    signer: str | None = None
    signing_time: datetime | None = None
    role: str | None = None
    policy_id: str | None = None
    problems: list[str] = field(default_factory=list)


def _ids(root: Any) -> dict[str, list[Any]]:
    """The elements under each ``Id``."""
    found: dict[str, list[Any]] = {}
    for el in root.iter("*"):
        for ident in {el.get(attr) for attr in ("Id", "ID", "id")} - {None}:
            found.setdefault(ident, []).append(el)
    return found


def _enveloped_document(etree: Any, root: Any, signature: Any) -> Any:
    """A copy of the document without the signature element — the enveloped
    transform. The signature's tail text is not part of it and stays.

    The signature is found again by position: its ``Id`` may be repeated, or
    hold a quote that a search expression cannot."""
    tag = f"{{{DS_NS}}}Signature"
    position = next(i for i, el in enumerate(root.iter(tag)) if el is signature)
    copy = etree.fromstring(etree.tostring(root.getroottree()))
    sig_copy = next(el for i, el in enumerate(copy.iter(tag)) if i == position)
    parent, tail, previous = sig_copy.getparent(), sig_copy.tail, sig_copy.getprevious()
    parent.remove(sig_copy)
    if tail and previous is not None:
        previous.tail = (previous.tail or "") + tail
    elif tail:
        parent.text = (parent.text or "") + tail
    return copy


def verify_xades(xml: bytes) -> XadesVerification:
    """Check the XAdES signature of a Facturae (or any enveloped XAdES) file.

    A malformed signature (a missing element, a certificate that is not
    base64) is an invalid signature, reported in ``problems`` — never an
    exception from deep inside the XML. One that does not cover the whole
    document is invalid too: it says nothing about the invoice.

    :raises SigningUnavailable: ``lxml`` or ``cryptography`` missing.
    """
    etree, _ = _libs()
    from cryptography.exceptions import UnsupportedAlgorithm

    try:
        root = _parse(etree, xml)
    except ForbiddenXml as exc:
        return XadesVerification(valid=False, problems=[str(exc)])
    except etree.XMLSyntaxError as exc:
        return XadesVerification(valid=False, problems=[f"XML non valido: {exc}"])
    except ValueError as exc:
        return XadesVerification(valid=False, problems=[f"documento non leggibile: {exc}"])
    signature = root.find(f"{{{DS_NS}}}Signature")
    if signature is None:
        signature = root.find(f".//{{{DS_NS}}}Signature")
    if signature is None:
        return XadesVerification(valid=False, problems=["nessuna firma ds:Signature"])
    try:
        return _Check(etree, root, signature).result()
    except (AttributeError, TypeError, ValueError, UnsupportedAlgorithm, etree.LxmlError) as exc:
        return XadesVerification(valid=False, problems=[f"firma malformata: {exc}"])


class _Check:
    """One verification. What a reference signs is kept as the *element* it
    resolved to: a property is believed only if it is that very element, not
    another one with the same ``Id`` (signature wrapping)."""

    def __init__(self, etree: Any, root: Any, signature: Any):
        self.etree, self.root, self.signature = etree, root, signature
        self.signed_info = signature.find(f"{{{DS_NS}}}SignedInfo")
        self.key_info = signature.find(f"{{{DS_NS}}}KeyInfo")
        self.problems: list[str] = []
        self.signed: list[Any] = []

    def result(self) -> XadesVerification:
        self._references()
        certificates = self._certificates()
        if not certificates:
            return XadesVerification(
                valid=False, problems=[*self.problems, "nessun certificato in KeyInfo"])
        properties, ns = self._signed_properties()
        signer = self._signer(certificates, properties, ns)
        self._signature_value(signer)
        declared = {} if properties is None else self._declared(properties, ns)
        return XadesVerification(valid=not self.problems, signer=signer.subject.rfc4514_string(),
                                 problems=self.problems, **declared)

    def _is_signed(self, element: Any) -> bool:
        return any(element is signed for signed in self.signed)

    def _references(self) -> None:
        references = self.signed_info.findall(f"{{{DS_NS}}}Reference")
        if len(references) > _MAX_REFERENCES:
            raise ValueError(f"{len(references)} riferimenti, più dei {_MAX_REFERENCES} ammessi")
        ids = _ids(self.root)
        for reference in references:
            uri = reference.get("URI") or ""
            try:
                target = self._target(uri, ids)
                data = self._referenced(reference, uri, target)
            except ValueError as exc:
                self.problems.append(str(exc))
                continue
            algorithm = reference.find(f"{{{DS_NS}}}DigestMethod").get("Algorithm")
            expected = _from_b64(reference.findtext(f"{{{DS_NS}}}DigestValue"))
            if _hash(algorithm, data, _DIGESTS) != expected:
                self.problems.append(f"impronta del riferimento '{uri or 'documento'}' non corrisponde: "
                                     "il contenuto firmato è stato modificato")
            self.signed.append(target)
        if not self._is_signed(self.root):
            self.problems.append("nessun riferimento copre il documento: la firma non riguarda la fattura")

    def _target(self, uri: str, ids: dict[str, list[Any]]) -> Any:
        if not uri:
            return self.root
        if not uri.startswith("#"):
            raise ValueError(f"riferimento esterno {uri} non verificabile")
        found = ids.get(uri[1:], [])
        if len(found) != 1:
            raise ValueError(f"riferimento {uri}: " + (
                "Id ripetuto nel documento" if found else "elemento non trovato"))
        return found[0]

    def _referenced(self, reference: Any, uri: str, target: Any) -> bytes:
        """The canonical bytes a reference covers."""
        algorithms = [t.get("Algorithm") for t in reference.findall(
            f"{{{DS_NS}}}Transforms/{{{DS_NS}}}Transform")]
        others = [a for a in algorithms if a != _ENVELOPED]
        if len(others) > 1:
            raise ValueError(f"riferimento '{uri or 'documento'}': più trasformazioni di quelle calcolate")
        if target is self.root:
            if _ENVELOPED not in algorithms:
                self.problems.append("riferimento al documento senza trasformazione enveloped")
            target = _enveloped_document(self.etree, self.root, self.signature)
            if not uri:
                target = target.getroottree()
        return _c14n(self.etree, target, *others, comments=False)

    def _certificates(self) -> list[Any]:
        from cryptography import x509

        found = [] if self.key_info is None else list(self.key_info.iter(f"{{{DS_NS}}}X509Certificate"))
        if len(found) > _MAX_CERTIFICATES:
            raise ValueError(f"{len(found)} certificati, più dei {_MAX_CERTIFICATES} ammessi")
        if self.key_info is not None and not self._is_signed(self.key_info):
            self.problems.append("KeyInfo non firmato: il certificato potrebbe essere sostituito "
                                 "(la politica Facturae ne chiede il riferimento)")
        return [x509.load_der_x509_certificate(_from_b64(el.text)) for el in found]

    def _signed_properties(self) -> tuple[Any, str]:
        """The ``SignedProperties`` and their namespace (older XAdES versions
        have their own: looked for by local name)."""
        qualifying = self.signature.find(f".//{{{XADES_NS}}}QualifyingProperties")
        if qualifying is None:
            qualifying = next((el for el in self.signature.iter("*")
                               if el.tag.endswith("}QualifyingProperties")), None)
        ns = XADES_NS if qualifying is None else qualifying.tag.split("}")[0][1:]
        properties = None if qualifying is None else qualifying.find(f"{{{ns}}}SignedProperties")
        if properties is None:
            self.problems.append("XAdES: mancano le SignedProperties")
        elif not self._is_signed(properties):
            self.problems.append("XAdES: le SignedProperties non sono firmate (nessun riferimento)")
        return properties, ns

    def _signer(self, certificates: list[Any], properties: Any, ns: str) -> Any:
        """The certificate the signed properties name, or the first one."""
        from cryptography.hazmat.primitives import serialization

        named = None if properties is None else properties.find(
            f".//{{{ns}}}SigningCertificate/{{{ns}}}Cert")
        if named is None:
            return certificates[0]
        algorithm = named.find(f"{{{ns}}}CertDigest/{{{DS_NS}}}DigestMethod").get("Algorithm")
        digest = _from_b64(named.findtext(f"{{{ns}}}CertDigest/{{{DS_NS}}}DigestValue"))
        for certificate in certificates:
            der = certificate.public_bytes(serialization.Encoding.DER)
            if _hash(algorithm, der, _DIGESTS) == digest:
                return certificate
        self.problems.append("XAdES: SigningCertificate non corrisponde ad alcun certificato in KeyInfo")
        return certificates[0]

    def _signature_value(self, signer: Any) -> None:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding, rsa

        canonical = self.signed_info.find(f"{{{DS_NS}}}CanonicalizationMethod").get("Algorithm")
        algorithm = self.signed_info.find(f"{{{DS_NS}}}SignatureMethod").get("Algorithm")
        value = _from_b64(self.signature.findtext(f"{{{DS_NS}}}SignatureValue"))
        public_key, digest = signer.public_key(), _SIGNATURES.get(algorithm)
        if not isinstance(public_key, rsa.RSAPublicKey):
            self.problems.append("chiave non RSA")
        elif digest is None:
            self.problems.append(f"algoritmo di firma non supportato: {algorithm}")
        else:
            try:
                public_key.verify(value, _c14n(self.etree, self.signed_info, canonical),
                                  padding.PKCS1v15(), getattr(hashes, digest)())
            except InvalidSignature:
                self.problems.append("valore di firma non valido per il certificato")

    def _declared(self, properties: Any, ns: str) -> dict[str, Any]:
        policy_id = (properties.findtext(f".//{{{ns}}}SigPolicyId/{{{ns}}}Identifier") or "").strip()
        policy_hash = (properties.findtext(
            f".//{{{ns}}}SigPolicyHash/{{{DS_NS}}}DigestValue") or "").strip()
        method = properties.find(f".//{{{ns}}}SigPolicyHash/{{{DS_NS}}}DigestMethod")
        stamp, when = properties.findtext(f".//{{{ns}}}SigningTime"), None
        if stamp:
            try:
                when = datetime.fromisoformat(stamp.strip())
            except ValueError:
                self.problems.append(f"SigningTime non leggibile: {stamp[:40]}")
        return {
            "policy_id": policy_id or None,
            "facturae_policy": (policy_id, policy_hash) == (FACTURAE_POLICY_ID, FACTURAE_POLICY_SHA1)
            and method is not None and method.get("Algorithm") == _SHA1,
            "role": properties.findtext(f".//{{{ns}}}ClaimedRole"),
            "signing_time": when,
        }
