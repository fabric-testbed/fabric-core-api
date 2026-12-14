"""W18: SSH public key upload normalisation and rejection mapping (DB-free).

The parser in fabric_fss_utils (1.7.0) splits the key line on one space and
accepts two or three parts, so a comment containing whitespace raised a bare
ValueError and every input error reached the client as a 500. W18 normalises the
line before parsing and turns a parser rejection into InvalidPublicKey, whose
message is the 400 details. The handler's behaviour through a real database is
in test_sshkeys_upload_live.py; this module pins the helper and, by parsing
the controller source, that the catch stays narrow.
"""

import ast
import base64
import struct
import warnings
from datetime import datetime, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import dsa, ec, ed25519, rsa
from fss_utils.sshkey import FABRICSSHKey

from swagger_server.response_code import sshkeys_utils
from swagger_server.response_code.sshkeys_utils import (
    InvalidPublicKey,
    normalize_public_openssh,
    parse_uploaded_public_key,
)

_CONTROLLER = (
    Path(__file__).resolve().parents[1] / "response_code" / "sshkeys_controller.py"
)


def _openssh(private_key) -> str:
    return (
        private_key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.OpenSSH,
            format=serialization.PublicFormat.OpenSSH,
        )
        .decode()
    )


@pytest.fixture(scope="module")
def ecdsa_body():
    """'ecdsa-sha2-nistp256 <base64>' with no comment."""
    return _openssh(ec.generate_private_key(ec.SECP256R1()))


@pytest.fixture(scope="module")
def rsa3072_body():
    return _openssh(rsa.generate_private_key(public_exponent=65537, key_size=3072))


# ---------------------------------------------------------------------------
# normalisation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "suffix",
    [
        " FABRIC bastion",  # the documented -C "FABRIC bastion"
        " FABRIC bastion\n",  # with the file's trailing newline
        " FABRIC bastion\r\n",
        " FABRIC  bastion",  # double space inside the comment
        " FABRIC\tbastion",  # tab inside the comment
        "\tFABRIC bastion",  # tab as the separator before the comment
        "   FABRIC bastion   ",
    ],
)
def test_spaced_comment_normalises_to_underscore(ecdsa_body, suffix):
    name, body = ecdsa_body.split(" ")
    line = "  " + ecdsa_body + suffix
    assert normalize_public_openssh(line) == "{0} {1} FABRIC_bastion".format(name, body)

    fssh = parse_uploaded_public_key(line)
    assert fssh.comment == "FABRIC_bastion"
    assert fssh.name == name
    assert fssh.public_key == body


def test_tab_and_double_space_between_type_and_key(ecdsa_body):
    name, body = ecdsa_body.split(" ")
    for sep in ("\t", "  ", " \t "):
        line = "{0}{1}{2}{1}FABRIC_bastion".format(name, sep, body)
        fssh = parse_uploaded_public_key(line)
        assert (fssh.name, fssh.public_key, fssh.comment) == (
            name,
            body,
            "FABRIC_bastion",
        )


def test_trailing_newline_no_longer_leaks_into_comment(ecdsa_body):
    # Measured 2026-12-09: legacy kept 'FABRIC_bastion\n' as the comment.
    line = ecdsa_body + " FABRIC_bastion\n"
    assert FABRICSSHKey(line).comment == "FABRIC_bastion\n"
    assert parse_uploaded_public_key(line).comment == "FABRIC_bastion"


def test_canonical_lines_pass_through_unchanged(ecdsa_body, rsa3072_body):
    """An already-valid upload must be byte-identical to legacy."""
    for line in (
        ecdsa_body + " user@host.example",
        rsa3072_body + " FABRIC_bastion",
        ecdsa_body,  # two parts: legacy stores comment 'no-comment'
    ):
        assert normalize_public_openssh(line) == line
        legacy = FABRICSSHKey(line)
        new = parse_uploaded_public_key(line)
        assert (new.name, new.public_key, new.comment, new.length) == (
            legacy.name,
            legacy.public_key,
            legacy.comment,
            legacy.length,
        )
        assert new.get_fingerprint() == legacy.get_fingerprint()


