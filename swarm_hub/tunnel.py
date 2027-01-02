"""Zero-dependency public HTTPS tunnel helper for `hubctl serve-http`.

Allows users without a Cloudflare account, domain, or VPS to expose a single
Hub MCP endpoint over HTTPS for Gemini / ChatGPT connectors:

- ``quick``: Cloudflare Quick Tunnel (``cloudflared`` -> ``*.trycloudflare.com``)
- ``ssh``: ``localhost.run`` via system ``ssh`` (``*.lhr.life``)
- ``funnel``: Tailscale Funnel (stable ``*.ts.net`` HTTPS URL)
- ``auto``: tries ``quick`` first, falls back to ``ssh`` on failure/429
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import List, Optional

QUICK_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
SSH_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.lhr\.life")
TS_URL_RE = re.compile(r"https://[a-zA-Z0-9.-]+\.ts\.net")


def parse_tunnel_url(text: str, provider: str) -> Optional[str]:
    """Extract a public HTTPS tunnel URL from provider stdout/stderr."""
    if provider == "quick":
        m = QUICK_URL_RE.search(text)
    elif provider == "ssh":
        m = SSH_URL_RE.search(text)
    elif provider == "funnel":
        m = TS_URL_RE.search(text)
    else:
        return None
    return m.group(0).rstrip("/") if m else None


@dataclass
class TunnelSession:
    provider: str
    public_url: str
    process: Optional[subprocess.Popen] = None
    ephemeral: bool = True
    _stopped: bool = field(default=False, init=False)

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()


def _wait_for_url(
    proc: subprocess.Popen,
    provider: str,
    timeout_seconds: float,
) -> tuple[Optional[str], str]:
    found: List[str] = []
    lines: List[str] = []
    lock = threading.Lock()
    done = threading.Event()

    def _reader() -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.strip()
            if not line:
                continue
            with lock:
                lines.append(line)
                if len(lines) > 40:
                    lines.pop(0)
            url = parse_tunnel_url(line, provider)
            if url and not found:
                found.append(url)
                done.set()

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if done.wait(timeout=0.1):
            break
        if proc.poll() is not None:
            break
    with lock:
        tail = "\n".join(lines[-8:])
    return (found[0] if found else None), tail


def start_quick_tunnel(local_port: int, timeout_seconds: float = 30.0) -> TunnelSession:
    binary = shutil.which("cloudflared")
    if not binary:
        raise RuntimeError("cloudflared not found in PATH (install cloudflared or use --tunnel ssh / funnel)")
    cmd = [
        binary,
        "tunnel",
        "--no-autoupdate",
        "--url",
        f"http://127.0.0.1:{local_port}",
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    url, tail = _wait_for_url(proc, "quick", timeout_seconds)
    if not url:
        proc.terminate()
        raise RuntimeError(f"Cloudflare Quick Tunnel did not return a URL: {tail or 'timeout'}")
    return TunnelSession(provider="quick", public_url=url, process=proc, ephemeral=True)


def start_ssh_tunnel(local_port: int, timeout_seconds: float = 30.0) -> TunnelSession:
    binary = shutil.which("ssh")
    if not binary:
        raise RuntimeError("ssh not found in PATH (install OpenSSH client)")
    cmd = [
        binary,
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ServerAliveInterval=30",
        "-o", "ExitOnForwardFailure=yes",
        "-R", f"80:127.0.0.1:{local_port}",
        "nokey@localhost.run",
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    url, tail = _wait_for_url(proc, "ssh", timeout_seconds)
    if not url:
        proc.terminate()
        raise RuntimeError(f"localhost.run SSH tunnel did not return a URL: {tail or 'timeout'}")
    return TunnelSession(provider="ssh", public_url=url, process=proc, ephemeral=True)


def start_tailscale_funnel(local_port: int, timeout_seconds: float = 20.0) -> TunnelSession:
    binary = shutil.which("tailscale")
    if not binary:
        raise RuntimeError("tailscale not found in PATH (install Tailscale and enable Funnel)")
    status_proc = subprocess.run(
        [binary, "status", "--json"],
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
    )
    if status_proc.returncode != 0:
        raise RuntimeError(f"tailscale status failed: {status_proc.stderr.strip() or status_proc.stdout.strip()}")
    try:
        data = json.loads(status_proc.stdout)
        dns_name = str(data.get("Self", {}).get("DNSName", "")).rstrip(".")
    except (ValueError, AttributeError) as exc:
        raise RuntimeError(f"failed to parse tailscale status JSON: {exc}") from exc
    if not dns_name:
        raise RuntimeError("tailscale Self.DNSName is empty; make sure Tailscale is logged in")

    funnel_proc = subprocess.run(
        [binary, "funnel", "--bg", f"http://127.0.0.1:{local_port}"],
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
    )
    if funnel_proc.returncode != 0:
        # Older tailscale CLI accepts bare port
        funnel_proc = subprocess.run(
            [binary, "funnel", "--bg", str(local_port)],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    if funnel_proc.returncode != 0:
        detail = (funnel_proc.stderr or funnel_proc.stdout).strip()
        raise RuntimeError(f"tailscale funnel failed: {detail}")

    return TunnelSession(
        provider="funnel",
        public_url=f"https://{dns_name}",
        process=None,
        ephemeral=False,
    )


def start_tunnel(provider: str, local_port: int, timeout_seconds: float = 30.0) -> TunnelSession:
    """Start a public HTTPS tunnel for ``127.0.0.1:<local_port>``."""
    p = (provider or "none").strip().lower()
    if p == "quick":
        return start_quick_tunnel(local_port, timeout_seconds=timeout_seconds)
    if p == "ssh":
        return start_ssh_tunnel(local_port, timeout_seconds=timeout_seconds)
    if p == "funnel":
        return start_tailscale_funnel(local_port, timeout_seconds=timeout_seconds)
    if p == "auto":
        try:
            return start_quick_tunnel(local_port, timeout_seconds=timeout_seconds)
        except RuntimeError as quick_exc:
            print(
                f"[swarm-hub] Quick Tunnel unavailable ({quick_exc}); falling back to localhost.run SSH...",
                flush=True,
            )
            return start_ssh_tunnel(local_port, timeout_seconds=timeout_seconds)
    raise ValueError(f"Unsupported tunnel provider: {provider}")
