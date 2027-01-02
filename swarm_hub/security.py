"""Security primitives: path root confinement, constant-time auth, and per-device KeyStore."""

from __future__ import annotations

import fnmatch
import hmac
import os
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

REDACTED_FIELDS = frozenset(
    {
        "device_key",
        "admin_key",
        "bearer_token",
        "register_token",
        "node_token",
        "token",
        "secret",
        "authorization",
        "key",
        "minted_key",
        "upstream_headers",
    }
)


ALLOWED_ENV_TEMPLATES = frozenset(
    {
        ".env.example",
        ".env.sample",
        ".env.template",
    }
)

SENSITIVE_PATH_COMPONENTS = frozenset(
    {
        ".ssh",
        ".gnupg",
        ".cloudflared",
        "keychains",
        ".aws",
        ".kube",
        ".docker",
    }
)

SENSITIVE_BASENAMES = frozenset(
    {
        "cookies",
        "login data",
        "cookies.sqlite",
        ".env",
        ".env.local",
        ".netrc",
        ".git-credentials",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "credentials",
    }
)

SENSITIVE_SUFFIXES = (".pem", ".key", ".pfx", ".p12")


class PathEscapeError(PermissionError):
    """Raised when a requested path escapes all allowed_roots or hits the sensitive blacklist."""