def test_normalised_key_body_and_fingerprint_match_the_unspaced_key(ecdsa_body):
    spaced = parse_uploaded_public_key(ecdsa_body + " FABRIC bastion\n")
    plain = FABRICSSHKey(ecdsa_body + " FABRIC_bastion")
    assert spaced.public_key == plain.public_key
    assert spaced.get_fingerprint() == plain.get_fingerprint()
    assert spaced.as_public_key_string() == plain.as_public_key_string()


def test_spaced_comment_was_the_legacy_failure(ecdsa_body):
    """Guards the premise: if fss_utils ever parses this itself, the helper is
    redundant but still correct, and this test says so rather than lying."""
    with pytest.raises(ValueError):
        FABRICSSHKey(ecdsa_body + " FABRIC bastion")


# ---------------------------------------------------------------------------
# rejections -> InvalidPublicKey with a reason that names the cause
# ---------------------------------------------------------------------------


def test_ed25519_is_rejected_as_unsupported_type():
    line = _openssh(ed25519.Ed25519PrivateKey.generate()) + " FABRIC bastion"
    with pytest.raises(InvalidPublicKey) as info:
        parse_uploaded_public_key(line)
    details = str(info.value)
    assert "unsupported key type 'ssh-ed25519'" in details
    assert "RSA (3072 bits or more)" in details
    assert "ECDSA (256 bits or more)" in details


def test_short_rsa_is_rejected_as_too_short():
    line = (
        _openssh(rsa.generate_private_key(public_exponent=65537, key_size=2048))
        + " FABRIC_bastion"
    )
    with pytest.raises(InvalidPublicKey) as info:
        parse_uploaded_public_key(line)
    assert str(info.value) == (
        "Invalid SSH public key: key too short (RSA, 2048 bits); minimum is 3072 bits"
    )


@pytest.mark.parametrize(
    "garbage",
    [
        "",
        "   \n",
        "not a key at all",
        "ssh-rsa",
        "ssh-rsa AAAAnotbase64!!! comment",
        "-----BEGIN OPENSSH PRIVATE KEY-----",
    ],
)
def test_garbage_is_rejected_as_not_a_public_key(garbage):
    with pytest.raises(InvalidPublicKey) as info:
        parse_uploaded_public_key(garbage)
    details = str(info.value)
    assert details.startswith("Invalid SSH public key: not an OpenSSH public key line")
    assert "AAAA" not in details and "BEGIN" not in details


_ONE_LINE = "Invalid SSH public key: only one public key line is accepted"


def test_two_keys_pasted_together_are_rejected(ecdsa_body, rsa3072_body):
    """Without the rule, the second key folds into the first key's comment."""
    pasted = ecdsa_body + " first\n" + rsa3072_body + " second\n"
    # the premise: dropping the rule would accept this as the first key
    parts = pasted.strip().split(None, 2)
    assert FABRICSSHKey(" ".join(parts[:2])).public_key == ecdsa_body.split(" ")[1]
    for text in (
        pasted,
        ecdsa_body + "\r\n" + rsa3072_body,  # CRLF between keys
        ecdsa_body + "\n\n" + rsa3072_body,  # blank line between keys
        ecdsa_body + " FABRIC\nbastion",  # break inside the comment
        "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n"
        "-----END OPENSSH PRIVATE KEY-----\n",  # a pasted private key
    ):
        with pytest.raises(InvalidPublicKey) as info:
            normalize_public_openssh(text)
        assert str(info.value) == _ONE_LINE
        with pytest.raises(InvalidPublicKey) as info:
            parse_uploaded_public_key(text)
        assert str(info.value) == _ONE_LINE


@pytest.mark.parametrize(
    "char",
    ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"],
    ids=["VT", "FF", "FS", "GS", "RS", "NEL", "LS", "PS"],
)
def test_non_crlf_line_separators_in_a_comment_are_normalised_not_rejected(
    ecdsa_body, char
):
    """Only CR and LF are line breaks. str.splitlines() also splits on these,
    and a comment containing one was accepted before W18, so it must not
    become a 400: the comment's whitespace rule turns it into '_'."""
    line = ecdsa_body + " FABRIC" + char + "bastion"
    assert normalize_public_openssh(line) == ecdsa_body + " FABRIC_bastion"
    assert parse_uploaded_public_key(line).comment == "FABRIC_bastion"


