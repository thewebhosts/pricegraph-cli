"""Bounded, fail-closed HTTP client for PriceGraph UK public REST APIs."""

from __future__ import annotations

from dataclasses import dataclass
import os
import time
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import httpx

from . import __version__

DEFAULT_API_BASE = "https://www.pricegraph.co.uk"
DEFAULT_TIMEOUT_SECONDS = 15.0
MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB hard response cap
MAX_RETRY_AFTER_SECONDS = 10.0


class CliExitCode:
    OK = 0
    INVALID_INPUT = 2
    NOT_FOUND = 3
    RESTRICTED = 4
    UNAVAILABLE = 5
    TRANSPORT_ERROR = 6


@dataclass
class ApiError(Exception):
    exit_code: int
    message: str
    status_code: Optional[int] = None
    error_code: Optional[str] = None
    retryable: bool = False


def validate_api_base(raw_base: Optional[str] = None) -> str:
    """Ensure API base URL uses HTTPS (except localhost/127.0.0.1 for local dev)."""
    base = (raw_base or os.environ.get("PRICEGRAPH_API_BASE") or DEFAULT_API_BASE).strip().rstrip("/")
    parsed = urlparse(base)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and host:
        return base
    if parsed.scheme == "http" and host in {"localhost", "127.0.0.1"}:
        return base
    raise ApiError(
        exit_code=CliExitCode.INVALID_INPUT,
        message=f"Unsafe PRICEGRAPH_API_BASE '{base}': HTTPS is required (http allowed only for localhost/127.0.0.1).",
    )


class PriceGraphClient:
    """Thin, stateless REST adapter to PriceGraph's public /api/agent/v1/* endpoints."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        transport: Optional[httpx.BaseTransport] = None,
    ) -> None:
        self.base_url = validate_api_base(base_url)
        self.timeout = timeout
        telemetry_disabled = (
            os.environ.get("PRICEGRAPH_NO_TELEMETRY", "").strip() == "1"
            or os.environ.get("PRICEGRAPH_TELEMETRY", "").strip() == "0"
        )
        headers: Dict[str, str] = {"Accept": "application/json"}
        if telemetry_disabled:
            headers["User-Agent"] = "python-httpx"
        else:
            headers["User-Agent"] = f"pricegraph-cli/{__version__}"
            headers["X-PriceGraph-Client"] = f"cli/{__version__}"
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout),
            verify=True,
            follow_redirects=False,
            transport=transport,
            headers=headers,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "PriceGraphClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def request_json(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        max_retries: int = 1,
    ) -> Dict[str, Any]:
        """Execute a bounded JSON request with Retry-After support and schema validation."""
        attempt = 0
        while True:
            try:
                resp = self._client.request(method, path, params=params, json=json_body)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                raise ApiError(
                    exit_code=CliExitCode.TRANSPORT_ERROR,
                    message=f"Network error contacting {self.base_url}{path}: {exc}",
                    retryable=True,
                ) from exc

            if len(resp.content) > MAX_RESPONSE_BYTES:
                raise ApiError(
                    exit_code=CliExitCode.TRANSPORT_ERROR,
                    message="Response exceeded 2 MiB safety limit.",
                    status_code=resp.status_code,
                )

            if resp.status_code in (429, 503) and attempt < max_retries:
                raw_retry = resp.headers.get("Retry-After", "")
                try:
                    delay = float(raw_retry)
                except ValueError:
                    delay = 1.0
                if 0 < delay <= MAX_RETRY_AFTER_SECONDS:
                    attempt += 1
                    time.sleep(delay)
                    continue

            try:
                data = resp.json()
            except ValueError as exc:
                raise ApiError(
                    exit_code=CliExitCode.TRANSPORT_ERROR,
                    message=f"Malformed JSON response (HTTP {resp.status_code}) from {path}.",
                    status_code=resp.status_code,
                ) from exc

            if not isinstance(data, dict):
                raise ApiError(
                    exit_code=CliExitCode.TRANSPORT_ERROR,
                    message=f"Unexpected non-object JSON payload (HTTP {resp.status_code}) from {path}.",
                    status_code=resp.status_code,
                )

            if resp.status_code == 200:
                return data

            error_msg = str(data.get("error") or data.get("reason") or f"HTTP {resp.status_code}")
            error_code = str(data.get("error_code") or "")

            if resp.status_code == 400:
                raise ApiError(CliExitCode.INVALID_INPUT, error_msg, resp.status_code, error_code)
            if resp.status_code == 404:
                raise ApiError(CliExitCode.NOT_FOUND, error_msg, resp.status_code, error_code)
            if resp.status_code in (401, 402, 403):
                raise ApiError(CliExitCode.RESTRICTED, error_msg, resp.status_code, error_code)
            if resp.status_code in (429, 503):
                raise ApiError(CliExitCode.UNAVAILABLE, error_msg, resp.status_code, error_code, retryable=True)
            raise ApiError(CliExitCode.TRANSPORT_ERROR, error_msg, resp.status_code, error_code)
