"""Shape of a Codex `auth.json` (codex accounts spec 3). Validation never echoes
a value: errors name fields only."""

import base64
import json
import re
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel

PROVIDER = "openai"
_AUTH_CLAIM = "https://api.openai.com/auth"
_TOKENS = ("id_token", "access_token", "refresh_token")

_SENTINEL_WORKSPACE_IDS = frozenset(
    {"argus-sentinel-account", "onecli-managed"},
)
# ChatGPT account ids from OpenAI are usually UUIDs; the pattern also allows other
# opaque ids (8-64 chars) without accepting sentinels, JWT fragments, or api keys.
_CHATGPT_WORKSPACE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$")


class CodexAuthError(ValueError):
    """The document is not a usable Codex login. The message names fields only."""


class CodexAuthSummary(BaseModel):
    """What may be shown about a stored login: no token, no id, no email."""

    mode: str  # "chatgpt" | "apikey"
    kind: str  # Argus AccountKind value
    access_expires_at: datetime | None = None


def _jwt_expiry(token: str) -> datetime | None:
    try:
        payload = token.split(".")[1]
        claims = json.loads(
            base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        )
        if not isinstance(claims, dict):  # array, string, null: expiry unknown
            return None
        exp = claims.get("exp")
        if isinstance(exp, bool) or not isinstance(exp, int | float):
            return None
        return datetime.fromtimestamp(exp, UTC)
    except (
        IndexError,
        ValueError,
        TypeError,
        OSError,
        OverflowError,
        AttributeError,
        RecursionError,  # a deeply nested payload
    ):
        return None


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _claims_from_id_token(id_token: str) -> dict[str, Any] | None:
    try:
        payload = id_token.split(".")[1]
        raw = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (
        IndexError,
        ValueError,
        TypeError,
        OSError,
        OverflowError,
        AttributeError,
        RecursionError,
    ):
        return None
    return raw if isinstance(raw, dict) else None


def validate_chatgpt_workspace_id(value: str) -> str:
    """Accept a non-secret ChatGPT workspace id for proxy routing; reject sentinels."""
    text = value.strip()
    if not text:
        raise CodexAuthError("chatgpt_workspace_id is empty")
    if text in _SENTINEL_WORKSPACE_IDS:
        raise CodexAuthError("chatgpt_workspace_id is a sentinel placeholder")
    if text.startswith(("sk-", "Bearer", "eyJ")) or text.count(".") >= 2:
        raise CodexAuthError("chatgpt_workspace_id has invalid shape")
    if not _CHATGPT_WORKSPACE_ID_RE.fullmatch(text):
        raise CodexAuthError("chatgpt_workspace_id has invalid shape")
    return text


def patch_id_token_workspace(id_token: str, workspace_id: str) -> str:
    """Put `workspace_id` into the stub id_token's ChatGPT auth claim."""
    parts = id_token.split(".")
    if len(parts) != 3:
        return id_token
    claims = _claims_from_id_token(id_token)
    if claims is None:
        return id_token
    auth = claims.get(_AUTH_CLAIM)
    if isinstance(auth, dict):
        auth = dict(auth)
        auth["chatgpt_account_id"] = workspace_id
        claims = dict(claims)
        claims[_AUTH_CLAIM] = auth
    else:
        return id_token
    payload = (
        base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    )
    return f"{parts[0]}.{payload}.{parts[2]}"


def resolve_chatgpt_workspace_id(doc: dict[str, Any]) -> str:
    """Validated workspace id for ChatGPT routing, or `CodexAuthError` (fields only)."""
    if doc.get("auth_mode") != "chatgpt":
        raise CodexAuthError("auth_mode must be chatgpt for workspace routing")
    tokens = doc.get("tokens")
    if not isinstance(tokens, dict):
        raise CodexAuthError("chatgpt auth.json needs a tokens object")
    from_field: str | None = None
    account_id = tokens.get("account_id")
    if isinstance(account_id, str) and account_id.strip():
        from_field = account_id.strip()
    from_jwt: str | None = None
    id_token = tokens.get("id_token")
    if isinstance(id_token, str):
        claims = _claims_from_id_token(id_token)
        if claims is not None:
            auth = claims.get(_AUTH_CLAIM)
            if isinstance(auth, dict):
                cid = auth.get("chatgpt_account_id")
                if isinstance(cid, str) and cid.strip():
                    from_jwt = cid.strip()
    if from_field and from_jwt and from_field != from_jwt:
        raise CodexAuthError(
            "tokens.account_id and id_token chatgpt_account_id disagree"
        )
    raw = from_field or from_jwt
    if not raw:
        raise CodexAuthError(
            "chatgpt auth.json needs tokens.account_id or id_token chatgpt_account_id"
        )
    return validate_chatgpt_workspace_id(raw)


def validate(doc: dict[str, Any]) -> CodexAuthSummary:
    """Accept a ChatGPT login (`auth_mode: chatgpt`, a token set) or an API-key
    document (`auth_mode: apikey`). Anything else is rejected."""
    mode = doc.get("auth_mode")
    if mode == "apikey":
        if not _text(doc.get("OPENAI_API_KEY")):
            raise CodexAuthError("apikey auth.json needs OPENAI_API_KEY")
        return CodexAuthSummary(mode="apikey", kind="api_key")
    if mode != "chatgpt":
        raise CodexAuthError("auth_mode must be 'chatgpt' or 'apikey'")
    tokens = doc.get("tokens")
    if not isinstance(tokens, dict):
        raise CodexAuthError("chatgpt auth.json needs a tokens object")
    missing = [name for name in _TOKENS if not _text(tokens.get(name))]
    if missing:
        raise CodexAuthError(f"tokens is missing: {', '.join(missing)}")
    return CodexAuthSummary(
        mode="chatgpt",
        kind="subscription",
        access_expires_at=_jwt_expiry(tokens["access_token"]),
    )
