"""SQL guard, tools and agent tests. A scripted model answers: no LLM is run."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import duckdb
import httpx
import pytest
from fakes import ScriptedModel, write_warehouse

from deallens.agent import analyst, llm, numbers, sql_guard
from deallens.agent.analyst import Claim, Source
from deallens.agent.tools import Platform, ToolError

# --- SQL guard ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT company_name, revenue FROM metric_annual WHERE fiscal_year = 2023",
        "SELECT * FROM marts.dim_company;",
        "WITH a AS (SELECT cik FROM metric_annual), b AS (SELECT * FROM a) SELECT * FROM b",
        "SELECT cik FROM dim_company UNION ALL SELECT cik FROM screening_universe",
        "SELECT cik FROM dim_company WHERE cik IN (SELECT cik FROM screening_universe)",
        "SELECT round(avg(revenue), 2), count(*) FROM metric_annual GROUP BY fiscal_year",
        "SELECT CASE WHEN revenue > 1 AND cik = 1 THEN 'a' ELSE 'b' END FROM metric_annual",
        "SELECT revenue / lag(revenue) OVER (PARTITION BY cik ORDER BY fiscal_year) "
        "FROM metric_annual",
        "SELECT rank() OVER (ORDER BY revenue DESC), row_number() OVER () FROM metric_annual",
    ],
)
def test_guard_allows_analytical_selects(sql: str) -> None:
    assert sql_guard.check(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "",
        "not sql at all (",
        "DROP TABLE metric_annual",
        "DELETE FROM metric_annual",
        "INSERT INTO metric_annual SELECT * FROM metric_annual",
        "CREATE TABLE x AS SELECT * FROM metric_annual",
        "COPY metric_annual TO 'out.csv'",
        "ATTACH 'other.db'",
        "PRAGMA database_list",
        "SET memory_limit = '100GB'",
        "INSTALL httpfs",
        "SELECT 1; DROP TABLE metric_annual",
        "SELECT * FROM 'secrets.csv'",
        "SELECT * FROM read_csv('secrets.csv')",
        "SELECT * FROM read_parquet('x.parquet')",
        "SELECT * FROM read_text('.env')",
        "SELECT * FROM glob('*')",
        "SELECT * FROM query('SELECT 1')",
        "SELECT * FROM duckdb_settings()",
        "SELECT getenv('PATH')",
        "SELECT current_setting('memory_limit')",
        "SELECT * FROM information_schema.tables",
        "SELECT * FROM staging.stg_sec_fsds__facts",
        "SELECT * FROM other.marts.metric_annual",
        "SELECT (SELECT max(cik) FROM staging.secret) FROM metric_annual",
        "SELECT * FROM metric_annual, range(1000000000)",
        "SELECT * FROM metric_annual WHERE cik = ?",
        # A CTE that names itself, or one that comes later, would read the catalog's table.
        "WITH pg_tables AS (SELECT * FROM pg_tables) SELECT * FROM pg_tables",
        "WITH a AS (SELECT * FROM pg_tables), pg_tables AS (SELECT 1) SELECT * FROM a",
        "SELECT * FROM (WITH pg_tables AS (SELECT 1) SELECT * FROM pg_tables), pg_tables",
        "WITH RECURSIVE a AS (SELECT 1 UNION ALL SELECT * FROM a) SELECT * FROM a",
        "SELECT " + "1," * 5000 + "1",
    ],
)
def test_guard_refuses_everything_else(sql: str) -> None:
    with pytest.raises(sql_guard.UnsafeSqlError):
        sql_guard.check(sql)


# --- tools -------------------------------------------------------------------------------


def test_warehouse_blocks_files_and_writes_even_without_the_guard(platform: Platform) -> None:
    for sql in (
        "SELECT * FROM read_text('README.md')",
        "CREATE TABLE marts.x (i INT)",
        "SET enable_external_access = true",
    ):
        with pytest.raises(ToolError):
            platform._run(sql, [], 1)


def test_slow_queries_are_stopped(platform: Platform, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("deallens.agent.tools.QUERY_TIMEOUT_S", 0.2)
    with pytest.raises(ToolError, match="longer than"):
        platform._run("SELECT sum(a.range * b.range) FROM range(9000000) a, range(900000) b", [], 1)


def test_query_reports_what_ran_and_whether_rows_were_cut(platform: Platform) -> None:
    table = platform.query_financials("select revenue from metric_annual order by revenue", 2)
    assert table.sql == "SELECT revenue FROM metric_annual ORDER BY revenue"
    assert table.rows == [[80_000_000], [100_000_000]] and table.truncated
    assert not platform.query_financials("SELECT cik FROM dim_company").truncated


def test_find_company_matches_all_words(platform: Platform) -> None:
    assert [c["cik"] for c in platform.find_company("acme corp.")] == [1]
    assert platform.find_company("acme bolt") == []
    with pytest.raises(ToolError):
        platform.find_company(" . ")


def test_compare_companies_refuses_names_that_are_not_metrics(platform: Platform) -> None:
    table = platform.compare_companies([1, 2], ["revenue"], [2023])
    assert [row[1:] for row in table.rows] == [
        ["Acme Corp", 2023, 125_000_000],
        ["Bolt Inc", 2023, 80_000_000],
    ]
    with pytest.raises(ToolError, match="unknown metric"):
        platform.compare_companies([1], ["revenue FROM marts.dim_company --"])


def test_profile_of_an_unknown_company(platform: Platform) -> None:
    assert platform.get_company_profile(1)["company"]["company_name"] == "Acme Corp"
    with pytest.raises(ToolError, match="no company"):
        platform.get_company_profile(999)


def test_search_falls_back_to_keywords_without_an_encoder(platform: Platform) -> None:
    hits = platform.search_filings("steel shortages", ciks=[2])
    assert hits[0].cik == 2 and set(hits[0].ranks) == {"bm25"}
    with pytest.raises(ToolError, match="embedding model"):
        platform.search_filings("steel", mode="hybrid")


# --- numbers -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "values"),
    [
        ("Revenue was $2.5 billion, up 36%.", [2.5e9, 0.36]),
        ("In its FY2023 10-K, Item 7A, over a 3-year period to 2024", []),
        ("$1,250,000 and 80M and $3.1bn", [1.25e6, 8e7, 3.1e9]),
        ("Between $200M and 2,000 employees", [2e8, 2000]),
        ("A margin of 12.5 percent in 2022.", [0.125]),
        ("COVID19 and 3Com", []),
    ],
)
def test_find_numbers(text: str, values: list[float]) -> None:
    assert [n.value for n in numbers.find(text)] == pytest.approx(values)


def test_unsupported_numbers() -> None:
    assert numbers.unsupported("Margin was 36%", [0.3612], []) == []
    assert numbers.unsupported("Margin was 38%", [0.3612], []) == ["38%"]
    assert numbers.unsupported("A loss of $5 million", [-5_000_000], []) == []
    # A table "in millions" writes 2,488 for $2,488 million.
    assert numbers.unsupported("Sales of $2,488 million", [], ["Net sales 2,488 2,412"]) == []
    assert numbers.unsupported("Sales of $9 million", [], ["Net sales 2,488"]) == ["$9 million"]


# --- agent -------------------------------------------------------------------------------

SQL = "SELECT company_name, fiscal_year, revenue FROM metric_annual WHERE cik = 1"
SEARCH = {"query": "customer revenue", "ciks": [1], "fiscal_years": [2023], "items": ["1A"]}


def test_agent_answers_with_checked_citations(platform: Platform) -> None:
    model = ScriptedModel(
        {"companies": ["Acme"]},
        {"sql": SQL, "searches": [SEARCH]},
        {
            "claims": [
                {"text": "Acme's revenue was $125 million in FY2023.", "sources": ["S1"]},
                {"text": "One customer makes most of its revenue.", "sources": ["S2"]},
                {"text": "Acme's revenue was $999 million.", "sources": ["S1"]},
                {"text": "Acme is well run.", "sources": []},
                {"text": "Acme will grow.", "sources": ["S9"]},
            ]
        },
    )
    answer = analyst.ask(platform, model, "How big and how concentrated is Acme?")
    assert [c.sources for c in answer.claims] == [["S1"], ["S2"]]
    assert [s.kind for s in answer.sources] == ["sql", "passage"]
    assert answer.sources[1].url == "https://www.sec.gov/1/2023.htm"
    assert [d.reason for d in answer.dropped] == [
        "not in the cited sources: $999 million",
        "cites no source",
        "cites a source that does not exist",
    ]
    assert '"cik": 1' in model.calls[1][0]  # the planner is told which company was found


def test_agent_gets_one_chance_to_fix_a_refused_query(platform: Platform) -> None:
    model = ScriptedModel(
        {"companies": []},
        {"sql": "DROP TABLE metric_annual", "searches": []},
        {"sql": SQL, "searches": []},
        {"claims": []},
    )
    answer = analyst.ask(platform, model, "Revenue?")
    assert "only SELECT is allowed" in answer.notes[0]
    assert "only SELECT is allowed" in model.calls[2][1]

    model = ScriptedModel({"companies": []}, *[{"sql": "DROP TABLE x", "searches": []}] * 2)
    answer = analyst.ask(platform, model, "Revenue?")
    assert answer.claims == [] and answer.notes[-1] == "no data was found for this question"


def test_filing_text_reaches_the_model_only_after_the_last_tool_call(platform: Platform) -> None:
    model = ScriptedModel({"companies": []}, {"sql": "", "searches": [SEARCH]}, {"claims": []})
    analyst.ask(platform, model, "Is Acme concentrated?")
    text = "One customer makes most of our revenue."
    assert [text in user for _, user in model.calls] == [False, False, True]


def test_ids_and_years_do_not_support_an_amount() -> None:
    source = Source(
        id="S1", kind="sql", title="", text="", columns=["cik", "fiscal_year"], rows=[[500, 2023]]
    )
    _, dropped = analyst.check_claims([Claim(text="It has 500 sites.", sources=["S1"])], [source])
    assert len(dropped) == 1


def test_an_unusable_reply_is_an_error(platform: Platform) -> None:
    with pytest.raises(analyst.AgentError, match="no usable reply"):
        analyst.ask(platform, ScriptedModel({"wrong": 1}), "Anything?")


# --- models ------------------------------------------------------------------------------


def openai_chat(status: int, body: Any, seen: list[httpx.Request]) -> llm.OpenAiChat:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json=body)

    return llm.OpenAiChat("m", "https://x.test/v1", "key", httpx.MockTransport(handler))


def test_openai_chat_sends_the_schema_and_parses_the_reply() -> None:
    seen: list[httpx.Request] = []
    chat = openai_chat(200, {"choices": [{"message": {"content": '{"a": 1}'}}]}, seen)
    assert chat.chat_json("s", "u", {"type": "object"}) == {"a": 1}
    assert str(seen[0].url) == "https://x.test/v1/chat/completions"
    sent = json.loads(seen[0].content)
    assert sent["response_format"]["json_schema"]["schema"] == {"type": "object"}


def test_openai_chat_errors() -> None:
    with pytest.raises(llm.LlmError, match="429"):
        openai_chat(429, {}, []).chat_json("s", "u", {})
    with pytest.raises(llm.LlmError, match="JSON"):
        openai_chat(200, {"choices": []}, []).chat_json("s", "u", {})
    with pytest.raises(llm.LlmError, match="https"):
        llm.OpenAiChat("m", "http://x.test/v1", "key")


def test_model_settings_are_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEALLENS_LLM", "openai")
    monkeypatch.delenv("DEALLENS_LLM_URL", raising=False)
    with pytest.raises(llm.LlmError, match="DEALLENS_LLM_URL"):
        llm.from_env()
    monkeypatch.setenv("DEALLENS_LLM", "none")
    with pytest.raises(llm.LlmError, match="is off"):
        llm.from_env()
    monkeypatch.setenv("DEALLENS_LLM", "other")
    with pytest.raises(llm.LlmError, match="unknown"):
        llm.from_env()


def test_missing_warehouse_is_explained(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="dbt build"):
        Platform(tmp_path)


def test_fake_warehouse_has_every_mart(tmp_path: Path) -> None:
    write_warehouse(tmp_path)
    with duckdb.connect((tmp_path / "warehouse" / "deallens.duckdb").as_posix()) as con:
        names = {r[0] for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
    assert names == sql_guard.MARTS
