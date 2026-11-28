"""PriceGraph UK CLI command definitions."""

from __future__ import annotations

import re
import sys
from typing import Any, Dict, List, Optional

import typer

from . import __version__
from .client import ApiError, CliExitCode, PriceGraphClient, validate_api_base
from .formatting import emit_csv, emit_json, format_price_gbp, render_table, sanitize_terminal_text
from .handoff import (
    apply_cli_attribution,
    launch_browser,
    resolve_recent_ref,
    save_recent_refs,
    validate_first_party_product_url,
)

app = typer.Typer(
    name="pricegraph",
    help="PriceGraph UK CLI — UK retail price comparison and product discovery.",
    no_args_is_help=True,
    add_completion=False,
)

_GTIN_RE = re.compile(r"^\d{8,14}$")
MAX_BATCH_GTINS = 10


def _fail(err: ApiError) -> None:
    typer.echo(f"Error [{err.status_code or err.exit_code}]: {sanitize_terminal_text(err.message, 300)}", err=True)
    raise typer.Exit(code=err.exit_code)


def _canonical_product_url(item: Dict[str, Any], base_url: str) -> str:
    url = item.get("product_url") or item.get("canonical_url")
    if isinstance(url, str) and url.startswith("https://"):
        return url
    slug = item.get("slug")
    if isinstance(slug, str) and slug.strip():
        return f"{base_url}/product/{slug.strip()}"
    return ""


def _read_gtins_from_stdin(max_tokens: int = MAX_BATCH_GTINS + 1) -> List[str]:
    if sys.stdin.isatty():
        return []
    tokens: List[str] = []
    for line in sys.stdin:
        for part in re.split(r"[\s,]+", line[:512].strip()):
            if part:
                tokens.append(part)
                if len(tokens) >= max_tokens:
                    return tokens
    return tokens


@app.command("search")
def cmd_search(
    query: str = typer.Argument(..., help="Search keyword, brand, MPN, or GTIN"),
    limit: int = typer.Option(10, "--limit", "-n", min=1, max=25, help="Max results (1..25)"),
    as_json: bool = typer.Option(False, "--json", help="Emit raw JSON to stdout"),
    as_csv: bool = typer.Option(False, "--csv", help="Emit CSV to stdout"),
) -> None:
    """Search PriceGraph UK products."""
    q = query.strip()
    if not q:
        _fail(ApiError(CliExitCode.INVALID_INPUT, "Search query cannot be empty."))

    try:
        with PriceGraphClient() as client:
            data = client.request_json("GET", "/api/agent/v1/search", params={"q": q, "limit": limit})
            base_url = client.base_url
    except ApiError as err:
        _fail(err)

    if as_json:
        emit_json(data)
        return

    candidates = data.get("results") or data.get("candidates") or []
    refs_to_save = []
    headers = ["#", "GTIN", "Name", "Brand", "Lowest Price", "Merchants", "Product URL"]
    rows = []
    for idx, c in enumerate(candidates, start=1):
        purl = _canonical_product_url(c, base_url)
        refs_to_save.append({
            "gtin": c.get("gtin") or "",
            "slug": c.get("slug") or "",
            "name": c.get("name") or "",
            "product_url": purl,
        })
        rows.append([
            idx,
            c.get("gtin") or "",
            c.get("name") or "",
            c.get("brand") or "",
            format_price_gbp(c.get("lowest_price") if c.get("lowest_price") is not None else c.get("min_price")),
            c.get("merchant_count") if c.get("merchant_count") is not None else "",
            purl,
        ])
    if refs_to_save:
        save_recent_refs(refs_to_save, base_url)
    if as_csv:
        emit_csv(headers[1:], [r[1:] for r in rows])
        return
    if not rows:
        typer.echo(f"No products found for '{sanitize_terminal_text(q, 80)}'.")
        return
    render_table(f"PriceGraph Search: {q}", headers, rows)