def test_surrounding_line_breaks_are_still_stripped(ecdsa_body):
    line = "\r\n\n" + ecdsa_body + " FABRIC_bastion\r\n\n"
    assert parse_uploaded_public_key(line).comment == "FABRIC_bastion"


_GENERIC = "Invalid SSH public key: not an OpenSSH public key line"


@pytest.mark.parametrize(
    "text",
    [
        "this not satisfactory",  # the reviewer's input
        "is not satisfactory",
    ],
)
def test_user_text_echoed_in_the_parser_message_cannot_pick_the_reason(text):
    """fss_utils embeds the first 50 characters of the line in its message;
    the reason must come from the message's fixed parts only. End to end,
    only up to three words survive normalisation unchanged (later spaces
    become '_'), so longer phrases are covered by the direct test below."""
    with pytest.raises(InvalidPublicKey) as info:
        parse_uploaded_public_key(text)
    assert str(info.value).startswith(_GENERIC)


@pytest.mark.parametrize(
    "echoed",
    [
        "ssh-rsa AAAA this is not satisfactory",  # fits in the 50-char echo
        "ssh-rsa key is not of supported type",
    ],
)
def test_rejection_details_ignores_echoed_text_in_the_import_message(echoed):
    """The exact message fss_utils raises when the line cannot be imported,
    with the caller's text echoed in the middle."""
    from fss_utils.sshkey import FABRICSSHKeyException

    exc = FABRICSSHKeyException(
        "Provided public key starting with {0} cannot be imported".format(echoed[0:50])
    )
    details = sshkeys_utils._rejection_details(echoed, exc)
    assert details.startswith(_GENERIC)


def test_unrecognised_parser_message_gets_the_generic_reason(monkeypatch):
    from fss_utils.sshkey import FABRICSSHKeyException

    def reworded(_line):
        raise FABRICSSHKeyException("key length is not satisfactory (reworded)")

    monkeypatch.setattr(sshkeys_utils, "FABRICSSHKey", reworded)
    with pytest.raises(InvalidPublicKey) as info:
        parse_uploaded_public_key("ssh-rsa AAAA x")
    assert str(info.value).startswith(_GENERIC)


# ---------------------------------------------------------------------------
# accepted today and must stay accepted (W18 changes no type; that is W16)
# ---------------------------------------------------------------------------


