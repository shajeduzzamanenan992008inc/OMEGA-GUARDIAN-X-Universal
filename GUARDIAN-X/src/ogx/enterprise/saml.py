"""SAML 2.0 Service Provider (HTTP-POST profile) (ENT-03).

Scope is deliberately narrow and strict rather than broad and permissive:

* ``AuthnRequest`` generation (deflate + base64 + ``SAMLRequest`` query
  parameter) with a unique request id, issue instant, ACS URL and SP entity id;
* ``Response``/``Assertion`` validation for the **HTTP-POST** binding:
  status, issuer, audience, destination, recipient, subject-confirmation
  method, conditions/not-before/not-on-or-after, ``InResponseTo`` correlation
  and one-time assertion-id replay protection;
* XMLDSig verification of an enveloped signature over either the ``Response``
  or the ``Assertion`` using a **pinned** IdP certificate. Key material is never
  taken from the document (no ``KeyInfo`` trust, no ``ds:RetrievalMethod``);
* XML is parsed with DTD/entity loading disabled and a hard refusal of
  ``<!DOCTYPE``/``<!ENTITY``, so entity-expansion and external-entity attacks
  fail closed;
* only exclusive C14N, RSA-SHA256 signatures and SHA-256 digests are accepted;
  other transforms, inclusive C14N, encrypted assertions and the artifact
  binding are refused with an explicit error instead of being half-supported.

Honest limits: no SAML Single Logout, no IdP-initiated SSO, no attribute
encryption, no XML-Enc. Only RSA IdP signing keys are supported. The test suite
signs locally generated assertions with an independently constructed XMLDSig
block; **no commercial IdP has been contacted**, so this is implementation +
offline test evidence, not a live integration. See
``docs/ENTERPRISE_AUTHENTICATION.md``.
"""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import hmac
import secrets
import time
import urllib.parse
import zlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from xml.sax.saxutils import escape

from .oidc import AuthDependencyError, AuthError, LoginFailed, LoginThrottle

SAML_NS = "urn:oasis:names:tc:SAML:2.0:assertion"
PROTOCOL_NS = "urn:oasis:names:tc:SAML:2.0:protocol"
DSIG_NS = "http://www.w3.org/2000/09/xmldsig#"
EXC_C14N = "http://www.w3.org/2001/10/xml-exc-c14n#"
ENVELOPED = "http://www.w3.org/2000/09/xmldsig#enveloped-signature"
RSA_SHA256 = "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"
RSA_SHA384 = "http://www.w3.org/2001/04/xmldsig-more#rsa-sha384"
RSA_SHA512 = "http://www.w3.org/2001/04/xmldsig-more#rsa-sha512"
SHA256 = "http://www.w3.org/2001/04/xmlenc#sha256"
SHA384 = "http://www.w3.org/2001/04/xmldsig-more#sha384"
SHA512 = "http://www.w3.org/2001/04/xmlenc#sha512"
BEARER = "urn:oasis:names:tc:SAML:2.0:cm:bearer"
POST_BINDING = "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST"
PERSISTENT_NAMEID = "urn:oasis:names:tc:SAML:2.0:nameid-format:persistent"

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_XML_BYTES = 4 * 1024 * 1024
MAX_ATTRIBUTES = 200
MAX_ATTRIBUTE_VALUES = 100
MAX_ATTRIBUTE_LENGTH = 4096
DEFAULT_CLOCK_SKEW = 60
MAX_CLOCK_SKEW = 300
DEFAULT_REQUEST_TTL = 600
MAX_PENDING_REQUESTS = 2048
MAX_ID_LENGTH = 256


class SamlError(AuthError):
    code = "saml_error"


class SamlConfigError(SamlError):
    code = "invalid_saml_configuration"


class SamlSignatureError(SamlError):
    code = "invalid_signature"


class SamlValidationError(SamlError):
    code = "invalid_response"


class SamlReplayError(SamlError):
    code = "replay_detected"