@app.command("compare")
def cmd_compare(
    target: str = typer.Argument(..., help="GTIN/EAN barcode or product query"),
    history: bool = typer.Option(False, "--history", help="Include price history (requires Pro API key)"),
    as_json: bool = typer.Option(False, "--json", help="Emit raw JSON to stdout"),
    as_csv: bool = typer.Option(False, "--csv", help="Emit CSV offer table to stdout"),
) -> None:
    """Compare UK merchant offers for a product by GTIN or query."""
    cleaned = target.strip()
    if not cleaned:
        _fail(ApiError(CliExitCode.INVALID_INPUT, "Barcode or query cannot be empty."))

    params: Dict[str, Any] = {"barcode": cleaned} if _GTIN_RE.match(cleaned) else {"q": cleaned}
    if history:
        params["history"] = "true"

    try:
        with PriceGraphClient() as client:
            data = client.request_json("GET", "/api/agent/v1/compare", params=params)
            base_url = client.base_url
    except ApiError as err:
        _fail(err)

    if as_json:
        emit_json(data)
        return

    offers = data.get("offers") or []
    headers = ["Merchant", "Price", "Delivery", "Total", "Stock", "Freshness"]
    rows = [
        [
            o.get("merchant") or o.get("merchant_name") or "",
            format_price_gbp(o.get("item_price") if o.get("item_price") is not None else o.get("price")),
            format_price_gbp(o.get("delivery_cost")),
            format_price_gbp(o.get("total_landed_price") if o.get("total_landed_price") is not None else o.get("price")),
            o.get("stock_status") or o.get("availability") or "unknown",
            o.get("offer_freshness") or "",
        ]
        for o in offers
    ]
    if as_csv:
        emit_csv(headers, rows)
        return

    title = data.get("name") or data.get("product_name") or cleaned
    render_table(f"Offers: {title}", headers, rows)
    purl = _canonical_product_url(data, base_url)
    if purl:
        typer.echo(f"Product page: {purl}")


@app.command("resolve")
def cmd_resolve(
    brand: Optional[str] = typer.Option(None, "--brand", "-b", help="Brand name"),
    mpn: Optional[str] = typer.Option(None, "--mpn", "-m", help="Manufacturer part number"),
    q: Optional[str] = typer.Option(None, "--q", help="Free-text product query"),
    as_json: bool = typer.Option(False, "--json", help="Emit raw JSON to stdout"),
) -> None:
    """Resolve brand/MPN/query to canonical GTIN product identity."""
    params: Dict[str, Any] = {}
    if brand:
        params["brand"] = brand.strip()
    if mpn:
        params["mpn"] = mpn.strip()
    if q:
        params["q"] = q.strip()
    if not params:
        _fail(ApiError(CliExitCode.INVALID_INPUT, "Provide at least one of --brand, --mpn, or --q."))

    try:
        with PriceGraphClient() as client:
            data = client.request_json("GET", "/api/agent/v1/resolve", params=params)
    except ApiError as err:
        _fail(err)

    if as_json:
        emit_json(data)
        return

    matches = data.get("matches") or data.get("candidates") or []
    if not matches:
        typer.echo("No canonical product match found.")
        return
    headers = ["GTIN", "Brand", "MPN", "Name", "Confidence"]
    rows = [
        [m.get("gtin") or "", m.get("brand") or "", m.get("mpn") or "", m.get("name") or "", m.get("confidence") or ""]
        for m in matches
    ]
    render_table("Resolved Product Matches", headers, rows)


