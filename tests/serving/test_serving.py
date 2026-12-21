"""REST API and MCP server tests, over a tiny data set and a scripted model."""

from __future__ import annotations

import asyncio

import pytest
from fakes import ScriptedModel
from fastapi.testclient import TestClient
from mcp import Client

from deallens.agent.tools import Platform
from deallens.serving.api import create_app
from deallens.serving.mcp_server import create_server

KEY = "a-test-key-of-enough-length"


def client(platform: Platform, *replies: dict[str, object], key: str = KEY) -> TestClient:
    app = create_app(platform, KEY, lambda: ScriptedModel(*replies))
    return TestClient(app, headers={"X-API-Key": key} if key else {})


def test_api_refuses_to_start_without_a_real_key(platform: Platform) -> None:
    for key in ("", "short"):
        with pytest.raises(ValueError, match="DEALLENS_API_KEY"):
            create_app(platform, key)


@pytest.mark.parametrize("key", ["", "wrong", KEY + "x"])
def test_every_data_route_needs_the_key(platform: Platform, key: str) -> None:
    http = client(platform, key=key)
    assert http.get("/health").status_code == 200
    routes = http.get("/openapi.json").json()["paths"]
    assert len(routes) == 6
    for path, methods in routes.items():
        if path != "/health":
            for method in methods:
                response = http.request(method, path.replace("{cik}", "1"), json={})
                assert response.status_code == 401, path


def test_api_serves_companies_sql_and_search(platform: Platform) -> None:
    http = client(platform)
    assert http.get("/companies", params={"name": "bolt"}).json()[0]["cik"] == 2
    assert http.get("/companies/1").json()["metrics"]["columns"][3] == "revenue"
    body = http.post("/sql", json={"sql": "SELECT max(revenue) AS m FROM metric_annual"}).json()
    assert body["rows"] == [[125_000_000]]
    hits = http.post("/search", json={"query": "pumps", "items": ["1"]}).json()
    assert hits[0]["source_url"].startswith("https://www.sec.gov/")


def test_api_errors_say_what_is_wrong(platform: Platform) -> None:
    http = client(platform, {"wrong": 1})
    refused = http.post("/sql", json={"sql": "DROP TABLE metric_annual"})
    assert refused.status_code == 400 and "only SELECT" in refused.json()["detail"]
    assert http.get("/companies/999").status_code == 400
    assert http.post("/search", json={"query": "x", "k": 1000}).status_code == 422
    assert http.post("/ask", json={"question": "Anything?"}).status_code == 502


def test_api_ask(platform: Platform) -> None:
    http = client(
        platform,
        {"companies": ["Bolt"]},
        {"sql": "SELECT revenue FROM metric_annual WHERE cik = 2", "searches": []},
        {"claims": [{"text": "Bolt's revenue was $80 million.", "sources": ["S1"]}]},
    )
    body = http.post("/ask", json={"question": "How big is Bolt?"}).json()
    assert body["claims"][0]["sources"] == ["S1"] and body["dropped"] == []


def test_mcp_client_can_list_and_call_the_tools(platform: Platform) -> None:
    async def session() -> None:
        async with Client(create_server(platform)) as mcp:
            tools = (await mcp.list_tools()).tools
            assert {t.name for t in tools} == {
                "find_company",
                "get_company_profile",
                "compare_companies",
                "query_financials",
                "search_filings",
            }
            assert all(t.annotations and t.annotations.read_only_hint for t in tools)
            found = await mcp.call_tool("find_company", {"name": "acme"})
            assert not found.is_error and "Acme Corp" in str(found.content)
            hits = await mcp.call_tool("search_filings", {"query": "steel shortages"})
            assert "https://www.sec.gov/2/2023.htm" in str(hits.content)
            refused = await mcp.call_tool("query_financials", {"sql": "DROP TABLE dim_company"})
            assert refused.is_error and "only SELECT" in str(refused.content)

    asyncio.run(session())
