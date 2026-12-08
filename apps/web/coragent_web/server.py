"""Read-only HTTP transport for the independent CoRAgent Web component."""

from __future__ import annotations

import ipaddress
import json
import secrets
import socket
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import parse_qs, unquote, urlparse

from .provider import ProviderClient, ProviderClientError
from .reloader import ReleaseWatcher


STATIC_FILES = {
    "index.html": "text/html; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "logo.svg": "image/svg+xml",
    "favicon.svg": "image/svg+xml",
}
STATIC_ROOT = Path(__file__).resolve().parents[1] / "static"


def serve(
    host: str,
    port: int,
    state_dir: str | Path,
    *,
    provider_command: str | Path | Sequence[str],
    workspace_roots: Sequence[str | Path] | None = None,
    release_entrypoint: str | Path | None = None,
    loaded_entrypoint: str | Path | None = None,
    release_poll_interval: float = 1.0,
    auth_token: str | None = None,
    base_path: str = "",
    access_log: bool = False,
) -> bool:
    client = ProviderClient(provider_command, state_dir, workspace_roots=workspace_roots)
    server = create_server(
        host,
        port,
        state_dir,
        provider=client,
        auth_token=auth_token,
        base_path=base_path,
        access_log=access_log,
    )
    watcher = None
    if release_entrypoint is not None:
        watcher = ReleaseWatcher(
            release_entrypoint,
            loaded_entrypoint=loaded_entrypoint,
            poll_interval=release_poll_interval,
        )
        watcher.start(server.shutdown)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        if watcher is not None:
            watcher.stop()
    return bool(watcher and watcher.restart_requested)


class _ThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True


class _IPv6ThreadingHTTPServer(_ThreadingHTTPServer):
    address_family = socket.AF_INET6


def _is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _host_allowed_for_loopback(header: str, bound_host: str) -> bool:
    value = header.strip().lower()
    if not value:
        return False
    if value.startswith("["):
        end = value.find("]")
        if end == -1:
            return False
        hostname = value[1:end]
        rest = value[end + 1:]
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return False
    else:
        hostname, sep, port = value.rpartition(":")
        if sep and port.isdigit():
            pass
        else:
            hostname = value
    if hostname == "localhost" or hostname == bound_host.lower():
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _normalize_base_path(value: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned or cleaned == "/":
        return ""
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    return cleaned.rstrip("/")


def create_server(
    host: str,
    port: int,
    state_dir: str | Path,
    *,
    provider: ProviderClient,
    auth_token: str | None = None,
    base_path: str = "",
    access_log: bool = False,
) -> ThreadingHTTPServer:
    # The provider owns state directory validation and all workspace locations.
    client = provider
    server_cls = _ThreadingHTTPServer
    try:
        if ipaddress.ip_address(host).version == 6:
            server_cls = _IPv6ThreadingHTTPServer
    except ValueError:
        pass
    return server_cls(
        (host, port),
        _make_handler(
            client,
            auth_token=auth_token,
            bound_host=host,
            base_path=_normalize_base_path(base_path),
            access_log=access_log,
        ),
    )


def _make_handler(
    provider: ProviderClient,
    *,
    auth_token: str | None = None,
    bound_host: str = "127.0.0.1",
    base_path: str = "",
    access_log: bool = False,
):
    class ExplorerHandler(BaseHTTPRequestHandler):
        server_version = "coragent-web/1.0"

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            route_path = parsed.path
            if base_path:
                if route_path == base_path:
                    route_path = "/"
                elif route_path.startswith(base_path + "/"):
                    route_path = route_path[len(base_path):]
                else:
                    self._send_error("unknown route", status=HTTPStatus.NOT_FOUND)
                    return
            try:
                if not auth_token and _is_loopback_host(bound_host):
                    host_header = self.headers.get("Host", "")
                    if not _host_allowed_for_loopback(host_header, bound_host):
                        self._send_error("Host header is not allowed", status=HTTPStatus.FORBIDDEN)
                        return
                if route_path == "/api/health":
                    self._send_json(
                        {
                            "ok": True,
                            "protocol": "research-snapshot/3",
                            "provider_protocol": "research-memory-provider/1",
                            "canonical": "Research memory",
                            "read_only": True,
                        }
                    )
                    return
                if auth_token and route_path.startswith("/api/"):
                    authorization = self.headers.get("Authorization", "")
                    expected = f"Bearer {auth_token}"
                    if not secrets.compare_digest(authorization, expected):
                        self._send_error("authentication required", status=HTTPStatus.UNAUTHORIZED)
                        return
                if route_path in {"/", "/index.html"}:
                    self._send_static("index.html")
                    return
                if route_path in {f"/{name}" for name in STATIC_FILES if name != "index.html"}:
                    self._send_static(route_path.removeprefix("/"))
                    return
                if route_path == "/api/workspaces":
                    self._send_json(provider.request("catalog"))
                    return
                if route_path.startswith("/api/workspace/"):
                    workspace_id, route = _parse_workspace_path(route_path)
                    query = {key: values[0] for key, values in parse_qs(parsed.query).items() if values}
                    self._send_json(
                        provider.request("route", workspace_id=workspace_id, route=route, query=query)
                    )
                    return
                self._send_error("unknown route", status=HTTPStatus.NOT_FOUND)
            except ProviderClientError as error:
                status = HTTPStatus.BAD_GATEWAY if error.retryable else HTTPStatus.BAD_REQUEST
                self._send_error(str(error), status=status, retryable=error.retryable)
            except (OSError, ValueError) as error:
                self._send_error(str(error), status=HTTPStatus.BAD_REQUEST)
            except Exception as error:  # noqa: BLE001 - the HTTP boundary always emits a bounded record
                print(f"coragent-web request failed: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
                self._send_error("Research memory request failed", status=HTTPStatus.INTERNAL_SERVER_ERROR, retryable=True)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            if access_log:
                print(f"coragent-web {self.address_string()} - {format % args}", file=sys.stderr, flush=True)

        def _send_static(self, name: str) -> None:
            if name not in STATIC_FILES:
                self._send_error("unknown static asset", status=HTTPStatus.NOT_FOUND)
                return
            path = STATIC_ROOT / name
            if not path.is_file() or path.is_symlink():
                self._send_error("static asset is unavailable", status=HTTPStatus.NOT_FOUND)
                return
            self._send_body(path.read_bytes(), content_type=STATIC_FILES[name])

        def _send_json(self, payload: Any, *, status: HTTPStatus = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
            self._send_body(body, status=status, content_type="application/json; charset=utf-8")

        def _send_error(
            self,
            message: str,
            *,
            status: HTTPStatus,
            retryable: bool = False,
        ) -> None:
            self._send_json(
                {
                    "schema_version": "research-memory-error/1",
                    "error": message[:4000] or "Research memory request failed",
                    "retryable": retryable,
                },
                status=status,
            )

        def _send_body(
            self,
            body: bytes,
            *,
            status: HTTPStatus = HTTPStatus.OK,
            content_type: str,
        ) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                return

    return ExplorerHandler


def _parse_workspace_path(path: str) -> tuple[str, str]:
    tail = path.removeprefix("/api/workspace/")
    parts = tail.split("/", 1)
    workspace_id = unquote(parts[0])
    if not workspace_id or workspace_id in {".", ".."} or "/" in workspace_id or "\\" in workspace_id:
        raise ValueError("unsafe workspace id")
    return workspace_id, parts[1].strip("/") if len(parts) > 1 else ""