def _ssh_string(data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + data


def _sk_ecdsa_p256() -> str:
    """A FIDO security-key ECDSA public key (ssh-keygen -t ecdsa-sk)."""
    point = (
        ec.generate_private_key(ec.SECP256R1())
        .public_key()
        .public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
    )
    key_type = b"sk-ecdsa-sha2-nistp256@openssh.com"
    blob = (
        _ssh_string(key_type)
        + _ssh_string(b"nistp256")
        + _ssh_string(point)
        + _ssh_string(b"ssh:")
    )
    return key_type.decode() + " " + base64.b64encode(blob).decode()


def _user_cert(subject_key) -> str:
    now = int(datetime.now(timezone.utc).timestamp())
    cert = (
        serialization.SSHCertificateBuilder()
        .public_key(subject_key.public_key())
        .type(serialization.SSHCertificateType.USER)
        .valid_principals([b"fabric"])
        .valid_after(now - 60)
        .valid_before(now + 3600)
        .sign(ec.generate_private_key(ec.SECP256R1()))
    )
    return cert.public_bytes().decode()


def accepted_today():
    """label -> (key line without comment, expected key type). Measured
    2026-12-09 against fabric_fss_utils 1.7.0 + cryptography 50.0.0."""
    return {
        "ecdsa-p384": (
            _openssh(ec.generate_private_key(ec.SECP384R1())),
            "ecdsa-sha2-nistp384",
        ),
        "ecdsa-p521": (
            _openssh(ec.generate_private_key(ec.SECP521R1())),
            "ecdsa-sha2-nistp521",
        ),
        "sk-ecdsa-p256": (_sk_ecdsa_p256(), "sk-ecdsa-sha2-nistp256@openssh.com"),
        "rsa-cert": (
            _user_cert(rsa.generate_private_key(public_exponent=65537, key_size=3072)),
            "ssh-rsa-cert-v01@openssh.com",
        ),
        "ecdsa-p256-cert": (
            _user_cert(ec.generate_private_key(ec.SECP256R1())),
            "ecdsa-sha2-nistp256-cert-v01@openssh.com",
        ),
    }


def dsa_line() -> str:
    """ssh-dss (cryptography serialises only 1024-bit DSA for SSH)."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return _openssh(dsa.generate_private_key(key_size=1024))


@pytest.mark.parametrize("label", list(accepted_today()))
def test_key_types_accepted_today_stay_accepted(label):
    body, key_type = accepted_today()[label]
    for line in (body + " FABRIC_bastion", body + " FABRIC bastion\n", body):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            legacy = FABRICSSHKey(" ".join(body.split(" ")[:2]) + " FABRIC_bastion")
        fssh = parse_uploaded_public_key(line)
        assert fssh.name == key_type
        assert fssh.public_key == legacy.public_key
        assert fssh.get_fingerprint() == legacy.get_fingerprint()


def test_dsa_is_rejected_as_unsupported_type():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with pytest.raises(InvalidPublicKey) as info:
            parse_uploaded_public_key(dsa_line() + " FABRIC_bastion")
    assert "unsupported key type 'ssh-dss'" in str(info.value)


def test_parser_value_error_becomes_invalid_public_key(monkeypatch):
    def boom(_line):
        raise ValueError("too many values to unpack (expected 2)")

    monkeypatch.setattr(sshkeys_utils, "FABRICSSHKey", boom)
    with pytest.raises(InvalidPublicKey) as info:
        parse_uploaded_public_key("ssh-rsa AAAA x")
    assert isinstance(info.value.__cause__, ValueError)


def test_other_parser_errors_propagate_unchanged(monkeypatch):
    """Only the parser's rejections become a 400; anything else stays a 500."""

    def boom(_line):
        raise RuntimeError("not a user input error")

    monkeypatch.setattr(sshkeys_utils, "FABRICSSHKey", boom)
    with pytest.raises(RuntimeError):
        parse_uploaded_public_key("ssh-rsa AAAA x")


# ---------------------------------------------------------------------------
# structural pins on the controller (parse, don't import: needs deploy env)
# ---------------------------------------------------------------------------


def _sshkeys_put():
    tree = ast.parse(_CONTROLLER.read_text())
    return next(
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "sshkeys_put"
    )


def test_controller_catches_only_invalid_public_key_around_the_parse():
    fn = _sshkeys_put()
    guarded = []
    for node in ast.walk(fn):
        if not isinstance(node, ast.Try):
            continue
        # the try whose own statements call the parser (not an enclosing one)
        direct = {
            stmt.value.func.id
            for stmt in node.body
            if isinstance(stmt, (ast.Assign, ast.Expr))
            and isinstance(stmt.value, ast.Call)
            and isinstance(stmt.value.func, ast.Name)
        }
        if "parse_uploaded_public_key" in direct:
            guarded.append(node)
    assert len(guarded) == 1, "exactly one try directly wraps the parse call"
    narrow = guarded[0]
    assert len(narrow.body) == 1, "the try wraps the parse call and nothing else"
    handler_types = [ast.unparse(h.type) for h in narrow.handlers]
    assert handler_types == ["InvalidPublicKey"]
    returned = [
        ast.unparse(n.value.func)
        for n in ast.walk(narrow.handlers[0])
        if isinstance(n, ast.Return) and isinstance(n.value, ast.Call)
    ]
    assert returned == ["cors_400"]


def test_controller_no_longer_constructs_fabricsshkey_directly():
    names = {n.id for n in ast.walk(_sshkeys_put()) if isinstance(n, ast.Name)}
    assert "FABRICSSHKey" not in names
    assert "ValueError" not in names
