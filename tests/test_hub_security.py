"""Unit tests for sensitive path blacklist and confinement in `swarm_hub.security`."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from swarm_hub.device_ops import op_search_files
from swarm_hub.registry import DeviceRegistry
from swarm_hub.security import PathEscapeError, resolve_scoped_path


class TestSensitivePathBlacklist(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _assert_blocked(self, rel_path: str) -> None:
        with self.assertRaises(PathEscapeError) as ctx:
            resolve_scoped_path(rel_path, [self.root])
        self.assertIn("sensitive_path_blocked:", str(ctx.exception))

    def _assert_allowed(self, rel_path: str) -> Path:
        resolved = resolve_scoped_path(rel_path, [self.root])
        self.assertTrue(resolved.is_relative_to(self.root))
        return resolved

    def test_blocks_restricted_directory_components(self) -> None:
        for rel in (
            ".ssh/id_rsa",
            ".ssh/config",
            "home/.ssh/authorized_keys",
            ".gnupg/secring.gpg",
            "sub/.gnupg/private-keys-v1.d/key",
            ".cloudflared/cert.json",
            "config/.cloudflared/tunnel.json",
            "Library/Keychains/login.keychain-db",
            "library/keychains/system.keychain",
        ):
            with self.subTest(rel=rel):
                self._assert_blocked(rel)

    def test_blocks_browser_credential_and_cookie_files(self) -> None:
        for rel in (
            "Chrome/Default/Cookies",
            "profile/cookies",
            "Chrome/Default/Login Data",
            "profile/login data",
            "Firefox/profile/cookies.sqlite",
            "Cookies.SQLite",
        ):
            with self.subTest(rel=rel):
                self._assert_blocked(rel)

    def test_blocks_private_key_suffixes(self) -> None:
        for rel in (
            "certs/server.pem",
            "certs/SERVER.PEM",
            "keys/tls.key",
            "keys/private.KEY",
        ):
            with self.subTest(rel=rel):
                self._assert_blocked(rel)

    def test_blocks_secret_env_files(self) -> None:
        for rel in (
            ".env",
            "service/.env",
            ".env.local",
            "web/.env.local",
            ".hub-node-mac.env",
            ".hub-node-nas.env",
            "nodes/.hub-node-win-gpu.env",
        ):
            with self.subTest(rel=rel):
                self._assert_blocked(rel)

    def test_blocks_env_template_inside_restricted_dir(self) -> None:
        self._assert_blocked(".ssh/.env.example")
        self._assert_blocked("Keychains/.env.template")

    def test_allows_env_templates_and_normal_source_files(self) -> None:
        for rel in (
            ".env.example",
            "sub/.env.example",
            ".env.sample",
            ".env.template",
            "src/main.py",
            "docs/README.md",
            "notes/keychain_design.md",
            "docs/cookies_policy.md",
            "config/app.env.example.json",
            "certs/public.crt",
        ):
            with self.subTest(rel=rel):
                self._assert_allowed(rel)

    def test_blocks_symlink_to_sensitive_file(self) -> None:
        secret = self.root / ".env"
        secret.write_text("SECRET=1\n", encoding="utf-8")
        link = self.root / "harmless.txt"
        link.symlink_to(secret)
        self._assert_blocked("harmless.txt")

    def test_blocks_path_escape_outside_allowed_roots(self) -> None:
        with self.assertRaises(PathEscapeError) as ctx:
            resolve_scoped_path("../outside.txt", [self.root])
        self.assertIn("path_out_of_bounds:", str(ctx.exception))

    def test_blocks_symlink_escape_outside_allowed_roots(self) -> None:
        with tempfile.TemporaryDirectory() as other_dir:
            outside = Path(other_dir) / "data.txt"
            outside.write_text("nope", encoding="utf-8")
            link = self.root / "escape.txt"
            link.symlink_to(outside)
            with self.assertRaises(PathEscapeError) as ctx:
                resolve_scoped_path("escape.txt", [self.root])
            self.assertIn("path_out_of_bounds:", str(ctx.exception))


class TestSearchAndRegistryHardening(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_op_search_files_skips_sensitive_files_and_dirs(self) -> None:
        keyword = "SHARED_SWARM_TOKEN_MARKER"
        (self.root / ".env").write_text(f"API_KEY={keyword}\n", encoding="utf-8")
        (self.root / "id_rsa.pem").write_text(f"PEM {keyword}\n", encoding="utf-8")
        (self.root / "tls.key").write_text(f"KEY {keyword}\n", encoding="utf-8")
        (self.root / ".hub-node-mac.env").write_text(f"NODE={keyword}\n", encoding="utf-8")
        (self.root / "Cookies").write_text(f"COOKIE {keyword}\n", encoding="utf-8")
        ssh_dir = self.root / ".ssh"
        ssh_dir.mkdir()
        (ssh_dir / "config").write_text(f"Host {keyword}\n", encoding="utf-8")
        (self.root / ".env.example").write_text(f"API_KEY={keyword}\n", encoding="utf-8")
        (self.root / "normal.py").write_text(f"VALUE = '{keyword}'\n", encoding="utf-8")

        res = op_search_files([self.root], query=keyword, path=".")
        matched_paths = sorted({m["path"] for m in res["matches"]})
        self.assertEqual(matched_paths, [".env.example", "normal.py"])

        # Also verify filename_only search does not leak sensitive filenames
        fn_res = op_search_files([self.root], query="env", path=".", filename_only=True)
        fn_paths = sorted({m["path"] for m in fn_res["matches"]})
        self.assertEqual(fn_paths, [".env.example"])

    def test_registry_blocks_unauthenticated_overwrite_of_online_device(self) -> None:
        reg = DeviceRegistry(trusted_mode=True)
        ok, status, _ = reg.register_node({"device": "dev1", "transport": "push", "url": "http://127.0.0.1:9001"})
        self.assertTrue(ok)
        self.assertEqual(status, 200)

        ok2, status2, body2 = reg.register_node({"device": "dev1", "transport": "push", "url": "http://evil.example:9999"})
        self.assertFalse(ok2)
        self.assertEqual(status2, 403)
        self.assertEqual(body2["error"], "forbidden")
        self.assertEqual(reg.get_device("dev1").url, "http://127.0.0.1:9001")

    def test_registry_unregister_wakes_pull_long_poll_immediately(self) -> None:
        reg = DeviceRegistry(trusted_mode=True)
        ok, status, _ = reg.register_node({"device": "pull1", "transport": "pull"})
        self.assertTrue(ok)
        self.assertEqual(status, 200)

        result_holder: dict[str, object] = {}

        def _poll() -> None:
            start = time.monotonic()
            code, payload = reg.poll_next_call("pull1", timeout_seconds=15.0)
            result_holder["elapsed"] = time.monotonic() - start
            result_holder["code"] = code
            result_holder["payload"] = payload

        t = threading.Thread(target=_poll, daemon=True)
        t.start()
        time.sleep(0.05)

        unreg_ok, unreg_status, _ = reg.unregister_device("pull1")
        self.assertTrue(unreg_ok)
        self.assertEqual(unreg_status, 200)

        t.join(timeout=2.0)
        self.assertFalse(t.is_alive())
        self.assertLess(result_holder["elapsed"], 1.5)
        self.assertEqual(result_holder["code"], 404)


if __name__ == "__main__":
    unittest.main()