def constant_time_eq(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def generate_secret_key(prefix: str = "dhk") -> str:
    return f"{prefix}_{secrets.token_urlsafe(32)}"


def resolve_secret_value(value: str | None, env_var: str | None = None) -> str | None:
    """Resolve a direct secret string or read from an environment variable."""
    if value:
        if value.startswith("env:"):
            return os.environ.get(value[4:], "") or None
        return value
    if env_var:
        return os.environ.get(env_var, "") or None
    return None


def normalize_roots(roots: Iterable[str | Path]) -> list[Path]:
    resolved: list[Path] = []
    for root in roots:
        p = Path(root).expanduser().resolve()
        if p not in resolved:
            resolved.append(p)
    if not resolved:
        raise ValueError("allowed_roots must contain at least one directory")
    return resolved


def is_within_root(candidate: Path, root: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def _strip_ntfs_ads(name: str) -> str:
    """Strip Windows NTFS alternate data stream suffixes (e.g. `.env::$DATA`)."""
    if ":" in name:
        return name.split(":", 1)[0].rstrip(" .")
    return name


def _check_sensitive_path(candidate: Path, raw_target: str | Path) -> None:
    """Block sensitive credential, key, and browser secret paths even within allowed_roots."""
    raw_str = str(raw_target)
    for part in candidate.parts:
        part_clean = _strip_ntfs_ads(part).lower() if os.name == "nt" or ":" in part else part.lower()
        if part_clean in SENSITIVE_PATH_COMPONENTS:
            raise PathEscapeError(
                f"sensitive_path_blocked: '{raw_target}' contains restricted component '{part}'"
            )

    raw_name = Path(raw_str).name.lower() if raw_str else candidate.name.lower()
    name_lower = _strip_ntfs_ads(candidate.name.lower())
    raw_name_clean = _strip_ntfs_ads(raw_name)

    for candidate_name in (name_lower, raw_name_clean):
        if candidate_name in ALLOWED_ENV_TEMPLATES:
            continue

        if candidate_name in SENSITIVE_BASENAMES:
            raise PathEscapeError(
                f"sensitive_path_blocked: '{raw_target}' matches restricted file '{candidate.name}'"
            )

        if fnmatch.fnmatch(candidate_name, ".hub-node-*.env"):
            raise PathEscapeError(
                f"sensitive_path_blocked: '{raw_target}' matches restricted pattern '.hub-node-*.env'"
            )

        if candidate_name.endswith(SENSITIVE_SUFFIXES):
            raise PathEscapeError(
                f"sensitive_path_blocked: '{raw_target}' has restricted private key suffix"
            )


def resolve_scoped_path(
    target: str | Path,
    allowed_roots: Iterable[str | Path],
    *,
    default_root: Path | None = None,
) -> Path:
    """Resolve `target` and guarantee it stays within `allowed_roots` and off the sensitive blacklist."""
    roots = normalize_roots(allowed_roots)
    base = default_root.resolve() if default_root is not None else roots[0]

    raw = Path(str(target)).expanduser()
    if raw.is_absolute():
        candidate = raw.resolve()
    else:
        candidate = (base / raw).resolve()

    if any(is_within_root(candidate, root) for root in roots):
        _check_sensitive_path(candidate, target)
        return candidate

    raise PathEscapeError(
        f"path_out_of_bounds: '{target}' resolves outside allowed_roots"
    )


def redact_dict(data: Any) -> Any:
    """Recursively strip sensitive keys before returning device info or logs."""
    if isinstance(data, dict):
        cleaned: dict[str, Any] = {}
        for k, v in data.items():
            if str(k).lower() in REDACTED_FIELDS:
                continue
            cleaned[k] = redact_dict(v)
        return cleaned
    if isinstance(data, list):
        return [redact_dict(item) for item in data]
    return data


@dataclass
class MintedKeyRecord:
    key: str
    device: str
    expires_at: float
    created_at: float
    label: str = ""


class KeyStore:
    """Thread-safe key store enforcing strict per-device key isolation.

    Supports:
    - Static per-device `device_key`
    - Dynamically minted short-lived task keys (`mint_key(device, ttl_seconds)`)
    - Optional global `admin_key` (allows calling any device + minting keys)
    - Optional local interactive `trusted_mode` (allows omitting keys locally)
    """

    def __init__(
        self,
        *,
        admin_key: str | None = None,
        trusted_mode: bool = False,
    ) -> None:
        self._lock = threading.RLock()
        self._admin_key: str | None = admin_key or None
        self._trusted_mode: bool = bool(trusted_mode)
        self._static_keys: dict[str, str] = {}
        self._minted_keys: dict[str, MintedKeyRecord] = {}

    @property
    def trusted_mode(self) -> bool:
        return self._trusted_mode

    @property
    def has_admin_key(self) -> bool:
        return bool(self._admin_key)

    def set_admin_key(self, admin_key: str | None) -> None:
        with self._lock:
            self._admin_key = admin_key or None

    def set_device_key(self, device: str, device_key: str | None) -> None:
        with self._lock:
            if device_key:
                self._static_keys[device] = device_key
            else:
                self._static_keys.pop(device, None)

    def get_device_key(self, device: str) -> str | None:
        """Internal use only (e.g. hub-to-node RPC forwarding). Never expose via MCP."""
        with self._lock:
            return self._static_keys.get(device)

    def has_device_key(self, device: str) -> bool:
        with self._lock:
            if device in self._static_keys:
                return True
            now = time.time()
            return any(
                rec.device == device and rec.expires_at > now
                for rec in self._minted_keys.values()
            )

    def is_admin(self, provided_key: str | None) -> bool:
        with self._lock:
            if self._trusted_mode and not provided_key:
                return True
            if self._admin_key and constant_time_eq(provided_key, self._admin_key):
                return True
            return False

    def mint_key(
        self,
        device: str,
        ttl_seconds: int = 3600,
        *,
        label: str = "",
        prefix: str = "dmk",
    ) -> dict[str, Any]:
        ttl = max(1, min(int(ttl_seconds), 86400 * 30))
        now = time.time()
        key = generate_secret_key(prefix=prefix)
        record = MintedKeyRecord(
            key=key,
            device=device,
            created_at=now,
            expires_at=now + ttl,
            label=label,
        )
        with self._lock:
            self._prune_expired_locked(now, keep_seconds=3600)
            self._minted_keys[key] = record
        return {
            "device": device,
            "device_key": key,
            "ttl_seconds": ttl,
            "created_at": now,
            "expires_at": record.expires_at,
            "expires_at_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(record.expires_at)),
            "label": label,
        }

    def _prune_expired_locked(self, now: float, keep_seconds: float = 3600) -> None:
        cutoff = now - keep_seconds
        expired = [k for k, rec in self._minted_keys.items() if rec.expires_at < cutoff]
        for k in expired:
            self._minted_keys.pop(k, None)

    def authorize_device(
        self,
        device: str,
        provided_key: str | None,
    ) -> tuple[bool, str, str]:
        """Validate that `provided_key` is permitted to access `device`.

        Returns `(ok, error_code, message)`.
        """
        with self._lock:
            # Local trusted interactive mode allows omitting key.
            if self._trusted_mode and not provided_key:
                return True, "", "trusted_mode"

            if not provided_key:
                return (
                    False,
                    "device_key_required",
                    f"Missing device_key for target device '{device}'",
                )

            # Admin key can access all devices.
            if self._admin_key and constant_time_eq(provided_key, self._admin_key):
                return True, "", "admin_key"

            # Static key belonging to target device.
            expected_static = self._static_keys.get(device)
            if expected_static and constant_time_eq(provided_key, expected_static):
                return True, "", "static_device_key"

            # Detect cross-device static key misuse explicitly.
            for other_dev, other_key in self._static_keys.items():
                if other_dev != device and constant_time_eq(provided_key, other_key):
                    return (
                        False,
                        "device_key_mismatch",
                        f"device_key_mismatch: provided key does not authorize target device '{device}'",
                    )

            # Check minted task keys (constant-time scan).
            now = time.time()
            matched_record: MintedKeyRecord | None = None
            for k, rec in self._minted_keys.items():
                if constant_time_eq(provided_key, k):
                    matched_record = rec
                    break

            if matched_record is not None:
                if matched_record.device != device:
                    return (
                        False,
                        "device_key_mismatch",
                        f"device_key_mismatch: provided task key is scoped to another device, not '{device}'",
                    )
                if matched_record.expires_at <= now:
                    return (
                        False,
                        "device_key_expired",
                        f"device_key_expired: task key for device '{device}' has expired",
                    )
                return True, "", "minted_device_key"

            return (
                False,
                "device_key_mismatch",
                f"device_key_mismatch: invalid device_key for target device '{device}'",
            )
