#!/usr/bin/env python3
"""Pure Python standard-library WebSocket JSON-RPC client for TrueNAS SCALE.

Communicates with TrueNAS SCALE via RFC 6455 WebSocket at /websocket, avoiding
all deprecated REST API endpoints (which TrueNAS removes in version 26.04).
Uses only stdlib: socket, ssl, base64, struct, json, os, uuid, urllib.parse.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import socket
import ssl
import struct
import uuid
from typing import Self
from urllib.parse import urlparse

from ..base_driver import DriverError

log = logging.getLogger(__name__)


class TrueNASWSClient:
    """RFC 6455 WebSocket client communicating with TrueNAS middleware."""

    def __init__(
        self,
        endpoint: str,
        api_token: str,
        verify_ssl: bool = True,
        timeout: int = 30,
    ) -> None:
        self.endpoint = endpoint
        self.api_token = api_token
        self.verify_ssl = verify_ssl
        self.timeout = timeout
        self.sock: socket.socket | ssl.SSLSocket | None = None
        self._buf = bytearray()
        self._session_id: str | None = None

    def connect(self) -> None:
        """Establish WebSocket connection, perform handshake, and authenticate."""
        parsed = urlparse(self.endpoint)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme in ("https", "wss") else 80)
        use_ssl = parsed.scheme in ("https", "wss") or port == 443

        raw_sock = socket.create_connection((host, port), timeout=self.timeout)
        if use_ssl:
            ctx = ssl.create_default_context()
            if not self.verify_ssl:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            self.sock = ctx.wrap_socket(
                raw_sock, server_hostname=host if self.verify_ssl else None
            )
        else:
            self.sock = raw_sock

        # RFC 6455 HTTP Upgrade request
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_header = (
            f"{host}:{port}"
            if (use_ssl and port != 443) or (not use_ssl and port != 80)
            else host
        )
        upgrade_req = (
            f"GET /websocket HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(upgrade_req.encode("utf-8"))

        header_bytes = b""
        while b"\r\n\r\n" not in header_bytes:
            chunk = self.sock.recv(1024)
            if not chunk:
                raise DriverError(
                    f"TrueNAS closed connection during WebSocket upgrade on {self.endpoint}"
                )
            header_bytes += chunk

        status_line = header_bytes.split(b"\r\n", 1)[0].decode(
            "utf-8", errors="replace"
        )
        if "101" not in status_line:
            raise DriverError(
                f"TrueNAS WebSocket handshake failed (HTTP status: {status_line})"
            )

        # Retain any bytes received after the HTTP handshake header
        rem = header_bytes.split(b"\r\n\r\n", 1)[1]
        self._buf = bytearray(rem)

        # Step 1: TrueNAS DDP protocol connection handshake
        self._send_frame(
            0x01, json.dumps({"msg": "connect", "version": "1"}).encode("utf-8")
        )
        conn_resp = self._recv_msg()
        if conn_resp.get("msg") != "connected":
            raise DriverError(f"TrueNAS WebSocket connection rejected: {conn_resp}")
        self._session_id = conn_resp.get("session")

        # Step 2: Authenticate with API token
        auth_ok = self.call("auth.login_with_api_key", [self.api_token])
        if not auth_ok:
            raise DriverError(
                "TrueNAS API token was rejected over WebSocket (invalid or expired token)"
            )
        log.debug(
            "TrueNAS WebSocket authenticated successfully (session=%s)",
            self._session_id,
        )

    def _read_exact(self, n: int) -> bytes:
        if not self.sock:
            raise DriverError("WebSocket is not connected")
        while len(self._buf) < n:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise EOFError("WebSocket connection closed unexpectedly by TrueNAS")
            self._buf.extend(chunk)
        data = bytes(self._buf[:n])
        del self._buf[:n]
        return data

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        """Construct and send an RFC 6455 client frame with random 4-byte mask."""
        if not self.sock:
            raise DriverError("WebSocket is not connected")
        mask = os.urandom(4)
        length = len(payload)
        if length <= 125:
            hdr = bytes([0x80 | opcode, 0x80 | length])
        elif length <= 65535:
            hdr = bytes([0x80 | opcode, 0x80 | 126]) + struct.pack("!H", length)
        else:
            hdr = bytes([0x80 | opcode, 0x80 | 127]) + struct.pack("!Q", length)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(hdr + mask + masked)

    def _recv_msg(self) -> dict:
        """Receive and unpack the next WebSocket message, reassembling fragmented frames."""
        msg_payload = bytearray()
        msg_opcode: int | None = None

        while True:
            hdr_bytes = self._read_exact(2)
            b1, b2 = struct.unpack("!BB", hdr_bytes)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]

            payload = self._read_exact(length)

            if opcode == 0x08:  # Close frame
                self.close()
                raise DriverError("TrueNAS closed WebSocket connection")
            elif opcode == 0x09:  # Ping frame -> respond with Pong (0x0A)
                self._send_frame(0x0A, payload)
                continue
            elif opcode == 0x0A:  # Pong frame -> ignore
                continue
            elif opcode in (0x01, 0x02):  # Start of text or binary message
                msg_opcode = opcode
                msg_payload.extend(payload)
                if fin:
                    return json.loads(msg_payload.decode("utf-8"))
            elif opcode == 0x00:  # Continuation frame
                if msg_opcode is None:
                    raise DriverError(
                        "Unexpected WebSocket continuation frame (0x00) without initial frame"
                    )
                msg_payload.extend(payload)
                if fin:
                    return json.loads(msg_payload.decode("utf-8"))
            else:
                raise DriverError(f"Unsupported WebSocket opcode: 0x{opcode:02x}")

    def call(self, method: str, params: list | None = None) -> object:
        """Call a TrueNAS RPC method over WebSocket and return the result."""
        req_id = str(uuid.uuid4())
        msg = {
            "msg": "method",
            "method": method,
            "params": params or [],
            "id": req_id,
        }
        self._send_frame(0x01, json.dumps(msg).encode("utf-8"))

        while True:
            resp = self._recv_msg()
            if resp.get("msg") == "result" and resp.get("id") == req_id:
                if "error" in resp:
                    err = resp["error"]
                    err_msg = err.get("message") if isinstance(err, dict) else str(err)
                    raise DriverError(f"TrueNAS WS {method} error: {err_msg}")
                return resp.get("result")

    def close(self) -> None:
        """Gracefully close the WebSocket connection."""
        if self.sock:
            try:
                self._send_frame(0x08, b"")
                self.sock.close()
            except (OSError, ConnectionError) as exc:
                log.debug("WebSocket close suppressed: %s", exc)
            finally:
                self.sock = None

    def __enter__(self) -> Self:
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()
