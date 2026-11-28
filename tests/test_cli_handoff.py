"""Stage 02 tests for website handoff, URL validation, attribution, and short-TTL result refs."""

from __future__ import annotations

import json
import time
from unittest.mock import patch

import httpx
import pytest
from typer.testing import CliRunner

from pricegraph_cli.client import ApiError, CliExitCode, PriceGraphClient
from pricegraph_cli.handoff import (
    apply_cli_attribution,
    resolve_recent_ref,
    save_recent_refs,
    validate_first_party_product_url,
)
from pricegraph_cli.main import app

runner = CliRunner()


def test_validate_first_party_product_url_accepts_canonical():
    url = validate_first_party_product_url(
        "https://www.pricegraph.co.uk/product/sony-wh1000xm5-4548736132566",
        "https://www.pricegraph.co.uk",
    )
    assert url == "https://www.pricegraph.co.uk/product/sony-wh1000xm5-4548736132566"


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://www.pricegraph.co.uk/go/123/456",
        "https://www.pricegraph.co.uk/go/amazon/B09XS7JWHH",
        "https://www.merchant-example.co.uk/product/123",
        "https://www.awin1.com/cread.php?awinmid=1",
        "http://www.pricegraph.co.uk/product/item-1",
        "javascript:alert(1)",
        "https://user:pass@www.pricegraph.co.uk/product/item-1",
        "https://www.pricegraph.co.uk/api/agent/v1/compare",
        "https://www.pricegraph.co.uk/product/\x07bad",
        "https://www.pricegraph.co.uk/product/../admin",
        "https://www.pricegraph.co.uk/product/%2e%2e/admin",
        "https://www.pricegraph.co.uk/product/foo\\bar",
    ],
)
def test_validate_first_party_product_url_rejects_unsafe_or_affiliate_urls(bad_url: str):
    with pytest.raises(ApiError) as exc_info:
        validate_first_party_product_url(bad_url, "https://www.pricegraph.co.uk")
    assert exc_info.value.exit_code == CliExitCode.INVALID_INPUT


def test_apply_cli_attribution_preserves_canonical_and_adds_utm_source():
    canonical = "https://www.pricegraph.co.uk/product/acme-laptop-5036108314256"
    attributed = apply_cli_attribution(canonical, include_utm=True)
    assert attributed == f"{canonical}?utm_source=cli"
    assert apply_cli_attribution(canonical, include_utm=False) == canonical


def test_recent_refs_save_resolve_and_fail_closed_on_expiry_or_mismatch(tmp_path, monkeypatch):
    refs_file = tmp_path / "recent_refs.json"
    monkeypatch.setenv("PRICEGRAPH_REFS_PATH", str(refs_file))

    now = 1_700_000_000.0
    save_recent_refs(
        [{"gtin": "5036108314256", "slug": "item-a", "name": "Item A", "product_url": "https://www.pricegraph.co.uk/product/item-a"}],
        "https://www.pricegraph.co.uk",
        now=now,
    )

    ref = resolve_recent_ref(1, "https://www.pricegraph.co.uk", now=now + 60)
    assert ref["product_url"] == "https://www.pricegraph.co.uk/product/item-a"

    # Expired (> 900s) must fail closed
    with pytest.raises(ApiError) as exc_exp:
        resolve_recent_ref(1, "https://www.pricegraph.co.uk", now=now + 901)
    assert exc_exp.value.exit_code == CliExitCode.INVALID_INPUT

    # Mismatched API base must fail closed
    with pytest.raises(ApiError) as exc_base:
        resolve_recent_ref(1, "http://127.0.0.1:8787", now=now + 60)
    assert exc_base.value.exit_code == CliExitCode.INVALID_INPUT


def test_open_command_by_number_gtin_and_dry_run(tmp_path, monkeypatch):
    refs_file = tmp_path / "recent_refs.json"
    monkeypatch.setenv("PRICEGRAPH_REFS_PATH", str(refs_file))

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/agent/v1/search":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "gtin": "5036108314256",
                            "name": "Item A",
                            "brand": "Acme",
                            "lowest_price": 49.99,
                            "merchant_count": 2,
                            "product_url": "https://www.pricegraph.co.uk/product/item-a-5036108314256",
                        }
                    ]
                },
            )
        if req.url.path == "/api/agent/v1/compare":
            return httpx.Response(
                200,
                json={
                    "gtin": "5036108314256",
                    "slug": "item-a-5036108314256",
                    "name": "Item A",
                    "offers": [],
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    transport = httpx.MockTransport(handler)
    factory = lambda *a, **kw: PriceGraphClient(base_url="https://www.pricegraph.co.uk", transport=transport)

    with patch("pricegraph_cli.main.PriceGraphClient", factory), patch("pricegraph_cli.main.launch_browser", return_value=True) as mock_launch:
        # 1. Search populates recent_refs
        res_search = runner.invoke(app, ["search", "item"])
        assert res_search.exit_code == 0

        # 2. Open #1 with --dry-run does not launch browser
        res_dry = runner.invoke(app, ["open", "1", "--dry-run", "--json"])
        assert res_dry.exit_code == 0
        dry_data = json.loads(res_dry.stdout)
        assert dry_data["canonical_url"] == "https://www.pricegraph.co.uk/product/item-a-5036108314256"
        assert dry_data["launch_url"] == "https://www.pricegraph.co.uk/product/item-a-5036108314256?utm_source=cli"
        assert dry_data["opened"] is False
        mock_launch.assert_not_called()

        # 3. Open by GTIN launches validated URL
        res_open = runner.invoke(app, ["open", "5036108314256", "--json"])
        assert res_open.exit_code == 0
        open_data = json.loads(res_open.stdout)
        assert open_data["opened"] is True
        mock_launch.assert_called_once_with("https://www.pricegraph.co.uk/product/item-a-5036108314256?utm_source=cli")

        # 4. Open /go/ URL is rejected
        res_go = runner.invoke(app, ["open", "https://www.pricegraph.co.uk/go/1/2"])
        assert res_go.exit_code == CliExitCode.INVALID_INPUT