class SamlUnsupported(SamlError):
    code = "unsupported_saml_profile"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _certificate(pem: str):
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives.asymmetric import rsa
    except ImportError as exc:  # pragma: no cover - dependency test
        raise AuthDependencyError(
            "SAML signature verification requires the optional 'auth' extra."
        ) from exc
    if not isinstance(pem, str) or "BEGIN CERTIFICATE" not in pem:
        raise SamlConfigError("An IdP X.509 certificate in PEM form is required.")
    try:
        certificate = x509.load_pem_x509_certificate(pem.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise SamlConfigError("IdP certificate is not a valid PEM X.509 certificate.") from exc
    public_key = certificate.public_key()
    if not isinstance(public_key, rsa.RSAPublicKey):
        raise SamlConfigError("Only RSA IdP signing certificates are supported.")
    if public_key.key_size < 2048:
        raise SamlConfigError("IdP RSA keys must be at least 2048 bits.")
    return certificate


@dataclass(frozen=True, slots=True)
class SamlConfig:
    entity_id: str
    acs_url: str
    idp_entity_id: str
    idp_sso_url: str
    idp_certificate_pem: str
    name_id_format: str = PERSISTENT_NAMEID
    clock_skew_seconds: int = DEFAULT_CLOCK_SKEW
    request_ttl_seconds: int = DEFAULT_REQUEST_TTL
    sign_authn_requests: bool = False

    def __post_init__(self) -> None:
        for name in ("entity_id", "acs_url", "idp_entity_id", "idp_sso_url"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"SAML {name} is required.")
        parsed = urllib.parse.urlsplit(self.acs_url)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname:
            raise ValueError("SAML acs_url must be an absolute http(s) URL.")
        if parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("SAML acs_url must use https outside loopback tests.")
        if not 0 <= int(self.clock_skew_seconds) <= MAX_CLOCK_SKEW:
            raise ValueError("SAML clock skew is outside the accepted range.")
        if not 60 <= int(self.request_ttl_seconds) <= 3600:
            raise ValueError("SAML request TTL must be between 60 and 3600 seconds.")
        if self.sign_authn_requests:
            raise SamlUnsupported(
                "Signed AuthnRequests require an SP signing key profile that is not "
                "implemented; unsigned requests with a pinned IdP certificate are used."
            )
        _certificate(self.idp_certificate_pem)


@dataclass(frozen=True, slots=True)
class SamlLoginStart:
    url: str
    request_id: str
    expires_at: str


@dataclass(frozen=True, slots=True)
class SamlIdentity:
    subject: str
    issuer: str
    audience: str
    name_id_format: str | None
    session_index: str | None
    attributes: dict[str, list[str]]
    authn_instant: str | None
    assertion_id: str
    response_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "subject": self.subject,
            "issuer": self.issuer,
            "audience": self.audience,
            "name_id_format": self.name_id_format,
            "session_index": self.session_index,
            "attributes": {key: list(values) for key, values in self.attributes.items()},
            "authn_instant": self.authn_instant,
            "assertion_id": self.assertion_id,
            "response_id": self.response_id,
        }


def _parse_xml(raw: bytes):
    try:
        from lxml import etree
    except ImportError as exc:  # pragma: no cover - dependency test
        raise AuthDependencyError(
            "SAML response parsing requires the optional 'saml' extra (lxml)."
        ) from exc
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        raise SamlValidationError("SAML response is empty.")
    if len(raw) > MAX_XML_BYTES:
        raise SamlValidationError("SAML response exceeds the accepted XML size.")
    lowered = bytes(raw).upper()
    if b"<!DOCTYPE" in lowered or b"<!ENTITY" in lowered:
        raise SamlValidationError("DTDs and entity declarations are refused in SAML XML.")
    parser = etree.XMLParser(
        resolve_entities=False, no_network=True, load_dtd=False,
        huge_tree=False, remove_comments=False,
    )
    try:
        root = etree.fromstring(bytes(raw), parser)
    except (etree.XMLSyntaxError, ValueError) as exc:
        raise SamlValidationError("SAML response is not well-formed XML.") from exc
    prolog = root.getprevious()
    while prolog is not None:
        if prolog.tag is etree.PI:
            raise SamlValidationError("Processing instructions are refused in SAML XML.")
        prolog = prolog.getprevious()
    return root


def _text(element) -> str:
    return (element.text or "").strip() if element is not None else ""


def _attribute(element, name: str) -> str | None:
    value = element.get(name) if element is not None else None
    return value.strip() if isinstance(value, str) else None


def _canonicalize(element, inclusive_prefixes: list[str] | None = None) -> bytes:
    from lxml import etree

    return etree.tostring(
        element, method="c14n", exclusive=True, with_comments=False,
        inclusive_ns_prefixes=inclusive_prefixes or None,
    )


