"""Zero-dependency OAuth 2.1 + PKCE (S256) + Dynamic Client Registration for MCP connectors."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode


def _b64url_sha256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


@dataclass
class OAuthClient:
    client_id: str
    client_name: str
    redirect_uris: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    client_secret: str = ""


@dataclass
class AuthCodeRecord:
    code: str
    client_id: str
    redirect_uri: str
    code_challenge: str
    code_challenge_method: str
    scope: str
    expires_at: float


@dataclass
class TokenRecord:
    access_token: str
    refresh_token: str
    client_id: str
    scope: str
    expires_at: float


class OAuthProvider:
    """In-memory OAuth 2.1 authorization server for Gemini / ChatGPT / MCP clients."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        issuer: str = "",
        passphrase: str | None = None,
        access_token_ttl: int = 3600 * 24 * 30,
        auth_code_ttl: int = 300,
        state_path: str | Path | None = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.issuer = issuer.rstrip("/")
        self.passphrase = passphrase or None
        self.access_token_ttl = max(60, int(access_token_ttl))
        self.auth_code_ttl = max(30, int(auth_code_ttl))
        env_state = os.environ.get("HUB_OAUTH_STATE_FILE", "").strip()
        self.state_path: Path | None = Path(state_path or env_state).expanduser() if (state_path or env_state) else None
        self._lock = threading.RLock()
        self._clients: dict[str, OAuthClient] = {}
        self._codes: dict[str, AuthCodeRecord] = {}
        self._access_tokens: dict[str, TokenRecord] = {}
        self._refresh_tokens: dict[str, TokenRecord] = {}
        self._load_state()

    def _load_state(self) -> None:
        if not self.state_path or not self.state_path.exists():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            for cid, d in (data.get("clients") or {}).items():
                self._clients[cid] = OAuthClient(
                    client_id=d["client_id"],
                    client_name=d.get("client_name", "mcp-client"),
                    redirect_uris=list(d.get("redirect_uris") or []),
                    created_at=float(d.get("created_at", time.time())),
                    client_secret=str(d.get("client_secret") or ""),
                )
            now = time.time()
            for d in (data.get("tokens") or []):
                if d.get("expires_at", 0) > now:
                    rec = TokenRecord(**d)
                    self._access_tokens[rec.access_token] = rec
                    self._refresh_tokens[rec.refresh_token] = rec
        except Exception as exc:  # noqa: BLE001
            print(f"[swarm-hub-oauth] failed to load state from {self.state_path}: {exc}", file=sys.stderr)

    def _save_state(self) -> None:
        if not self.state_path:
            return
        tmp_path: str | None = None
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "clients": {
                    cid: {
                        "client_id": c.client_id,
                        "client_name": c.client_name,
                        "redirect_uris": c.redirect_uris,
                        "created_at": c.created_at,
                        "client_secret": c.client_secret,
                    }
                    for cid, c in self._clients.items()
                },
                "tokens": [
                    {
                        "access_token": t.access_token,
                        "refresh_token": t.refresh_token,
                        "client_id": t.client_id,
                        "scope": t.scope,
                        "expires_at": t.expires_at,
                    }
                    for t in self._access_tokens.values()
                ],
            }
            data = json.dumps(payload, indent=2)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(self.state_path.parent),
                prefix=f".{self.state_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = fh.name
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.state_path)
            tmp_path = None
        except Exception as exc:  # noqa: BLE001
            print(f"[swarm-hub-oauth] failed to save state to {self.state_path}: {exc}", file=sys.stderr)
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _effective_issuer(self, fallback_base_url: str) -> str:
        return (self.issuer or fallback_base_url).rstrip("/")

    def authorization_server_metadata(self, fallback_base_url: str) -> dict[str, Any]:
        iss = self._effective_issuer(fallback_base_url)
        return {
            "issuer": iss,
            "authorization_endpoint": f"{iss}/oauth/authorize",
            "token_endpoint": f"{iss}/oauth/token",
            "registration_endpoint": f"{iss}/oauth/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
            "revocation_endpoint": f"{iss}/oauth/revoke",
            "revocation_endpoint_auth_methods_supported": ["client_secret_post", "client_secret_basic"],
            "code_challenge_methods_supported": ["S256"],
            "scopes_supported": ["mcp"],
        }

    def protected_resource_metadata(self, fallback_base_url: str) -> dict[str, Any]:
        iss = self._effective_issuer(fallback_base_url)
        return {
            "resource": f"{iss}/mcp",
            "authorization_servers": [iss],
            "bearer_methods_supported": ["header"],
            "scopes_supported": ["mcp"],
        }

    def register_client(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        redirect_uris = payload.get("redirect_uris") or []
        if not isinstance(redirect_uris, list) or not all(isinstance(u, str) for u in redirect_uris):
            return 400, {"error": "invalid_client_metadata", "error_description": "redirect_uris must be a list of strings"}
        client_name = str(payload.get("client_name") or "mcp-client")
        client_id = f"hub_client_{secrets.token_urlsafe(12)}"
        am = str(payload.get("token_endpoint_auth_method") or "client_secret_post")
        if am not in {"none", "client_secret_post", "client_secret_basic"}:
            am = "client_secret_post"
        client_secret = f"hub_cs_{secrets.token_urlsafe(24)}" if am != "none" else ""
        rec = OAuthClient(
            client_id=client_id,
            client_name=client_name,
            redirect_uris=list(redirect_uris),
            client_secret=client_secret,
        )
        with self._lock:
            self._clients[client_id] = rec
            self._save_state()
        out = {
            "client_id": client_id,
            "client_id_issued_at": int(time.time()),
            "client_name": client_name,
            "redirect_uris": list(redirect_uris),
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": am,
            "scope": str(payload.get("scope") or "mcp"),
        }
        if am != "none":
            out["client_secret"] = client_secret
            out["client_secret_expires_at"] = 0
        return 201, out

    def render_authorize_page(self, params: dict[str, str], *, error: str = "") -> str:
        client_id = html.escape(params.get("client_id", ""))
        redirect_uri = html.escape(params.get("redirect_uri", ""))
        state = html.escape(params.get("state", ""))
        scope = html.escape(params.get("scope", "mcp"))
        code_challenge = html.escape(params.get("code_challenge", ""))
        code_challenge_method = html.escape(params.get("code_challenge_method", "S256"))
        err_html = f'<p style="color:#c0392b;font-weight:600">{html.escape(error)}</p>' if error else ""
        pw_field = (
            '<label style="display:block;margin:12px 0 4px">Hub Admin Key / Passphrase</label>'
            '<input type="password" name="passphrase" required '
            'style="width:100%;padding:8px;box-sizing:border-box;border:1px solid #ccc;border-radius:6px">'
            if self.passphrase
            else '<p style="color:#555;font-size:13px">No passphrase configured (dev/local mode).</p>'
        )
        return f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" type="image/png" sizes="256x256" href="/icon.png">
<link rel="shortcut icon" href="/favicon.ico">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<title>Authorize Swarm Task Hub</title></head>
<body style="font-family:system-ui,-apple-system,sans-serif;max-width:420px;margin:48px auto;padding:24px;border:1px solid #e5e7eb;border-radius:12px">
  <div style="display:flex;align-items:center;gap:12px;margin-bottom:12px">
    <img src="/icon.png" alt="Swarm Task Hub" width="44" height="44" style="border-radius:10px">
    <h2 style="margin:0">Authorize Swarm Task Hub</h2>
  </div>
  <p style="font-size:14px;color:#444">Client <code>{client_id}</code> requests scope <code>{scope}</code>.</p>
  {err_html}
  <form method="POST" action="/oauth/authorize">
    <input type="hidden" name="client_id" value="{client_id}">
    <input type="hidden" name="redirect_uri" value="{redirect_uri}">
    <input type="hidden" name="state" value="{state}">
    <input type="hidden" name="scope" value="{scope}">
    <input type="hidden" name="code_challenge" value="{code_challenge}">
    <input type="hidden" name="code_challenge_method" value="{code_challenge_method}">
    {pw_field}
    <button type="submit" style="margin-top:16px;width:100%;padding:10px;background:#111827;color:#fff;border:none;border-radius:8px;font-size:15px;cursor:pointer">
      Approve Connection
    </button>
  </form>
</body>
</html>"""

    def approve_authorization(self, form: dict[str, str]) -> tuple[bool, str]:
        """Validate passphrase (if set) & PKCE params; return (ok, redirect_url_or_error)."""
        client_id = form.get("client_id", "").strip()
        redirect_uri = form.get("redirect_uri", "").strip()
        state = form.get("state", "")
        scope = form.get("scope", "mcp").strip() or "mcp"
        code_challenge = form.get("code_challenge", "").strip()
        method = form.get("code_challenge_method", "S256").strip() or "S256"
        provided_pw = form.get("passphrase", "")

        if not client_id or not redirect_uri:
            return False, "Missing client_id or redirect_uri"
        if self.passphrase and not hmac.compare_digest(provided_pw, self.passphrase):
            return False, "Invalid admin key / passphrase"
        if method != "S256":
            return False, "Only PKCE code_challenge_method=S256 is supported"
        if not code_challenge:
            return False, "PKCE code_challenge is required"

        with self._lock:
            client = self._clients.get(client_id)
            if client is None:
                return False, "Unknown client_id"
            if client.redirect_uris and redirect_uri not in client.redirect_uris:
                return False, "redirect_uri does not match registered client"

            code = f"hub_code_{secrets.token_urlsafe(24)}"
            self._codes[code] = AuthCodeRecord(
                code=code,
                client_id=client_id,
                redirect_uri=redirect_uri,
                code_challenge=code_challenge,
                code_challenge_method=method,
                scope=scope,
                expires_at=time.time() + self.auth_code_ttl,
            )

        query = {"code": code}
        if state:
            query["state"] = state
        sep = "&" if "?" in redirect_uri else "?"
        return True, f"{redirect_uri}{sep}{urlencode(query)}"

    def _verify_client_auth(
        self,
        expected_client_id: str,
        form: dict[str, str],
        basic_auth: tuple[str, str] | None = None,
    ) -> tuple[bool, str]:
        provided_id = ""
        provided_secret = ""
        if basic_auth is not None:
            provided_id, provided_secret = basic_auth
        else:
            provided_id = form.get("client_id", "").strip()
            provided_secret = form.get("client_secret", "")

        if provided_id and provided_id != expected_client_id:
            return False, "client_id mismatch"

        client = self._clients.get(expected_client_id)
        if client and client.client_secret:
            if not provided_secret or not hmac.compare_digest(provided_secret, client.client_secret):
                return False, "Invalid client_secret"
        return True, ""

    def exchange_token(
        self,
        form: dict[str, str],
        *,
        basic_auth: tuple[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        grant_type = form.get("grant_type", "").strip()
        now = time.time()

        if grant_type == "authorization_code":
            code = form.get("code", "").strip()
            verifier = form.get("code_verifier", "").strip()
            redirect_uri = form.get("redirect_uri", "").strip()
            with self._lock:
                rec = self._codes.get(code)
                if rec is None:
                    return 400, {"error": "invalid_grant", "error_description": "Unknown or already used code"}
                auth_ok, auth_err = self._verify_client_auth(rec.client_id, form, basic_auth)
                if not auth_ok:
                    return 401, {"error": "invalid_client", "error_description": auth_err}
                self._codes.pop(code, None)
            if now > rec.expires_at:
                return 400, {"error": "invalid_grant", "error_description": "Authorization code expired"}
            if redirect_uri and redirect_uri != rec.redirect_uri:
                return 400, {"error": "invalid_grant", "error_description": "redirect_uri mismatch"}
            if rec.code_challenge:
                if not verifier or not hmac.compare_digest(_b64url_sha256(verifier), rec.code_challenge):
                    return 400, {"error": "invalid_grant", "error_description": "PKCE code_verifier mismatch"}
            return 200, self._issue_tokens(rec.client_id, rec.scope)

        if grant_type == "refresh_token":
            rt = form.get("refresh_token", "").strip()
            with self._lock:
                old = self._refresh_tokens.get(rt)
                if old is None:
                    return 400, {"error": "invalid_grant", "error_description": "Invalid refresh_token"}
                auth_ok, auth_err = self._verify_client_auth(old.client_id, form, basic_auth)
                if not auth_ok:
                    return 401, {"error": "invalid_client", "error_description": auth_err}
                self._refresh_tokens.pop(rt, None)
                self._access_tokens.pop(old.access_token, None)
            return 200, self._issue_tokens(old.client_id, old.scope)

        return 400, {"error": "unsupported_grant_type", "error_description": f"Unsupported grant_type: {grant_type}"}

    def revoke_token(self, token: str | None) -> bool:
        tok = (token or "").strip()
        if not tok:
            return False
        removed = False
        with self._lock:
            rec = self._access_tokens.pop(tok, None)
            if rec is not None:
                self._refresh_tokens.pop(rec.refresh_token, None)
                removed = True
            else:
                rec = self._refresh_tokens.pop(tok, None)
                if rec is not None:
                    self._access_tokens.pop(rec.access_token, None)
                    removed = True
            if removed:
                self._save_state()
        return removed

    def _issue_tokens(self, client_id: str, scope: str) -> dict[str, Any]:
        access_token = f"hub_at_{secrets.token_urlsafe(32)}"
        refresh_token = f"hub_rt_{secrets.token_urlsafe(32)}"
        rec = TokenRecord(
            access_token=access_token,
            refresh_token=refresh_token,
            client_id=client_id,
            scope=scope,
            expires_at=time.time() + self.access_token_ttl,
        )
        with self._lock:
            self._access_tokens[access_token] = rec
            self._refresh_tokens[refresh_token] = rec
            self._save_state()
        return {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_type": "Bearer",
            "expires_in": self.access_token_ttl,
            "scope": scope,
        }

    def is_valid_access_token(self, token: str | None) -> bool:
        if not token:
            return False
        now = time.time()
        with self._lock:
            rec = self._access_tokens.get(token)
            if rec is None:
                return False
            if now > rec.expires_at:
                self._access_tokens.pop(token, None)
                return False
            return True
