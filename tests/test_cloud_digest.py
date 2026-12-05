"""Digest authentication for the cloud SIP proxy (RFC 2617 / RFC 3261 §22)."""
from custom_components.doorentry.cloud import authorization_header, parse_challenge


def test_parse_challenge():
    challenge = parse_challenge(
        'Digest realm="1234567.bs.iotleg.com", nonce="abc,def", algorithm=MD5, qop="auth,auth-int", opaque="xyz"'
    )
    assert challenge == {
        "realm": "1234567.bs.iotleg.com",
        "nonce": "abc,def",
        "algorithm": "MD5",
        "qop": "auth,auth-int",
        "opaque": "xyz",
    }


def test_rfc2617_example_with_qop():
    header = authorization_header(
        {"realm": "testrealm@host.com", "nonce": "dcd98b7102dd2f0e8b11d0f600bfb0c093",
         "qop": "auth,auth-int", "opaque": "5ccc069c403ebaf9f0171e9517f40e41"},
        method="GET", uri="/dir/index.html", username="Mufasa", password="Circle Of Life",
        cnonce="0a4f113b", nc=1,
    )
    assert header.startswith("Digest ")
    assert 'response="6629fae49393a05397450978507c4ef1"' in header
    assert "qop=auth," in header
    assert "nc=00000001" in header
    assert 'cnonce="0a4f113b"' in header
    assert 'opaque="5ccc069c403ebaf9f0171e9517f40e41"' in header
    assert 'username="Mufasa"' in header
    assert 'uri="/dir/index.html"' in header


def test_without_qop_uses_rfc2069_response():
    # response = MD5(HA1:nonce:HA2), no nc/cnonce
    header = authorization_header(
        {"realm": "r", "nonce": "n"}, method="REGISTER", uri="sip:r", username="u", password="p",
    )
    assert "qop" not in header
    assert "cnonce" not in header
    assert 'response="' in header
    import hashlib
    ha1 = hashlib.md5(b"u:r:p").hexdigest()
    ha2 = hashlib.md5(b"REGISTER:sip:r").hexdigest()
    assert f'response="{hashlib.md5(f"{ha1}:n:{ha2}".encode()).hexdigest()}"' in header
    assert "algorithm=MD5" in header


def test_ha1_shortcut_matches_password():
    import hashlib
    ha1 = hashlib.md5(b"u:r:p").hexdigest()
    by_password = authorization_header({"realm": "r", "nonce": "n"}, method="REGISTER", uri="sip:r",
                                       username="u", password="p")
    by_ha1 = authorization_header({"realm": "r", "nonce": "n"}, method="REGISTER", uri="sip:r",
                                  username="u", ha1=ha1)
    assert by_password == by_ha1