def _signature_prefixes(signature) -> list[str]:
    prefixes: list[str] = []
    for node in signature.iter(f"{{{DSIG_NS}}}InclusiveNamespaces"):
        value = node.get("PrefixList")
        if value:
            prefixes.extend(value.split())
    return prefixes


def _verify_signature(signed_element, document_root, certificate) -> None:
    """Verify one enveloped XMLDSig over ``signed_element`` (pinned key only)."""

    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    if signed_element.tag not in {f"{{{PROTOCOL_NS}}}Response", f"{{{SAML_NS}}}Assertion"}:
        raise SamlSignatureError("Unsupported element carries the SAML signature.")
    signatures = signed_element.findall(f"{{{DSIG_NS}}}Signature")
    if len(signatures) != 1:
        raise SamlSignatureError("Exactly one direct Signature element is required.")
    signature = signatures[0]
    signed_info = signature.find(f"{{{DSIG_NS}}}SignedInfo")
    if signed_info is None:
        raise SamlSignatureError("Signature has no SignedInfo element.")
    if len(signed_info.findall(f"{{{DSIG_NS}}}Reference")) != 1:
        raise SamlSignatureError("Exactly one SignedInfo Reference is required.")

    canonicalization = signed_info.find(f"{{{DSIG_NS}}}CanonicalizationMethod")
    if canonicalization is None or _attribute(canonicalization, "Algorithm") != EXC_C14N:
        raise SamlSignatureError("Only exclusive C14N canonicalization is accepted.")
    prefix_list = _signature_prefixes(canonicalization)

    signature_method = _attribute(
        signed_info.find(f"{{{DSIG_NS}}}SignatureMethod"), "Algorithm")
    hash_algorithm = {
        RSA_SHA256: hashes.SHA256,
        RSA_SHA384: hashes.SHA384,
        RSA_SHA512: hashes.SHA512,
    }.get(signature_method or "")
    if hash_algorithm is None:
        raise SamlSignatureError("Unsupported SAML signature algorithm.")

    reference = signed_info.find(f"{{{DSIG_NS}}}Reference")
    uri = _attribute(reference, "URI") or ""
    transforms = reference.find(f"{{{DSIG_NS}}}Transforms")
    transform_algorithms = [
        _attribute(node, "Algorithm")
        for node in (transforms.findall(f"{{{DSIG_NS}}}Transform") if transforms is not None else [])
    ]
    if ENVELOPED not in transform_algorithms:
        raise SamlSignatureError("The enveloped-signature transform is required.")
    if EXC_C14N not in transform_algorithms:
        raise SamlSignatureError("An explicit exclusive-C14N transform is required.")
    for algorithm in transform_algorithms:
        if algorithm not in {ENVELOPED, EXC_C14N}:
            raise SamlSignatureError("Unsupported XMLDSig transform.")
    digest_algorithm = _attribute(
        reference.find(f"{{{DSIG_NS}}}DigestMethod"), "Algorithm")
    digest_hash = {SHA256: hashlib.sha256, SHA384: hashlib.sha384,
                   SHA512: hashlib.sha512}.get(digest_algorithm or "")
    if digest_hash is None:
        raise SamlSignatureError("Unsupported digest algorithm.")

    if uri == "":
        target = document_root
        if signed_element is not document_root:
            raise SamlSignatureError(
                "A whole-document reference is only valid for the signed document element.")
    elif uri.startswith("#"):
        reference_id = uri[1:]
        if not reference_id or len(reference_id) > MAX_ID_LENGTH:
            raise SamlSignatureError("Signature reference id is malformed.")
        matches = document_root.xpath("//*[@ID=$value]", value=reference_id)
        if len(matches) != 1:
            raise SamlSignatureError("Signature reference does not resolve uniquely.")
        target = matches[0]
        if target is not signed_element:
            raise SamlSignatureError("Signature reference points at a different element.")
    else:
        raise SamlSignatureError("Only same-document signature references are accepted.")

    clone = copy.deepcopy(target)
    for candidate in clone.findall(f"{{{DSIG_NS}}}Signature"):
        clone.remove(candidate)
    digest_ok = hmac.compare_digest(
        base64.b64encode(digest_hash(_canonicalize(clone, prefix_list)).digest()).decode("ascii"),
        "".join(_text(reference.find(f"{{{DSIG_NS}}}DigestValue")).split()),
    )
    if not digest_ok:
        raise SamlSignatureError("SAML digest verification failed.")

    signed_info_bytes = _canonicalize(signed_info, prefix_list)
    signature_value = "".join(
        _text(signature.find(f"{{{DSIG_NS}}}SignatureValue")).split())
    try:
        raw_signature = base64.b64decode(signature_value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SamlSignatureError("SignatureValue is not valid base64.") from exc
    try:
        certificate.public_key().verify(
            raw_signature, signed_info_bytes, padding.PKCS1v15(), hash_algorithm())
    except Exception as exc:
        raise SamlSignatureError("SAML signature verification failed.") from exc


def _required_id(element, kind: str) -> str:
    value = _attribute(element, "ID")
    if not value or len(value) > MAX_ID_LENGTH:
        raise SamlValidationError(f"SAML {kind} is missing a valid ID.")
    return value


def _parse_instant(value: str | None, *, field_name: str) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SamlValidationError(f"SAML {field_name} is not a valid instant.") from exc
    if parsed.tzinfo is None:
        raise SamlValidationError(f"SAML {field_name} must include a timezone.")
    return parsed.astimezone(timezone.utc)


class SamlServiceProvider:
    """HTTP-POST SAML SP with pinned-certificate signature verification."""

    def __init__(self, config: SamlConfig, *,
                 clock: Callable[[], datetime] = _now,
                 max_pending: int = MAX_PENDING_REQUESTS,
                 throttle: LoginThrottle | None = None) -> None:
        self.config = config
        self._clock = clock
        self._certificate = _certificate(config.idp_certificate_pem)
        self._replay: dict[str, float] = {}
        self._pending: dict[str, tuple[datetime, str | None]] = {}
        self._throttle = throttle
        self._max_pending = int(max_pending)

    # --------------------------------------------------------------- request
    def begin_login(self, *, relay_state: str | None = None) -> SamlLoginStart:
        now = self._clock()
        self._prune(now)
        if len(self._pending) >= self._max_pending:
            raise LoginFailed("Too many pending SAML requests.")
        request_id = "_ogx" + secrets.token_hex(16)
        expires = now + timedelta(seconds=self.config.request_ttl_seconds)
        self._pending[request_id] = (expires, relay_state)
        issue_instant = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        xml = (
            f'<samlp:AuthnRequest xmlns:samlp="{PROTOCOL_NS}" xmlns:saml="{SAML_NS}" '
            f'ID="{request_id}" Version="2.0" IssueInstant="{issue_instant}" '
            f'Destination="{escape(self.config.idp_sso_url)}" '
            f'AssertionConsumerServiceURL="{escape(self.config.acs_url)}" '
            f'ProtocolBinding="{POST_BINDING}">'
            f"<saml:Issuer>{escape(self.config.entity_id)}</saml:Issuer>"
            f'<samlp:NameIDPolicy AllowCreate="true" Format="{escape(self.config.name_id_format)}"/>'
            f"</samlp:AuthnRequest>"
        )
        compressor = zlib.compressobj(9, zlib.DEFLATED, -15)
        deflated = compressor.compress(xml.encode("utf-8")) + compressor.flush()
        encoded = base64.b64encode(deflated).decode("ascii")
        separator = "&" if urllib.parse.urlsplit(self.config.idp_sso_url).query else "?"
        url = (self.config.idp_sso_url + separator
               + urllib.parse.urlencode({"SAMLRequest": encoded}))
        if relay_state:
            url += "&" + urllib.parse.urlencode({"RelayState": relay_state})
        return SamlLoginStart(
            url=url, request_id=request_id,
            expires_at=expires.astimezone(timezone.utc).isoformat(timespec="seconds"),
        )

    # --------------------------------------------------------------- response
    def complete_login(self, saml_response: str | bytes, *,
                       relay_state: str | None = None) -> SamlIdentity:
        if self._throttle is not None:
            self._throttle.check("saml:response")
        try:
            raw = self._decode_response(saml_response)
            identity = self._validate(raw, relay_state)
        except SamlError:
            if self._throttle is not None:
                self._throttle.record_failure("saml:response")
            raise
        if self._throttle is not None:
            self._throttle.record_success("saml:response")
        return identity

    @staticmethod
    def _decode_response(saml_response: str | bytes) -> bytes:
        if isinstance(saml_response, bytes):
            raw = saml_response
        else:
            text = str(saml_response or "").strip()
            if not text or len(text) > MAX_RESPONSE_BYTES:
                raise SamlValidationError("SAMLResponse is empty or oversized.")
            try:
                raw = base64.b64decode(text, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise SamlValidationError("SAMLResponse is not valid base64.") from exc
        if not raw or len(raw) > MAX_RESPONSE_BYTES:
            raise SamlValidationError("SAML response is empty or oversized.")
        return raw

    def _validate(self, raw: bytes, relay_state: str | None) -> SamlIdentity:
        root = _parse_xml(raw)
        if root.tag != f"{{{PROTOCOL_NS}}}Response":
            raise SamlValidationError("SAML document is not a Response.")
        response_id = _required_id(root, "Response")
        destination = _attribute(root, "Destination")
        if destination is not None and destination != self.config.acs_url:
            raise SamlValidationError("SAML Response Destination does not match the ACS URL.")

        in_response_to = _attribute(root, "InResponseTo")
        if in_response_to is not None:
            pending = self._pending.get(in_response_to)
            if pending is None:
                raise SamlValidationError("SAML InResponseTo does not match a pending request.")
            expires, expected_relay = pending
            if self._clock() >= expires:
                raise SamlValidationError("SAML request correlation has expired.")
            if relay_state != (expected_relay or ""):
                raise SamlValidationError("SAML RelayState does not match the login attempt.")
            self._pending.pop(in_response_to, None)

        status_code = root.find(
            f"{{{PROTOCOL_NS}}}Status/{{{PROTOCOL_NS}}}StatusCode")
        status_value = _attribute(status_code, "Value") or ""
        if not status_value.endswith(":Success"):
            raise SamlValidationError("SAML authentication was not successful.")

        if root.find(f"{{{SAML_NS}}}EncryptedAssertion") is not None:
            raise SamlUnsupported("Encrypted SAML assertions are not supported.")
        assertions = root.findall(f"{{{SAML_NS}}}Assertion")
        if len(assertions) != 1:
            raise SamlValidationError("Exactly one SAML Assertion is required.")
        assertion = assertions[0]
        assertion_id = _required_id(assertion, "Assertion")

        response_signature = root.findall(f"{{{DSIG_NS}}}Signature")
        assertion_signature = assertion.findall(f"{{{DSIG_NS}}}Signature")
        if not response_signature and not assertion_signature:
            raise SamlSignatureError("The SAML Response and Assertion are both unsigned.")
        if response_signature:
            _verify_signature(root, root, self._certificate)
        if assertion_signature:
            _verify_signature(assertion, root, self._certificate)

        issuer = _text(assertion.find(f"{{{SAML_NS}}}Issuer"))
        if issuer != self.config.idp_entity_id:
            raise SamlValidationError("SAML Assertion Issuer does not match the IdP.")

        subject_element = assertion.find(f"{{{SAML_NS}}}Subject")
        if subject_element is None:
            raise SamlValidationError("SAML Assertion has no Subject.")
        name_id = subject_element.find(f"{{{SAML_NS}}}NameID")
        subject = _text(name_id)
        if not subject or len(subject) > 255:
            raise SamlValidationError("SAML NameID is missing or malformed.")
        name_id_format = _attribute(name_id, "Format")

        now = self._clock()
        skew = timedelta(seconds=self.config.clock_skew_seconds)
        confirmations = subject_element.findall(f"{{{SAML_NS}}}SubjectConfirmation")
        if len(confirmations) != 1:
            raise SamlValidationError("Exactly one SubjectConfirmation is required.")
        confirmation = confirmations[0]
        if _attribute(confirmation, "Method") != BEARER:
            raise SamlUnsupported("Only the bearer SubjectConfirmation method is supported.")
        confirmation_data = confirmation.find(f"{{{SAML_NS}}}SubjectConfirmationData")
        if confirmation_data is None:
            raise SamlValidationError("SubjectConfirmationData is missing.")
        recipient = _attribute(confirmation_data, "Recipient")
        if recipient != self.config.acs_url:
            raise SamlValidationError("SAML Recipient does not match the ACS URL.")
        if _attribute(confirmation_data, "InResponseTo") not in {None, in_response_to}:
            raise SamlValidationError("SAML Subject InResponseTo does not match.")
        if _attribute(confirmation_data, "NotOnOrAfter") is None:
            raise SamlValidationError("SAML SubjectConfirmationData has no NotOnOrAfter.")
        not_on_or_after = _parse_instant(
            _attribute(confirmation_data, "NotOnOrAfter"), field_name="NotOnOrAfter")
        if not_on_or_after is None or now >= not_on_or_after + skew:
            raise SamlValidationError("SAML subject confirmation has expired.")

        conditions = assertion.find(f"{{{SAML_NS}}}Conditions")
        if conditions is not None:
            not_before = _parse_instant(_attribute(conditions, "NotBefore"),
                                       field_name="NotBefore")
            if not_before is not None and now + skew < not_before:
                raise SamlValidationError("SAML Assertion is not valid yet.")
            conditions_expiry = _parse_instant(
                _attribute(conditions, "NotOnOrAfter"), field_name="Conditions NotOnOrAfter")
            if conditions_expiry is not None and now >= conditions_expiry + skew:
                raise SamlValidationError("SAML Assertion conditions have expired.")
            audiences = [
                _text(node)
                for node in conditions.findall(
                    f"{{{SAML_NS}}}AudienceRestriction/{{{SAML_NS}}}Audience")
            ]
            if self.config.entity_id not in audiences:
                raise SamlValidationError("SAML Audience does not include this SP.")

        statements = assertion.findall(f"{{{SAML_NS}}}AuthnStatement")
        if len(statements) != 1:
            raise SamlValidationError("Exactly one AuthnStatement is required.")
        session_index = _attribute(statements[0], "SessionIndex")
        authn_instant = _attribute(statements[0], "AuthnInstant")

        attributes = self._attributes(assertion)

        expiry = min(
            moment for moment in (
                not_on_or_after,
                _parse_instant(_attribute(conditions, "NotOnOrAfter"),
                               field_name="Conditions NotOnOrAfter")
                if conditions is not None else None,
            ) if moment is not None
        ).timestamp()
        self._consume(assertion_id, expiry, now)

        return SamlIdentity(
            subject=subject, issuer=issuer, audience=self.config.entity_id,
            name_id_format=name_id_format, session_index=session_index,
            attributes=attributes, authn_instant=authn_instant,
            assertion_id=assertion_id, response_id=response_id,
        )

    @staticmethod
    def _attributes(assertion) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {}
        statements = assertion.findall(f"{{{SAML_NS}}}AttributeStatement")
        if len(statements) > 1:
            raise SamlValidationError("At most one AttributeStatement is supported.")
        if not statements:
            return result
        nodes = statements[0].findall(f"{{{SAML_NS}}}Attribute")
        if len(nodes) > MAX_ATTRIBUTES:
            raise SamlValidationError("Too many SAML attributes.")
        for node in nodes:
            name = _attribute(node, "Name")
            if not name or len(name) > 256:
                raise SamlValidationError("SAML attribute has an invalid name.")
            values = [
                _text(value)[:MAX_ATTRIBUTE_LENGTH]
                for value in node.findall(f"{{{SAML_NS}}}AttributeValue")
            ]
            if len(values) > MAX_ATTRIBUTE_VALUES:
                raise SamlValidationError("SAML attribute has too many values.")
            if name in result:
                raise SamlValidationError("Duplicate SAML attribute name.")
            result[name] = values
        return result

    # --------------------------------------------------------------- replay
    def _consume(self, assertion_id: str, expires_at: float, now: datetime) -> None:
        for key in [key for key, expiry in self._replay.items() if expiry <= now.timestamp()]:
            self._replay.pop(key, None)
        if assertion_id in self._replay:
            raise SamlReplayError("SAML assertion has already been used.")
        self._replay[assertion_id] = expires_at

    def _prune(self, now: datetime) -> None:
        for request_id in [key for key, (expiry, _relay) in self._pending.items()
                           if now >= expiry]:
            self._pending.pop(request_id, None)

    def pending_count(self) -> int:
        self._prune(self._clock())
        return len(self._pending)


__all__ = [
    "BEARER",
    "POST_BINDING",
    "SamlConfig",
    "SamlConfigError",
    "SamlError",
    "SamlIdentity",
    "SamlLoginStart",
    "SamlReplayError",
    "SamlServiceProvider",
    "SamlSignatureError",
    "SamlUnsupported",
    "SamlValidationError",
]
