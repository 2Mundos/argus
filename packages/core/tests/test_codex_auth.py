import base64
import json

import pytest
from argus_core import accounts, codex_auth


def jwt(payload) -> str:
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"e30.{body}.sig"


def doc(access: str) -> dict:
    return {
        "auth_mode": "chatgpt",
        "tokens": {"id_token": "i", "access_token": access, "refresh_token": "r"},
    }


@pytest.mark.parametrize(
    "payload", [[], None, "str", 5, {"exp": "soon"}, {"exp": True}, {}]
)
def test_non_object_or_bad_exp_claims_mean_unknown_expiry(payload) -> None:
    assert codex_auth.validate(doc(jwt(payload))).access_expires_at is None


def raw_jwt(raw: bytes) -> str:
    return "e30." + base64.urlsafe_b64encode(raw).decode().rstrip("=") + ".sig"


@pytest.mark.parametrize(
    "raw",
    [
        b'{"exp":NaN}',
        b'{"exp":Infinity}',
        b'{"exp":1e400}',
        b'{"exp":-1e30}',
        b'{"exp":' + b"9" * 5000 + b"}",
        b"\xff\xfe",
        b"[" * 200_000 + b"]" * 200_000,
        b'{"a":' * 100_000 + b"1" + b"}" * 100_000,
    ],
)
def test_hostile_payloads_mean_unknown_expiry_without_raising(raw: bytes) -> None:
    assert codex_auth.validate(doc(raw_jwt(raw))).access_expires_at is None


@pytest.mark.parametrize("token", ["notajwt", "a.b", "a.!!!.c", ""])
def test_malformed_tokens_do_not_crash(token: str) -> None:
    if token == "":
        with pytest.raises(codex_auth.CodexAuthError):
            codex_auth.validate(doc(token))
    else:
        assert codex_auth.validate(doc(token)).access_expires_at is None


def test_valid_exp_is_read() -> None:
    s = codex_auth.validate(doc(jwt({"exp": 4102444800})))
    assert s.access_expires_at is not None and s.access_expires_at.year == 2100


def test_errors_name_fields_only() -> None:
    with pytest.raises(codex_auth.CodexAuthError) as e:
        codex_auth.validate(
            {"auth_mode": "chatgpt", "tokens": {"access_token": "LEAK"}}
        )
    assert "LEAK" not in str(e.value) and "refresh_token" in str(e.value)


def test_resolve_chatgpt_workspace_id_prefers_agreement() -> None:
    workspace = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
    resolved = codex_auth.resolve_chatgpt_workspace_id(
        {
            "auth_mode": "chatgpt",
            "tokens": {
                "id_token": jwt(
                    {"https://api.openai.com/auth": {"chatgpt_account_id": workspace}}
                ),
                "access_token": "a",
                "refresh_token": "r",
                "account_id": workspace,
            },
        }
    )
    assert resolved == workspace


def test_resolve_chatgpt_workspace_id_rejects_mismatch() -> None:
    with pytest.raises(codex_auth.CodexAuthError, match="disagree"):
        codex_auth.resolve_chatgpt_workspace_id(
            {
                "auth_mode": "chatgpt",
                "tokens": {
                    "id_token": jwt(
                        {
                            "https://api.openai.com/auth": {
                                "chatgpt_account_id": "aaaa1111-bbbb-cccc-dddd-eeeeeeeeeeee"
                            }
                        }
                    ),
                    "access_token": "a",
                    "refresh_token": "r",
                    "account_id": "bbbb2222-cccc-dddd-eeee-ffffffffffff",
                },
            }
        )


@pytest.mark.parametrize(
    "workspace,msg",
    [
        ("", "empty"),
        ("argus-sentinel-account", "sentinel"),
        ("onecli-managed", "sentinel"),
        ("short", "invalid shape"),
        ("eyJhbGciOiJIUzI1NiJ9.payload.sig", "invalid shape"),
        ("sk-ant-api03-not-a-workspace-id-value-here", "invalid shape"),
    ],
)
def test_validate_chatgpt_workspace_id_rejects_bad_values(
    workspace: str, msg: str
) -> None:
    with pytest.raises(codex_auth.CodexAuthError, match=msg):
        codex_auth.validate_chatgpt_workspace_id(workspace)


def test_resolve_missing_workspace_fails_closed() -> None:
    with pytest.raises(codex_auth.CodexAuthError, match=r"needs tokens\.account_id"):
        codex_auth.resolve_chatgpt_workspace_id(
            {
                "auth_mode": "chatgpt",
                "tokens": {
                    "id_token": "id.sig.here",
                    "access_token": "a",
                    "refresh_token": "r",
                },
            }
        )


def test_patch_id_token_workspace_updates_claim_only() -> None:
    token = jwt(
        {"sub": "x", "https://api.openai.com/auth": {"chatgpt_plan_type": "plus"}}
    )
    patched = codex_auth.patch_id_token_workspace(token, "ws-routing-9ab")
    payload = json.loads(
        base64.urlsafe_b64decode(patched.split(".")[1] + "==").decode()
    )
    assert (
        payload["https://api.openai.com/auth"]["chatgpt_account_id"] == "ws-routing-9ab"
    )
    assert payload["sub"] == "x"


def test_proxy_lease_public_credential_metadata() -> None:
    assert not accounts.proxy_lease_has_raw_credential({})
    assert not accounts.proxy_lease_has_raw_credential(
        {"chatgpt_workspace_id": "ws-routing-1"}
    )
    assert accounts.proxy_lease_has_raw_credential({"api_key": "raw"})
    assert accounts.proxy_lease_has_raw_credential(
        {"chatgpt_workspace_id": "ws", "access_token": "leak"}
    )
