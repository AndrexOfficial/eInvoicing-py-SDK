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


def _c14n(etree: Any, node: Any, algorithm: str = _C14N) -> bytes:
    exclusive = algorithm in (_EXC_C14N, _EXC_C14N_COMMENTS)
    comments = algorithm in (_C14N_COMMENTS, _EXC_C14N_COMMENTS)
    if algorithm not in (_C14N, _C14N_COMMENTS, _EXC_C14N, _EXC_C14N_COMMENTS):
        raise ValueError(f"canonicalizzazione non supportata: {algorithm}")
    result: bytes = etree.tostring(node, method="c14n", exclusive=exclusive,
                                   with_comments=comments)
    return result


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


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
    parser = etree.XMLParser(remove_blank_text=False, resolve_entities=False, no_network=True)
    try:
        root = etree.fromstring(xml, parser)
    except etree.XMLSyntaxError as exc:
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
    certificate in ``KeyInfo``, and ``SigningCertificate`` names that very
    certificate. ``facturae_policy`` says whether the declared policy is the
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


def _by_id(root: Any, ident: str) -> Any:
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        for attr in ("Id", "ID", "id"):
            if el.get(attr) == ident:
                return el
    return None


def _enveloped_document(etree: Any, root: Any, signature: Any) -> bytes:
    """The whole document minus the signature element — the enveloped
    transform. The signature's tail text is not part of it and stays."""
    copy = etree.fromstring(etree.tostring(root.getroottree()))
    sig_copy = copy.find(f".//{{{DS_NS}}}Signature[@Id='{signature.get('Id')}']") \
        if signature.get("Id") else copy.find(f".//{{{DS_NS}}}Signature")
    parent = sig_copy.getparent()
    tail = sig_copy.tail
    previous = sig_copy.getprevious()
    parent.remove(sig_copy)
    if tail:
        if previous is not None:
            previous.tail = (previous.tail or "") + tail
        else:
            parent.text = (parent.text or "") + tail
    return _c14n(etree, copy.getroottree())


def verify_xades(xml: bytes) -> XadesVerification:
    """Check the XAdES signature of a Facturae (or any enveloped XAdES) file.

    A malformed signature (a missing element, a certificate that is not
    base64) is an invalid signature, reported in ``problems`` — never an
    exception from deep inside the XML.

    :raises SigningUnavailable: ``lxml`` or ``cryptography`` missing.
    """
    _libs()
    try:
        return _verify(xml)
    except (AttributeError, TypeError, ValueError) as exc:
        return XadesVerification(valid=False, problems=[f"firma malformata: {exc}"])


