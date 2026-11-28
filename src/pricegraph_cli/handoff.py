"""Safe first-party website handoff, URL validation, and short-TTL result references."""

from __future__ import annotations

import json
import os
from pathlib import Path
import time
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
import webbrowser

from .client import ApiError, CliExitCode

RECENT_REFS_TTL_SECONDS = 900  # 15 minutes
MAX_RECENT_REFS = 25
APPROVED_HOSTS = {"www.pricegraph.co.uk", "pricegraph.co.uk"}


def get_refs_path() -> Path:
    override = os.environ.get("PRICEGRAPH_REFS_PATH", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".cache" / "pricegraph-cli" / "recent_refs.json"


def validate_first_party_product_url(raw_url: str, base_url: str) -> str:
    """Validate that a URL is a genuine first-party PriceGraph /product/* destination."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ApiError(CliExitCode.INVALID_INPUT, "Product URL is empty.")

    cleaned = raw_url.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ApiError(CliExitCode.INVALID_INPUT, "Product URL contains invalid control characters.")

    parsed = urlparse(cleaned)
    base_parsed = urlparse(base_url)
    base_host = (base_parsed.hostname or "").lower()
    host = (parsed.hostname or "").lower()

    if parsed.username or parsed.password:
        raise ApiError(CliExitCode.INVALID_INPUT, "Product URL must not contain credentials.")

    is_local_base = base_parsed.scheme == "http" and base_host in {"localhost", "127.0.0.1"}
    if is_local_base and host == base_host and parsed.scheme == "http":
        pass
    elif parsed.scheme == "https" and (host in APPROVED_HOSTS or (base_parsed.scheme == "https" and host == base_host)):
        pass
    else:
        raise ApiError(
            CliExitCode.INVALID_INPUT,
            f"Refusing to open non-PriceGraph or insecure URL: {cleaned}",
        )

    if parsed.path.startswith("/go/") or parsed.path == "/go":
        raise ApiError(
            CliExitCode.INVALID_INPUT,
            "Refusing to open affiliate redirect (/go/*) directly from CLI.",
        )

    if "\\" in parsed.path or "%2e" in parsed.path.lower() or any(seg in {".", ".."} for seg in parsed.path.split("/")):
        raise ApiError(
            CliExitCode.INVALID_INPUT,
            f"Product URL contains unsafe path traversal segment: {cleaned}",
        )

    if not parsed.path.startswith("/product/") or len(parsed.path) <= len("/product/"):
        raise ApiError(
            CliExitCode.INVALID_INPUT,
            f"Only canonical /product/<slug> pages may be opened (got '{parsed.path}').",
        )

    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", parsed.query, ""))


def apply_cli_attribution(product_url: str, *, include_utm: bool = True) -> str:
    """Append approved first-party acquisition marker (utm_source=cli) without altering canonical URLs."""
    if not include_utm:
        return product_url
    parsed = urlparse(product_url)
    params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=False) if k != "utm_source"]
    params.append(("utm_source", "cli"))
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", urlencode(params), ""))


def save_recent_refs(items: List[Dict[str, str]], base_url: str, now: Optional[float] = None) -> None:
    """Persist bounded, short-TTL product page references (no prices/offers/catalogue cache)."""
    refs_path = get_refs_path()
    ts = float(now if now is not None else time.time())
    bounded = []
    for idx, it in enumerate(items[:MAX_RECENT_REFS], start=1):
        purl = it.get("product_url") or ""
        if not purl:
            continue
        bounded.append({
            "index": idx,
            "gtin": it.get("gtin") or "",
            "slug": it.get("slug") or "",
            "name": (it.get("name") or "")[:120],
            "product_url": purl,
        })
    payload = {
        "saved_at": ts,
        "ttl_seconds": RECENT_REFS_TTL_SECONDS,
        "base_url": base_url,
        "items": bounded,
    }
    try:
        refs_path.parent.mkdir(parents=True, exist_ok=True)
        refs_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except OSError:
        # Non-fatal if cache dir is read-only
        pass


def resolve_recent_ref(index: int, base_url: str, now: Optional[float] = None) -> Dict[str, str]:
    """Resolve a 1-based numbered reference, failing closed if missing, expired, or mismatched."""
    if index < 1:
        raise ApiError(CliExitCode.INVALID_INPUT, "Selection index must be >= 1.")

    refs_path = get_refs_path()
    if not refs_path.exists():
        raise ApiError(
            CliExitCode.NOT_FOUND,
            "No recent search/deals/batch results found. Run 'pricegraph search <query>' first or pass a GTIN/URL.",
        )

    try:
        data = json.loads(refs_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ApiError(CliExitCode.INVALID_INPUT, f"Could not read recent result references: {exc}") from exc

    ts = float(now if now is not None else time.time())
    saved_at = float(data.get("saved_at") or 0)
    ttl = float(data.get("ttl_seconds") or RECENT_REFS_TTL_SECONDS)
    if saved_at <= 0 or (ts - saved_at) > ttl:
        raise ApiError(
            CliExitCode.INVALID_INPUT,
            "Recent result references have expired (15-minute limit). Re-run search/deals/batch before opening by number.",
        )

    if data.get("base_url") != base_url:
        raise ApiError(
            CliExitCode.INVALID_INPUT,
            "Recent result references belong to a different PRICEGRAPH_API_BASE. Re-run search before opening by number.",
        )

    items = data.get("items") or []
    for it in items:
        if it.get("index") == index:
            return it

    raise ApiError(
        CliExitCode.NOT_FOUND,
        f"Selection #{index} is out of range (last command returned {len(items)} item(s)).",
    )


def launch_browser(url: str) -> bool:
    """Launch user's default browser to a validated URL without shell interpolation."""
    return bool(webbrowser.open(url, new=2))