@app.command("batch")
def cmd_batch(
    gtins: List[str] = typer.Argument(None, help="Up to 10 GTIN/EAN barcodes"),
    from_stdin: bool = typer.Option(False, "--stdin", help="Read GTINs from stdin"),
    as_json: bool = typer.Option(False, "--json", help="Emit raw JSON to stdout"),
    as_csv: bool = typer.Option(False, "--csv", help="Emit CSV to stdout"),
) -> None:
    """Batch-compare up to 10 GTINs in one request."""
    raw_list = list(gtins or [])
    if from_stdin or not raw_list:
        raw_list.extend(_read_gtins_from_stdin())

    cleaned: List[str] = []
    seen = set()
    invalid: List[str] = []
    for item in raw_list:
        token = item.strip()
        if not token:
            continue
        if not _GTIN_RE.match(token):
            invalid.append(token)
            continue
        if token not in seen:
            seen.add(token)
            cleaned.append(token)

    if invalid:
        _fail(ApiError(CliExitCode.INVALID_INPUT, f"Invalid GTIN(s): {', '.join(invalid[:5])}"))
    if not cleaned:
        _fail(ApiError(CliExitCode.INVALID_INPUT, "Provide 1 to 10 valid 8-14 digit GTINs."))
    if len(cleaned) > MAX_BATCH_GTINS:
        _fail(ApiError(CliExitCode.INVALID_INPUT, f"Batch size {len(cleaned)} exceeds max {MAX_BATCH_GTINS} GTINs."))

    try:
        with PriceGraphClient() as client:
            data = client.request_json("POST", "/api/agent/v1/compare/batch", json_body={"gtins": cleaned})
            base_url = client.base_url
    except ApiError as err:
        _fail(err)

    if as_json:
        emit_json(data)
        return

    if data.get("degraded"):
        typer.echo("Warning: partial catalog read errors occurred for one or more GTINs.", err=True)

    items = data.get("items") or data.get("results") or data.get("products") or []
    refs_to_save = []
    headers = ["#", "GTIN", "Status", "Name", "Best Price", "Merchants", "Product URL"]
    rows = []
    for idx, it in enumerate(items, start=1):
        best_offer = it.get("best_new_offer") or it.get("best_outlet_offer") or {}
        best_price = best_offer.get("price") if isinstance(best_offer, dict) else it.get("min_price")
        status_label = it.get("status") or ("ok" if it.get("found", True) and it.get("name") else "not_found")
        purl = _canonical_product_url(it, base_url)
        if purl:
            refs_to_save.append({
                "gtin": it.get("gtin") or "",
                "slug": it.get("slug") or "",
                "name": it.get("name") or "",
                "product_url": purl,
            })
        rows.append([
            idx,
            it.get("gtin") or "",
            status_label,
            it.get("name") or "",
            format_price_gbp(best_price),
            it.get("merchant_count") if it.get("merchant_count") is not None else "",
            purl,
        ])
    if refs_to_save:
        save_recent_refs(refs_to_save, base_url)
    if as_csv:
        emit_csv(headers[1:], [r[1:] for r in rows])
        return
    render_table(f"Batch Comparison ({len(cleaned)} GTINs)", headers, rows)


@app.command("categories")
def cmd_categories(
    limit: int = typer.Option(25, "--limit", "-n", min=1, max=50),
    offset: int = typer.Option(0, "--offset", min=0),
    published_only: bool = typer.Option(False, "--published-only"),
    as_json: bool = typer.Option(False, "--json"),
    as_csv: bool = typer.Option(False, "--csv"),
) -> None:
    """List canonical UK retail categories."""
    params: Dict[str, Any] = {"limit": limit, "offset": offset}
    if published_only:
        params["published_only"] = "true"
    try:
        with PriceGraphClient() as client:
            data = client.request_json("GET", "/api/agent/v1/categories", params=params)
    except ApiError as err:
        _fail(err)

    if as_json:
        emit_json(data)
        return

    cats = data.get("categories") or []
    headers = ["Slug", "Name", "Products", "Intelligence Published"]
    rows = [
        [c.get("slug") or "", c.get("name") or "", c.get("product_count") or 0, bool(c.get("intelligence_published"))]
        for c in cats
    ]
    if as_csv:
        emit_csv(headers, rows)
        return
    render_table("PriceGraph Categories", headers, rows)


@app.command("merchants")
def cmd_merchants(
    q: Optional[str] = typer.Option(None, "--q", help="Filter merchants by name"),
    as_json: bool = typer.Option(False, "--json"),
    as_csv: bool = typer.Option(False, "--csv"),
) -> None:
    """List participating UK retail merchants."""
    params = {"q": q.strip()} if q and q.strip() else None
    try:
        with PriceGraphClient() as client:
            data = client.request_json("GET", "/api/agent/v1/merchants", params=params)
    except ApiError as err:
        _fail(err)

    if as_json:
        emit_json(data)
        return

    merchants = data.get("merchants") or []
    headers = ["Slug", "Name", "Products", "Sector"]
    rows = [
        [
            m.get("slug") or "",
            m.get("name") or "",
            m.get("product_count") if m.get("product_count") is not None else (m.get("offer_count") or ""),
            m.get("primary_sector") or m.get("network") or "",
        ]
        for m in merchants
    ]
    if as_csv:
        emit_csv(headers, rows)
        return
    render_table("PriceGraph UK Merchants", headers, rows)


