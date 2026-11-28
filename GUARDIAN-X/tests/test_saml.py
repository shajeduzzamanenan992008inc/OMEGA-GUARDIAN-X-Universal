"""SAML SP validation tests with locally signed assertions (ENT-03).

The signature block is built directly with lxml and ``cryptography`` in the
test, independently of the module's verification code path. No external IdP is
contacted; this is offline test evidence for the implemented HTTP-POST profile.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import urllib.parse
import zlib
from datetime import datetime, timedelta, timezone

import pytest

# `cryptography` and `lxml` ship only with the optional [saml] extra, and the
# base install is stdlib-only, so skip instead of failing collection.
pytest.importorskip("cryptography", reason="SAML tests need the omega-guardian-x[saml] extra")
pytest.importorskip("lxml", reason="SAML tests need the omega-guardian-x[saml] extra")

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID
from lxml import etree

from ogx import cli
from ogx.enterprise.oidc import LoginThrottle, ThrottledError
from ogx.enterprise.saml import (
    BEARER,
    EXC_C14N,
    ENVELOPED,
    POST_BINDING,
    PROTOCOL_NS,
    RSA_SHA256,
    SAML_NS,
    SHA256,
    SamlConfig,
    SamlConfigError,
    SamlReplayError,
    SamlServiceProvider,
    SamlSignatureError,
    SamlUnsupported,
    SamlValidationError,
)

DS = "http://www.w3.org/2000/09/xmldsig#"
SP_ENTITY = "https://sp.example/metadata"
IDP_ENTITY = "https://idp.example/metadata"
ACS = "http://127.0.0.1:8080/acs"
SSO = "https://idp.example/sso"
NAMEID = "urn:oasis:names:tc:SAML:2.0:nameid-format:persistent"
STATUS_OK = "urn:oasis:names:tc:SAML:2.0:status:Success"


@pytest.fixture(scope="module")
def idp_key_and_cert():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "OGX Test IdP")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=365))
        .sign(key, hashes.SHA256())
    )
    pem = certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")
    return key, pem


def _sp(pem: str, **overrides) -> SamlServiceProvider:
    config = SamlConfig(
        entity_id=SP_ENTITY, acs_url=ACS, idp_entity_id=IDP_ENTITY,
        idp_sso_url=SSO, idp_certificate_pem=pem, **overrides,
    )
    return SamlServiceProvider(config)


def _instant(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _xml(*, request_id: str | None = None, not_after: datetime | None = None,
         audience: str = SP_ENTITY, recipient: str = ACS, destination: str = ACS,
         in_response_to: str | None = None, status: str = STATUS_OK,
         assertion: bool = True, encrypted: bool = False,
         extra: str = "") -> bytes:
    now = datetime.now(timezone.utc)
    expiry = not_after or (now + timedelta(minutes=5))
    response_id = "_response" + now.strftime("%H%M%S%f")
    assertion_id = "_assertion" + now.strftime("%H%M%S%f")
    irt = f' InResponseTo="{in_response_to}"' if in_response_to else ""
    dest = f' Destination="{destination}"' if destination else ""
    confirmation_irt = f' InResponseTo="{in_response_to}"' if in_response_to else ""
    assertion_xml = ""
    if assertion:
        assertion_xml = f"""
  <saml:Assertion xmlns:saml="{SAML_NS}" ID="{assertion_id}" Version="2.0" IssueInstant="{_instant(now)}">
    <saml:Issuer>{IDP_ENTITY}</saml:Issuer>
    <saml:Subject>
      <saml:NameID Format="{NAMEID}">alice@example.com</saml:NameID>
      <saml:SubjectConfirmation Method="{BEARER}">
        <saml:SubjectConfirmationData Recipient="{recipient}"{confirmation_irt} NotOnOrAfter="{_instant(expiry)}"/>
      </saml:SubjectConfirmation>
    </saml:Subject>
    <saml:Conditions NotBefore="{_instant(now - timedelta(minutes=1))}" NotOnOrAfter="{_instant(expiry)}">
      <saml:AudienceRestriction><saml:Audience>{audience}</saml:Audience></saml:AudienceRestriction>
    </saml:Conditions>
    <saml:AuthnStatement AuthnInstant="{_instant(now)}" SessionIndex="session-1">
      <saml:AuthnContext><saml:AuthnContextClassRef>urn:oasis:names:tc:SAML:2.0:ac:classes:PasswordProtectedTransport</saml:AuthnContextClassRef></saml:AuthnContext>
    </saml:AuthnStatement>
    <saml:AttributeStatement>
      <saml:Attribute Name="email"><saml:AttributeValue>alice@example.com</saml:AttributeValue></saml:Attribute>
      <saml:Attribute Name="groups"><saml:AttributeValue>admins</saml:AttributeValue><saml:AttributeValue>devs</saml:AttributeValue></saml:Attribute>
    </saml:AttributeStatement>
  </saml:Assertion>"""
    if encrypted:
        assertion_xml = f'<saml:EncryptedAssertion xmlns:saml="{SAML_NS}"/>'
    return (
        f'<samlp:Response xmlns:samlp="{PROTOCOL_NS}" xmlns:saml="{SAML_NS}" '
        f'ID="{response_id}" Version="2.0" IssueInstant="{_instant(now)}"{dest}{irt}>'
        f"<saml:Issuer>{IDP_ENTITY}</saml:Issuer>"
        f'<samlp:Status><samlp:StatusCode Value="{status}"/></samlp:Status>'
        f"{assertion_xml}{extra}</samlp:Response>"
    ).encode("utf-8")


def _sign(root, element, key, *, uri: str | None = None,
          include_transform: bool = True, extra_transform: str | None = None) -> None:
    signature = etree.Element(f"{{{DS}}}Signature", nsmap={"ds": DS})
    signed_info = etree.SubElement(signature, f"{{{DS}}}SignedInfo")
    canonicalization = etree.SubElement(signed_info, f"{{{DS}}}CanonicalizationMethod")
    canonicalization.set("Algorithm", EXC_C14N)
    method = etree.SubElement(signed_info, f"{{{DS}}}SignatureMethod")
    method.set("Algorithm", RSA_SHA256)
    reference = etree.SubElement(signed_info, f"{{{DS}}}Reference")
    reference.set("URI", uri if uri is not None else "#" + element.get("ID"))
    transforms = etree.SubElement(reference, f"{{{DS}}}Transforms")
    enveloped = etree.SubElement(transforms, f"{{{DS}}}Transform")
    enveloped.set("Algorithm", ENVELOPED)
    if include_transform:
        c14n = etree.SubElement(transforms, f"{{{DS}}}Transform")
        c14n.set("Algorithm", EXC_C14N)
    if extra_transform:
        extra = etree.SubElement(transforms, f"{{{DS}}}Transform")
        extra.set("Algorithm", extra_transform)
    digest_method = etree.SubElement(reference, f"{{{DS}}}DigestMethod")
    digest_method.set("Algorithm", SHA256)
    digest_value = etree.SubElement(reference, f"{{{DS}}}DigestValue")
    signature_value = etree.SubElement(signature, f"{{{DS}}}SignatureValue")
    element.insert(1, signature)

    clone = copy.deepcopy(element)
    for candidate in clone.findall(f"{{{DS}}}Signature"):
        clone.remove(candidate)
    canonical = etree.tostring(clone, method="c14n", exclusive=True)
    digest_value.text = base64.b64encode(hashlib.sha256(canonical).digest()).decode("ascii")
    signed_info_bytes = etree.tostring(signed_info, method="c14n", exclusive=True)
    signature_value.text = base64.b64encode(
        key.sign(signed_info_bytes, padding.PKCS1v15(), hashes.SHA256())
    ).decode("ascii")


def _signed_response(key, *, sign: str = "assertion", uri: str | None = None,
                     signing: dict | None = None, **kwargs) -> bytes:
    raw = _xml(**kwargs)
    root = etree.fromstring(raw)
    if sign == "assertion":
        assertion = root.find(f"{{{SAML_NS}}}Assertion")
        _sign(root, assertion, key, uri=uri, **(signing or {}))
    elif sign == "response":
        _sign(root, root, key, uri=uri, **(signing or {}))
    return etree.tostring(root)


def _encode(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


# ------------------------------------------------------------------ happy path
def test_signed_assertion_is_accepted_with_attributes(idp_key_and_cert):
    key, pem = idp_key_and_cert
    sp = _sp(pem)
    start = sp.begin_login(relay_state="state-1")
    response = _signed_response(
        key, request_id=start.request_id, in_response_to=start.request_id,
        destination=ACS, recipient=ACS,
    )
    identity = sp.complete_login(_encode(response), relay_state="state-1")
    assert identity.subject == "alice@example.com"
    assert identity.issuer == IDP_ENTITY
    assert identity.audience == SP_ENTITY
    assert identity.session_index == "session-1"
    assert identity.attributes["email"] == ["alice@example.com"]
    assert identity.attributes["groups"] == ["admins", "devs"]


def test_signed_response_with_whole_document_reference(idp_key_and_cert):
    key, pem = idp_key_and_cert
    sp = _sp(pem)
    response = _signed_response(key, sign="response", uri="")
    identity = sp.complete_login(_encode(response))
    assert identity.subject == "alice@example.com"


def test_authn_request_is_deflated_and_carries_the_contract(idp_key_and_cert):
    _key, pem = idp_key_and_cert
    sp = _sp(pem)
    start = sp.begin_login(relay_state="opaque")
    query = {
        key: values[0]
        for key, values in urllib.parse.parse_qs(
            urllib.parse.urlsplit(start.url).query).items()
    }
    assert query["RelayState"] == "opaque"
    compressed = base64.b64decode(query["SAMLRequest"])
    xml = zlib.decompress(compressed, -15)
    root = etree.fromstring(xml)
    assert root.tag == f"{{{PROTOCOL_NS}}}AuthnRequest"
    assert root.get("ID") == start.request_id
    assert root.get("AssertionConsumerServiceURL") == ACS
    assert root.get("ProtocolBinding") == POST_BINDING
    assert root.find(f"{{{SAML_NS}}}Issuer").text == SP_ENTITY


# ---------------------------------------------------------------- attack paths
def test_unsigned_response_is_refused(idp_key_and_cert):
    _key, pem = idp_key_and_cert
    sp = _sp(pem)
    with pytest.raises(SamlSignatureError, match="unsigned"):
        sp.complete_login(_encode(_xml()))


def test_tampered_assertion_breaks_the_digest(idp_key_and_cert):
    key, pem = idp_key_and_cert
    sp = _sp(pem)
    response = _signed_response(key)
    tampered = response.replace(b"alice@example.com", b"mallory@example.com")
    with pytest.raises(SamlSignatureError):
        sp.complete_login(_encode(tampered))


def test_wrong_signature_key_is_refused(idp_key_and_cert):
    _key, pem = idp_key_and_cert
    attacker_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    sp = _sp(pem)
    response = _signed_response(attacker_key)
    with pytest.raises(SamlSignatureError):
        sp.complete_login(_encode(response))


def test_expired_conditions_are_refused(idp_key_and_cert):
    key, pem = idp_key_and_cert
    sp = _sp(pem, clock_skew_seconds=0)
    response = _signed_response(
        key, not_after=datetime.now(timezone.utc) - timedelta(seconds=5))
    with pytest.raises(SamlValidationError, match="expired"):
        sp.complete_login(_encode(response))


def test_wrong_audience_recipient_and_destination(idp_key_and_cert):
    key, pem = idp_key_and_cert
    sp = _sp(pem)
    with pytest.raises(SamlValidationError, match="Audience"):
        sp.complete_login(_encode(_signed_response(key, audience="https://other.example")))
    with pytest.raises(SamlValidationError, match="Recipient"):
        sp.complete_login(_encode(_signed_response(key, recipient="https://evil.example/acs")))
    with pytest.raises(SamlValidationError, match="Destination"):
        sp.complete_login(_encode(_signed_response(key, destination="https://evil.example/acs")))


def test_in_response_to_must_match_a_pending_request(idp_key_and_cert):
    key, pem = idp_key_and_cert
    sp = _sp(pem)
    response = _signed_response(key, in_response_to="_unknown_request")
    with pytest.raises(SamlValidationError, match="pending"):
        sp.complete_login(_encode(response))


def test_relay_state_mismatch_is_refused(idp_key_and_cert):
    key, pem = idp_key_and_cert
    sp = _sp(pem)
    start = sp.begin_login(relay_state="expected")
    response = _signed_response(key, in_response_to=start.request_id)
    with pytest.raises(SamlValidationError, match="RelayState"):
        sp.complete_login(_encode(response), relay_state="attacker")


def test_assertion_replay_is_refused(idp_key_and_cert):
    key, pem = idp_key_and_cert
    sp = _sp(pem)
    response = _encode(_signed_response(key))
    sp.complete_login(response)
    with pytest.raises(SamlReplayError):
        sp.complete_login(response)


def test_doctype_and_entity_declarations_are_refused(idp_key_and_cert):
    _key, pem = idp_key_and_cert
    sp = _sp(pem)
    payload = (
        b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b'<samlp:Response xmlns:samlp="' + PROTOCOL_NS.encode() + b'"/>'
    )
    with pytest.raises(SamlValidationError, match="DTD"):
        sp.complete_login(_encode(payload))


def test_status_failure_and_encrypted_assertion_are_refused(idp_key_and_cert):
    key, pem = idp_key_and_cert
    sp = _sp(pem)
    failed = _signed_response(
        key, status="urn:oasis:names:tc:SAML:2.0:status:Requester")
    with pytest.raises(SamlValidationError, match="not successful"):
        sp.complete_login(_encode(failed))
    encrypted = _xml(assertion=False, encrypted=True)
    with pytest.raises(SamlUnsupported):
        sp.complete_login(_encode(encrypted))


def test_unsupported_transform_is_refused(idp_key_and_cert):
    key, pem = idp_key_and_cert
    sp = _sp(pem)
    response = _signed_response(
        key, signing={"extra_transform": "http://www.w3.org/2000/09/xmldsig#base64"})
    with pytest.raises(SamlSignatureError, match="transform"):
        sp.complete_login(_encode(response))


def test_repeated_failures_are_throttled(idp_key_and_cert):
    _key, pem = idp_key_and_cert
    clock = {"now": 100.0}
    throttle = LoginThrottle(max_failures=2, window_seconds=60, lockout_seconds=60,
                             clock=lambda: clock["now"])
    sp = SamlServiceProvider(_sp(pem).config, throttle=throttle)
    for _ in range(2):
        with pytest.raises(SamlSignatureError):
            sp.complete_login(_encode(_xml()))
    with pytest.raises(ThrottledError):
        sp.complete_login(_encode(_xml()))


def test_cli_verifies_saml_response(idp_key_and_cert, tmp_path, monkeypatch, capsys):
    key, pem = idp_key_and_cert
    monkeypatch.setenv("OGX_HOME", str(tmp_path / "home"))
    response = _signed_response(key)
    (tmp_path / "response.b64").write_text(_encode(response), encoding="utf-8")
    (tmp_path / "idp.pem").write_text(pem, encoding="utf-8")
    (tmp_path / "config.json").write_text(json.dumps({
        "entity_id": SP_ENTITY, "acs_url": ACS, "idp_entity_id": IDP_ENTITY,
        "idp_sso_url": SSO, "idp_certificate_file": str(tmp_path / "idp.pem"),
    }), encoding="utf-8")
    assert cli.main([
        "enterprise", "saml-verify",
        "--config", str(tmp_path / "config.json"),
        "--response", str(tmp_path / "response.b64"),
    ]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["subject"] == "alice@example.com"
    assert payload["issuer"] == IDP_ENTITY


def test_configuration_validation(idp_key_and_cert):
    _key, pem = idp_key_and_cert
    with pytest.raises(SamlConfigError):
        SamlConfig(entity_id=SP_ENTITY, acs_url="https://sp.example/acs",
                   idp_entity_id=IDP_ENTITY, idp_sso_url=SSO,
                   idp_certificate_pem="not a certificate")
    with pytest.raises(ValueError):
        SamlConfig(entity_id=SP_ENTITY, acs_url="http://sp.example/acs",
                   idp_entity_id=IDP_ENTITY, idp_sso_url=SSO,
                   idp_certificate_pem=pem)
    with pytest.raises(ValueError):
        SamlConfig(entity_id=SP_ENTITY, acs_url=ACS, idp_entity_id=IDP_ENTITY,
                   idp_sso_url=SSO, idp_certificate_pem=pem,
                   clock_skew_seconds=3600)
