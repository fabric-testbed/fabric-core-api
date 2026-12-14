"""W18 live: PUT /sshkeys through the real handler and a real Postgres.

Covers the acceptance list for item 2 of the SSH key upload hardening plan:
a key whose comment contains whitespace uploads and stores the comment with
'_'; a trailing newline, a tab or a double space gives the same stored row;
Ed25519, a short RSA key, garbage and two pasted keys each return 400 with a
reason and write nothing; a duplicate is still 409; a currently valid upload is
stored exactly as before; and a ValueError raised outside the parse call is
still a 500 (the 400 catch is narrow).

Shares the status-hygiene live fixtures and DSN, so it skips unless
STATUS_HYGIENE_TEST_DSN is set (see test_status_hygiene_live.py for the
throwaway-container recipe).
"""

import os
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

from swagger_server.test.test_status_hygiene_live import (  # noqa: F401 (fixtures)
    _operator,
    app_db,
    world,
)

from swagger_server.test.test_sshkeys_upload_normalize import accepted_today, dsa_line

pytestmark = pytest.mark.skipif(
    not os.getenv("STATUS_HYGIENE_TEST_DSN"),
    reason="live W18 test requires STATUS_HYGIENE_TEST_DSN (a reachable Postgres)",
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


def _ecdsa():
    return _openssh(ec.generate_private_key(ec.SECP256R1()))


def _put(flask_app, monkeypatch, world, public_openssh, keytype="bastion"):
    from swagger_server.response_code import sshkeys_controller

    operator = _operator(world)
    monkeypatch.setattr(
        sshkeys_controller, "get_person_by_login_claims", lambda: (operator, "cookie")
    )
    body = SimpleNamespace(
        keytype=keytype, public_openssh=public_openssh, description="w18 key"
    )
    with flask_app.test_request_context(json={}):
        return sshkeys_controller.sshkeys_put.__wrapped__(body=body)


def _rows(db):
    from swagger_server.database.models.sshkeys import FabricSshKeys

    db.session.expire_all()
    return [
        (r.comment, r.public_key, r.fingerprint, r.ssh_key_type)
        for r in FabricSshKeys.query.order_by(FabricSshKeys.id).all()
    ]


def _clear_keys(db):
    from swagger_server.database.models.sshkeys import FabricSshKeys

    db.session.query(FabricSshKeys).delete()
    db.session.commit()


def test_spaced_comment_uploads_and_whitespace_variants_store_the_same_row(
    app_db, world, monkeypatch
):
    flask_app, db = app_db
    key = _ecdsa()
    name, body = key.split(" ")
    variants = [
        key + " FABRIC bastion",  # the documented -C "FABRIC bastion"
        key + " FABRIC bastion\n",  # trailing newline
        key + "\tFABRIC\tbastion",  # tabs
        key + " FABRIC  bastion",  # double space
        name + "  " + body + "  FABRIC bastion \r\n",
    ]
    with flask_app.app_context():
        stored = []
        for line in variants:
            _clear_keys(db)
            response = _put(flask_app, monkeypatch, world, line)
            assert response.status_code == 200, response.headers.get("X-Error")
            rows = _rows(db)
            assert len(rows) == 1
            stored.append(rows[0])
        assert stored[0][0] == "FABRIC_bastion"
        assert stored[0][1] == body
        assert stored[0][3] == name
        assert all(row == stored[0] for row in stored)


@pytest.mark.parametrize(
    "case, make_line, expected",
    [
        (
            "ed25519",
            lambda: _openssh(ed25519.Ed25519PrivateKey.generate()) + " FABRIC bastion",
            "unsupported key type 'ssh-ed25519'",
        ),
        (
            "short-rsa",
            lambda: (
                _openssh(rsa.generate_private_key(public_exponent=65537, key_size=2048))
                + " FABRIC_bastion"
            ),
            "key too short (RSA, 2048 bits); minimum is 3072 bits",
        ),
        ("garbage", lambda: "this is not a key", "not an OpenSSH public key line"),
        (
            "two-keys",
            lambda: _ecdsa() + " first\n" + _ecdsa() + " second\n",
            "only one public key line is accepted",
        ),
    ],
)
def test_rejected_keys_return_400_with_reason_and_write_nothing(
    app_db, world, monkeypatch, case, make_line, expected
):
    flask_app, db = app_db
    with flask_app.app_context():
        response = _put(flask_app, monkeypatch, world, make_line())
        assert response.status_code == 400, case
        assert expected in response.headers["X-Error"]
        assert response.headers["X-Error"].startswith("Invalid SSH public key: ")
        assert expected in response.get_data(as_text=True)
        assert _rows(db) == []


@pytest.mark.parametrize("label", list(accepted_today()))
def test_key_types_accepted_today_still_upload(app_db, world, monkeypatch, label):
    flask_app, db = app_db
    body, key_type = accepted_today()[label]
    with flask_app.app_context():
        _clear_keys(db)
        response = _put(flask_app, monkeypatch, world, body + " FABRIC bastion")
        assert response.status_code == 200, response.headers.get("X-Error")
        rows = _rows(db)
        assert len(rows) == 1
        assert rows[0][0] == "FABRIC_bastion"
        assert rows[0][3] == key_type


def test_dsa_upload_is_400(app_db, world, monkeypatch):
    flask_app, db = app_db
    with flask_app.app_context():
        _clear_keys(db)
        response = _put(flask_app, monkeypatch, world, dsa_line() + " FABRIC_bastion")
        assert response.status_code == 400
        assert "unsupported key type 'ssh-dss'" in response.headers["X-Error"]
        assert _rows(db) == []


def test_duplicate_is_still_409_even_when_only_comment_whitespace_differs(
    app_db, world, monkeypatch
):
    flask_app, db = app_db
    key = _ecdsa()
    with flask_app.app_context():
        assert (
            _put(flask_app, monkeypatch, world, key + " FABRIC_bastion").status_code
            == 200
        )
        for again in (key + " FABRIC_bastion", key + " FABRIC bastion\n", key):
            response = _put(flask_app, monkeypatch, world, again)
            assert response.status_code == 409
            assert "not unique" in response.headers["X-Error"]
        assert len(_rows(db)) == 1


def test_currently_valid_upload_is_stored_exactly_as_before(app_db, world, monkeypatch):
    """A line legacy accepted is stored with the same fields legacy stored."""
    from fss_utils.sshkey import FABRICSSHKey

    flask_app, db = app_db
    rsa_key = _openssh(rsa.generate_private_key(public_exponent=65537, key_size=3072))
    with flask_app.app_context():
        for line in (
            _ecdsa() + " user@host.example",
            rsa_key + " FABRIC_bastion",
            _ecdsa(),
        ):
            _clear_keys(db)
            legacy = FABRICSSHKey(line)  # what the pre-W18 handler parsed and stored
            response = _put(flask_app, monkeypatch, world, line, keytype="sliver")
            assert response.status_code == 200
            assert _rows(db) == [
                (
                    legacy.comment,
                    legacy.public_key,
                    legacy.get_fingerprint(),
                    legacy.name,
                )
            ]
            assert response.get_json()["results"][0]["details"] == (
                "SSH Key: '{0}' has been successfully saved".format(
                    legacy.get_fingerprint()
                )
            )


def test_value_error_outside_the_parse_is_still_500(app_db, world, monkeypatch, caplog):
    """The 400 catch is narrow: a real server error keeps its 500. cors_500
    hides the cause from the client, so the cause is read from the log."""
    flask_app, db = app_db
    with flask_app.app_context():
        # int('not-a-number') raises ValueError in the handler before the parse
        monkeypatch.setenv("SSH_KEY_QTY_LIMIT", "not-a-number")
        response = _put(flask_app, monkeypatch, world, _ecdsa() + " FABRIC_bastion")
        assert response.status_code == 500
        assert response.headers["X-Error"] == "An internal server error occurred."
        assert "invalid literal for int()" in caplog.text
        monkeypatch.setenv("SSH_KEY_QTY_LIMIT", "5")

        # a ValueError from the write after a successful parse
        from swagger_server.response_code import sshkeys_controller

        def broken_put(**_kwargs):
            raise ValueError("server-side failure")

        monkeypatch.setattr(sshkeys_controller, "put_sshkey", broken_put)
        response = _put(flask_app, monkeypatch, world, _ecdsa() + " FABRIC_bastion")
        assert response.status_code == 500
        assert response.headers["X-Error"] == "An internal server error occurred."
        assert "server-side failure" in caplog.text
        assert _rows(db) == []