@app.command("deals")
def cmd_deals(
    limit: int = typer.Option(20, "--limit", "-n", min=1, max=50),
    as_json: bool = typer.Option(False, "--json"),
    as_csv: bool = typer.Option(False, "--csv"),
) -> None:
    """List current verified UK retail deals."""
    try:
        with PriceGraphClient() as client:
            data = client.request_json("GET", "/api/agent/v1/deals", params={"limit": limit})
            base_url = client.base_url
    except ApiError as err:
        _fail(err)

    if as_json:
        emit_json(data)
        return

    deals = data.get("deals") or data.get("items") or []
    refs_to_save = []
    headers = ["#", "Title", "Lowest Price", "Saving %", "Product URL"]
    rows = []
    for idx, d in enumerate(deals, start=1):
        purl = _canonical_product_url(d, base_url)
        if purl:
            refs_to_save.append({
                "gtin": d.get("gtin") or "",
                "slug": d.get("slug") or "",
                "name": d.get("name") or d.get("title") or "",
                "product_url": purl,
            })
        rows.append([
            idx,
            d.get("name") or d.get("title") or "",
            format_price_gbp(
                d.get("lowest_price") if d.get("lowest_price") is not None
                else (d.get("price") if d.get("price") is not None else d.get("min_price"))
            ),
            d.get("savings_pct") if d.get("savings_pct") is not None else (d.get("discount_pct") or ""),
            purl,
        ])
    if refs_to_save:
        save_recent_refs(refs_to_save, base_url)
    if as_csv:
        emit_csv(headers[1:], [r[1:] for r in rows])
        return
    render_table("PriceGraph UK Deals", headers, rows)


@app.command("open")
def cmd_open(
    target: str = typer.Argument(..., help="Result # (e.g. 1), GTIN barcode, product slug, or PriceGraph product URL"),
    no_utm: bool = typer.Option(False, "--no-utm", help="Omit ?utm_source=cli attribution parameter"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Validate and print URL without launching browser"),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON result to stdout"),
) -> None:
    """Explicitly open a validated PriceGraph product page in your browser."""
    cleaned = target.strip()
    if not cleaned:
        _fail(ApiError(CliExitCode.INVALID_INPUT, "Target cannot be empty."))

    try:
        base_url = validate_api_base()
        canonical_url = ""

        if cleaned.isdigit() and len(cleaned) <= 3:
            ref = resolve_recent_ref(int(cleaned), base_url)
            canonical_url = ref.get("product_url") or ""
        elif cleaned.startswith(("http://", "https://")):
            canonical_url = cleaned
        elif _GTIN_RE.match(cleaned):
            with PriceGraphClient(base_url=base_url) as client:
                data = client.request_json("GET", "/api/agent/v1/compare", params={"barcode": cleaned})
            canonical_url = _canonical_product_url(data, base_url)
            if not canonical_url:
                raise ApiError(CliExitCode.NOT_FOUND, f"No canonical product URL returned for GTIN '{cleaned}'.")
        else:
            slug = cleaned.lstrip("/")
            if slug.startswith("product/"):
                slug = slug[len("product/"):]
            canonical_url = f"{base_url}/product/{slug}"

        validated_url = validate_first_party_product_url(canonical_url, base_url)
        launch_url = apply_cli_attribution(validated_url, include_utm=not no_utm)

        opened = False
        if not dry_run:
            opened = launch_browser(launch_url)
    except ApiError as err:
        _fail(err)

    if as_json:
        emit_json({
            "canonical_url": validated_url,
            "launch_url": launch_url,
            "dry_run": dry_run,
            "opened": opened,
        })
        return

    if dry_run:
        typer.echo(launch_url)
    elif opened:
        typer.echo(f"Opened {launch_url}")
    else:
        typer.echo(f"Open in browser: {launch_url}")


@app.command("version")
def cmd_version(
    remote: bool = typer.Option(False, "--remote", help="Also query hosted /api/version"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Show CLI version (and optionally hosted API version)."""
    info: Dict[str, Any] = {"cli_version": __version__}
    if remote:
        try:
            with PriceGraphClient() as client:
                info["api_version"] = client.request_json("GET", "/api/version")
        except ApiError as err:
            _fail(err)
    if as_json:
        emit_json(info)
        return
    typer.echo(f"pricegraph-cli {__version__}")
    if "api_version" in info:
        typer.echo(f"remote: {info['api_version'].get('version', 'unknown')}")


if __name__ == "__main__":
    app()