def _verify(xml: bytes) -> XadesVerification:
    etree, _ = _libs()
    from cryptography import x509
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    problems: list[str] = []
    try:
        # Entities are refused before lxml sees the file: the enveloped
        # transform re-parses the document, and a re-parse expands what the
        # first one left alone, so the bytes digested would not be the bytes
        # read.
        check_untrusted(xml)
    except ForbiddenXml as exc:
        return XadesVerification(valid=False, problems=[str(exc)])
    parser = etree.XMLParser(remove_blank_text=False, resolve_entities=False, no_network=True)
    try:
        root = etree.fromstring(xml, parser)
    except etree.XMLSyntaxError as exc:
        return XadesVerification(valid=False, problems=[f"XML non valido: {exc}"])
    signature = root.find(f"{{{DS_NS}}}Signature")
    if signature is None:
        signature = root.find(f".//{{{DS_NS}}}Signature")
    if signature is None:
        return XadesVerification(valid=False, problems=["nessuna firma ds:Signature"])

    signed_info = signature.find(f"{{{DS_NS}}}SignedInfo")
    c14n_alg = signed_info.find(f"{{{DS_NS}}}CanonicalizationMethod").get("Algorithm")
    sig_alg = signed_info.find(f"{{{DS_NS}}}SignatureMethod").get("Algorithm")

    referenced_types: dict[str, str] = {}
    for ref in signed_info.findall(f"{{{DS_NS}}}Reference"):
        uri = ref.get("URI") or ""
        transforms = [t.get("Algorithm") for t in ref.findall(f"{{{DS_NS}}}Transforms/{{{DS_NS}}}Transform")]
        digest_alg = ref.find(f"{{{DS_NS}}}DigestMethod").get("Algorithm")
        expected = (ref.findtext(f"{{{DS_NS}}}DigestValue") or "").strip()
        try:
            if uri == "":
                if _ENVELOPED not in transforms:
                    problems.append("riferimento al documento senza trasformazione enveloped")
                c14n = next((t for t in transforms if t != _ENVELOPED), _C14N)
                data = _enveloped_document(etree, root, signature) if c14n == _C14N else \
                    _c14n(etree, etree.fromstring(_enveloped_document(etree, root, signature)), c14n)
            elif uri.startswith("#"):
                target = _by_id(root, uri[1:])
                if target is None:
                    problems.append(f"riferimento {uri}: elemento non trovato")
                    continue
                c14n = next((t for t in transforms if t != _ENVELOPED), _C14N)
                data = _c14n(etree, target, c14n)
                referenced_types[uri[1:]] = ref.get("Type") or ""
            else:
                problems.append(f"riferimento esterno {uri} non verificabile")
                continue
            actual = _b64(_hash(digest_alg, data, _DIGESTS))
        except ValueError as exc:
            problems.append(str(exc))
            continue
        if actual != expected:
            problems.append(f"impronta del riferimento '{uri or 'documento'}' non corrisponde: "
                            "il contenuto firmato è stato modificato")

    certs = [x509.load_der_x509_certificate(base64.b64decode("".join((c.text or "").split())))
             for c in signature.iter(f"{{{DS_NS}}}X509Certificate")]
    if not certs:
        return XadesVerification(valid=False, problems=[*problems, "nessun certificato in KeyInfo"])

    qp = signature.find(f".//{{{XADES_NS}}}QualifyingProperties")
    if qp is None:  # an older XAdES namespace — look by local name
        qp = next((el for el in signature.iter() if isinstance(el.tag, str)
                   and el.tag.endswith("}QualifyingProperties")), None)
    ns = qp.tag.split("}")[0][1:] if qp is not None else XADES_NS
    sp = qp.find(f"{{{ns}}}SignedProperties") if qp is not None else None
    signer_cert = certs[0]
    if sp is None:
        problems.append("XAdES: mancano le SignedProperties")
    else:
        if sp.get("Id") not in referenced_types:
            problems.append("XAdES: le SignedProperties non sono firmate (nessun riferimento)")
        cert_ref = sp.find(f".//{{{ns}}}SigningCertificate/{{{ns}}}Cert")
        if cert_ref is not None:
            alg = cert_ref.find(f"{{{ns}}}CertDigest/{{{DS_NS}}}DigestMethod").get("Algorithm")
            value = (cert_ref.findtext(f"{{{ns}}}CertDigest/{{{DS_NS}}}DigestValue") or "").strip()
            match = next((c for c in certs if _b64(_hash(
                alg, c.public_bytes(serialization.Encoding.DER), _DIGESTS)) == value), None)
            if match is None:
                problems.append("XAdES: SigningCertificate non corrisponde ad alcun certificato in KeyInfo")
            else:
                signer_cert = match
    key_info = signature.find(f"{{{DS_NS}}}KeyInfo")
    if key_info is not None and key_info.get("Id") not in referenced_types:
        problems.append("KeyInfo non firmato: il certificato potrebbe essere sostituito "
                        "(la politica Facturae ne chiede il riferimento)")

    value = base64.b64decode("".join((signature.findtext(f"{{{DS_NS}}}SignatureValue") or "").split()))
    try:
        public_key = signer_cert.public_key()
        if not isinstance(public_key, rsa.RSAPublicKey):
            raise ValueError("chiave non RSA")
        hash_name = _SIGNATURES.get(sig_alg)
        if hash_name is None:
            raise ValueError(f"algoritmo di firma non supportato: {sig_alg}")
        public_key.verify(value, _c14n(etree, signed_info, c14n_alg), padding.PKCS1v15(),
                          getattr(hashes, hash_name)())
    except InvalidSignature:
        problems.append("valore di firma non valido per il certificato")
    except ValueError as exc:
        problems.append(str(exc))

    policy_id = role = None
    when = None
    facturae_policy = False
    if sp is not None:
        policy_id = sp.findtext(f".//{{{ns}}}SigPolicyId/{{{ns}}}Identifier")
        policy_hash = (sp.findtext(f".//{{{ns}}}SigPolicyHash/{{{DS_NS}}}DigestValue") or "").strip()
        policy_alg = sp.find(f".//{{{ns}}}SigPolicyHash/{{{DS_NS}}}DigestMethod")
        facturae_policy = (
            (policy_id or "").strip() == FACTURAE_POLICY_ID and policy_hash == FACTURAE_POLICY_SHA1
            and policy_alg is not None and policy_alg.get("Algorithm") == _SHA1)
        role = sp.findtext(f".//{{{ns}}}ClaimedRole")
        stamp = sp.findtext(f".//{{{ns}}}SigningTime")
        if stamp:
            try:
                when = datetime.fromisoformat(stamp.strip().replace("Z", "+00:00"))
            except ValueError:
                problems.append(f"SigningTime non leggibile: {stamp}")
    return XadesVerification(
        valid=not problems, facturae_policy=facturae_policy,
        signer=signer_cert.subject.rfc4514_string(), signing_time=when, role=role,
        policy_id=(policy_id or "").strip() or None, problems=problems,
    )
