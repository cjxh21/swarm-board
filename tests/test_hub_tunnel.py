"""Unit tests for swarm_hub.tunnel URL parsing and CLI wiring."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from swarm_hub.cli import build_parser
from swarm_hub.tunnel import TunnelSession, parse_tunnel_url, start_tunnel


class TestTunnelParsing(unittest.TestCase):
    def test_parse_quick_tunnel_url(self) -> None:
        line = "INF |  https://gentle-breeze-1234.trycloudflare.com/  |"
        self.assertEqual(
            parse_tunnel_url(line, "quick"),
            "https://gentle-breeze-1234.trycloudflare.com",
        )
        self.assertIsNone(parse_tunnel_url("no url here", "quick"))

    def test_parse_ssh_tunnel_url(self) -> None:
        line = "a1b2c3d4.lhr.life tunneled with tls termination, https://a1b2c3d4.lhr.life"
        self.assertEqual(
            parse_tunnel_url(line, "ssh"),
            "https://a1b2c3d4.lhr.life",
        )
        self.assertIsNone(parse_tunnel_url("http://insecure.lhr.life", "ssh"))

    def test_parse_tailscale_funnel_url(self) -> None:
        line = "Available on the internet: https://my-box.tail12345.ts.net/"
        self.assertEqual(
            parse_tunnel_url(line, "funnel"),
            "https://my-box.tail12345.ts.net",
        )

    def test_auto_falls_back_to_ssh(self) -> None:
        ssh_session = TunnelSession(provider="ssh", public_url="https://demo.lhr.life")
        with (
            patch("swarm_hub.tunnel.start_quick_tunnel", side_effect=RuntimeError("429")),
            patch("swarm_hub.tunnel.start_ssh_tunnel", return_value=ssh_session) as mock_ssh,
        ):
            session = start_tunnel("auto", 8765)
            self.assertEqual(session.provider, "ssh")
            self.assertEqual(session.public_url, "https://demo.lhr.life")
            mock_ssh.assert_called_once()

    def test_invalid_provider_raises(self) -> None:
        with self.assertRaises(ValueError):
            start_tunnel("bogus", 8765)

    def test_cli_accepts_tunnel_flag(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["serve-http", "--oauth", "--tunnel", "auto"])
        self.assertEqual(args.tunnel, "auto")
        self.assertTrue(args.oauth)


if __name__ == "__main__":
    unittest.main()
