#!/usr/bin/env python3
"""Mihomo / Clash REST controller client supporting both TCP and Unix domain sockets."""
from __future__ import annotations

import http.client
import json
import os
import socket
import urllib.parse
from typing import Any, Dict, Optional, Tuple

from .common import expand_path, read_secret_line


class ControllerError(RuntimeError):
    """Raised when a mihomo controller request fails."""


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = 15.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


class MihomoController:
    def __init__(
        self,
        tcp_addr: Optional[str] = None,
        secret: Optional[str] = None,
        unix_socket: Optional[str] = None,
        timeout: float = 15.0,
    ) -> None:
        self.tcp_addr = tcp_addr
        self.secret = secret
        self.unix_socket = expand_path(unix_socket) if unix_socket else None
        self.timeout = timeout

    @classmethod
    def from_profile(cls, profile: Dict[str, Any], timeout: float = 15.0) -> "MihomoController":
        ctl = profile.get("controller") or {}
        mode = ctl.get("mode", "tcp")
        pdir = profile.get("_profile_dir")
        unix_sock = expand_path(ctl.get("unix_socket"), pdir) if ctl.get("unix_socket") else None
        tcp_addr = ctl.get("listen")
        secret = None
        secret_file = expand_path(ctl.get("secret_file"), pdir) if ctl.get("secret_file") else None
        if secret_file and os.path.exists(secret_file) and os.path.getsize(secret_file) > 0:
            secret = read_secret_line(secret_file)
        if mode == "unix":
            return cls(tcp_addr=None, secret=None, unix_socket=unix_sock, timeout=timeout)
        if mode == "tcp":
            return cls(tcp_addr=tcp_addr, secret=secret, unix_socket=None, timeout=timeout)
        if mode == "both":
            if unix_sock and os.path.exists(unix_sock):
                return cls(tcp_addr=tcp_addr, secret=secret, unix_socket=unix_sock, timeout=timeout)
            return cls(tcp_addr=tcp_addr, secret=secret, unix_socket=None, timeout=timeout)
        return cls(tcp_addr=None, secret=None, unix_socket=None, timeout=timeout)

    def _open_conn(self) -> http.client.HTTPConnection:
        if self.unix_socket:
            return _UnixHTTPConnection(self.unix_socket, timeout=self.timeout)
        if self.tcp_addr:
            host, port_s = self.tcp_addr.rsplit(":", 1)
            return http.client.HTTPConnection(host, int(port_s), timeout=self.timeout)
        raise ControllerError("Controller is not configured (neither unix_socket nor tcp_addr)")

    def request(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Tuple[int, bytes]:
        headers: Dict[str, str] = {}
        if self.secret:
            headers["Authorization"] = f"Bearer {self.secret}"
        payload: Optional[bytes] = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn = self._open_conn()
        try:
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, data
        except OSError as exc:
            raise ControllerError(f"{method} {path} failed: {exc}") from exc
        finally:
            conn.close()

    def request_json(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        status, raw = self.request(method, path, body=body)
        if status >= 400:
            text = raw.decode("utf-8", errors="replace")[:300]
            raise ControllerError(f"{method} {path} returned HTTP {status}: {text}")
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def is_alive(self) -> bool:
        try:
            status, _ = self.request("GET", "/version")
            return status == 200
        except ControllerError:
            return False

    def version(self) -> Dict[str, Any]:
        return self.request_json("GET", "/version")

    def reload_config(self, config_path: str, force: bool = True) -> None:
        qs = "?force=true" if force else ""
        abs_path = os.path.abspath(config_path)
        status, raw = self.request(
            "PUT",
            f"/configs{qs}",
            body={"path": abs_path},
        )
        if status == 400 and os.path.exists(abs_path):
            # mihomo rejects 'path' outside its '-d' home directory; fall back to inline payload
            with open(abs_path, "r", encoding="utf-8") as f:
                payload_text = f.read()
            status, raw = self.request(
                "PUT",
                f"/configs{qs}",
                body={"payload": payload_text},
            )
        if status >= 400:
            text = raw.decode("utf-8", errors="replace")[:300]
            raise ControllerError(f"Reload failed (HTTP {status}): {text}")

    def get_proxies(self) -> Dict[str, Any]:
        data = self.request_json("GET", "/proxies")
        return data.get("proxies", {})

    def get_proxy(self, name: str) -> Dict[str, Any]:
        enc = urllib.parse.quote(name, safe="")
        return self.request_json("GET", f"/proxies/{enc}")

    def select_proxy(self, group_name: str, target_name: str) -> None:
        enc = urllib.parse.quote(group_name, safe="")
        status, raw = self.request("PUT", f"/proxies/{enc}", body={"name": target_name})
        if status >= 400:
            text = raw.decode("utf-8", errors="replace")[:300]
            raise ControllerError(f"Select {group_name} -> {target_name} failed (HTTP {status}): {text}")

    def unpin_fallback(self, group_name: str) -> bool:
        """Clear manual fixed selection on a fallback group so automatic failover resumes."""
        enc = urllib.parse.quote(group_name, safe="")
        status, _ = self.request("DELETE", f"/proxies/{enc}")
        return status < 400

    def delay_test(
        self,
        proxy_name: str,
        url: str = "http://www.gstatic.com/generate_204",
        timeout: int = 5000,
    ) -> Optional[int]:
        enc = urllib.parse.quote(proxy_name, safe="")
        qs = urllib.parse.urlencode({"url": url, "timeout": str(timeout)})
        status, raw = self.request("GET", f"/proxies/{enc}/delay?{qs}")
        if status >= 400 or not raw:
            return None
        try:
            return int(json.loads(raw.decode("utf-8")).get("delay"))  # type: ignore[arg-type]
        except (ValueError, TypeError, json.JSONDecodeError):
            return None
