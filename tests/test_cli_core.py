"""Stage 01 tests for isolated pricegraph-cli."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from typer.testing import CliRunner

from pricegraph_cli import __version__
from pricegraph_cli.client import CliExitCode, PriceGraphClient, validate_api_base
from pricegraph_cli.formatting import sanitize_csv_cell, sanitize_terminal_text
from pricegraph_cli.main import app

runner = CliRunner()


def _mock_client_factory(handler):
    transport = httpx.MockTransport(handler)
    return lambda *a, **kw: PriceGraphClient(base_url="https://www.pricegraph.co.uk", transport=transport)


def test_isolation_no_awin_graph_imports():
    pkg_dir = Path(__file__).resolve().parents[1] / "src" / "pricegraph_cli"
    for py_file in pkg_dir.glob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        assert "awin_graph" not in text, f"Forbidden internal import in {py_file.name}"


def test_validate_api_base_enforces_https():
    assert validate_api_base("https://www.pricegraph.co.uk/") == "https://www.pricegraph.co.uk"
    assert validate_api_base("http://localhost:8787") == "http://localhost:8787"
    assert validate_api_base("http://127.0.0.1:8787") == "http://127.0.0.1:8787"
    with pytest.raises(Exception) as exc_info:
        validate_api_base("http://example.com")
    assert exc_info.value.exit_code == CliExitCode.INVALID_INPUT


def test_sanitizers_neutralize_csv_formulas_and_control_chars():
    assert sanitize_csv_cell("=CMD|' /C calc'!A0") == "'=CMD|' /C calc'!A0"
    assert sanitize_csv_cell("+123") == "'+123"
    assert sanitize_csv_cell("-123") == "'-123"
    assert sanitize_csv_cell("@SUM(A1:A2)") == "'@SUM(A1:A2)"
    assert sanitize_csv_cell("Safe Laptop") == "Safe Laptop"
    assert "\x1b" not in sanitize_terminal_text("Bad\x1b[31mTitle\x07")


def test_version_local_makes_no_network_call():
    res = runner.invoke(app, ["version", "--json"])
    assert res.exit_code == 0
    data = json.loads(res.stdout)
    assert data["cli_version"] == __version__


def test_search_json_and_csv_clean_stdout():
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/api/agent/v1/search"
        return httpx.Response(
            200,
            json={
                "query": "laptop",
                "results": [
                    {
                        "gtin": "5036108314256",
                        "name": "=Evil Laptop\x1b[31m",
                        "brand": "Acme",
                        "lowest_price": 499.99,
                        "merchant_count": 3,
                        "product_url": "https://www.pricegraph.co.uk/product/acme-laptop-5036108314256",
                    }
                ],
            },
        )

    with patch("pricegraph_cli.main.PriceGraphClient", _mock_client_factory(handler)):
        res_json = runner.invoke(app, ["search", "laptop", "--json"])
        assert res_json.exit_code == 0
        payload = json.loads(res_json.stdout)
        assert payload["results"][0]["gtin"] == "5036108314256"

        res_csv = runner.invoke(app, ["search", "laptop", "--csv"])
        assert res_csv.exit_code == 0
        assert "'=Evil Laptop" in res_csv.stdout
        assert "£499.99" in res_csv.stdout
        assert "https://www.pricegraph.co.uk/product/acme-laptop-5036108314256" in res_csv.stdout


def test_compare_restricted_402_and_not_found_404():
    def handler_402(req: httpx.Request) -> httpx.Response:
        return httpx.Response(402, json={"error": "Payment Required", "error_code": "payment_required"})

    with patch("pricegraph_cli.main.PriceGraphClient", _mock_client_factory(handler_402)):
        res = runner.invoke(app, ["compare", "5036108314256", "--history"])
        assert res.exit_code == CliExitCode.RESTRICTED
        assert res.stdout == ""

    def handler_404(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "Not found", "error_code": "not_found"})

    with patch("pricegraph_cli.main.PriceGraphClient", _mock_client_factory(handler_404)):
        res = runner.invoke(app, ["compare", "0000000000000"])
        assert res.exit_code == CliExitCode.NOT_FOUND


def test_rate_limit_429_retry_and_exhaustion():
    calls = {"n": 0}

    def handler_retry_ok(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0.01"}, json={"error": "Too Many Requests"})
        return httpx.Response(200, json={"categories": [{"slug": "laptops", "name": "Laptops", "product_count": 10}]})

    with patch("pricegraph_cli.main.PriceGraphClient", _mock_client_factory(handler_retry_ok)):
        res = runner.invoke(app, ["categories", "--json"])
        assert res.exit_code == 0
        assert calls["n"] == 2

    def handler_always_429(req: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "0.01"}, json={"error": "Too Many Requests"})

    with patch("pricegraph_cli.main.PriceGraphClient", _mock_client_factory(handler_always_429)):
        res = runner.invoke(app, ["categories", "--json"])
        assert res.exit_code == CliExitCode.UNAVAILABLE


def test_malformed_json_and_timeout():
    def handler_bad_json(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>not json</html>")

    with patch("pricegraph_cli.main.PriceGraphClient", _mock_client_factory(handler_bad_json)):
        res = runner.invoke(app, ["merchants", "--json"])
        assert res.exit_code == CliExitCode.TRANSPORT_ERROR

    def handler_timeout(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    with patch("pricegraph_cli.main.PriceGraphClient", _mock_client_factory(handler_timeout)):
        res = runner.invoke(app, ["deals", "--json"])
        assert res.exit_code == CliExitCode.TRANSPORT_ERROR


def test_batch_stdin_and_bounds():
    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        assert body["gtins"] == ["5036108314256", "4006381333931"]
        return httpx.Response(
            200,
            json={
                "degraded": True,
                "items": [
                    {
                        "gtin": "5036108314256",
                        "found": True,
                        "slug": "item-a-5036108314256",
                        "name": "Item A",
                        "merchant_count": 2,
                        "best_new_offer": {"price": 19.99, "merchant": "Shop A"},
                    },
                    {"gtin": "4006381333931", "found": False, "status": "not_found"},
                ],
            },
        )

    with patch("pricegraph_cli.main.PriceGraphClient", _mock_client_factory(handler)):
        res = runner.invoke(app, ["batch", "--stdin", "--json"], input="5036108314256\n4006381333931\n")
        assert res.exit_code == 0
        payload = json.loads(res.stdout)
        assert len(payload["items"]) == 2

        res_csv = runner.invoke(app, ["batch", "5036108314256", "4006381333931", "--csv"])
        assert res_csv.exit_code == 0
        assert "£19.99" in res_csv.stdout
        assert "not_found" in res_csv.stdout

    too_many = [f"50361083142{i:02d}" for i in range(11)]
    res_over = runner.invoke(app, ["batch", *too_many])
    assert res_over.exit_code == CliExitCode.INVALID_INPUT

    huge_stdin = "\n".join(f"50361083142{i:02d}" for i in range(500))
    res_stdin_over = runner.invoke(app, ["batch", "--stdin"], input=huge_stdin)
    assert res_stdin_over.exit_code == CliExitCode.INVALID_INPUT


def test_client_telemetry_header_is_disableable(monkeypatch):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    with PriceGraphClient(transport=httpx.MockTransport(handler)) as c_default:
        assert c_default._client.headers.get("X-PriceGraph-Client", "").startswith("cli/")

    monkeypatch.setenv("PRICEGRAPH_NO_TELEMETRY", "1")
    with PriceGraphClient(transport=httpx.MockTransport(handler)) as c_optout:
        assert "X-PriceGraph-Client" not in c_optout._client.headers
        assert c_optout._client.headers.get("User-Agent") == "python-httpx"
