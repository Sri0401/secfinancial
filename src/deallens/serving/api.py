"""REST API over the platform's tools and agent.

Every route except /health and the docs needs the X-API-Key header. The server does not start
without a key in DEALLENS_API_KEY, so it cannot be left open by accident. API docs are at /docs.

Usage:
    deallens-api            # http://127.0.0.1:8000
"""

import argparse
import os
import secrets
from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Security
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field

from deallens.agent import analyst, llm
from deallens.agent.sql_guard import UnsafeSqlError
from deallens.agent.tools import MAX_PASSAGES, MAX_ROWS, Platform, Table, ToolError
from deallens.config import Settings
from deallens.retrieval.search import Hit
from deallens.serving import bundle

MIN_KEY_CHARS = 16


class SqlRequest(BaseModel):
    sql: str
    max_rows: int = Field(MAX_ROWS, ge=1, le=MAX_ROWS)


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=1_000)
    k: int = Field(5, ge=1, le=MAX_PASSAGES)
    ciks: list[int] = []
    fiscal_years: list[int] = []
    items: list[Literal["1", "1A", "7", "7A"]] = []


class AskRequest(BaseModel):
    question: str = Field(min_length=3, max_length=1_000)


def create_app(
    platform: Platform, api_key: str, model: Callable[[], llm.ChatModel] = llm.from_env
) -> FastAPI:
    if len(api_key) < MIN_KEY_CHARS:
        raise ValueError(f"set DEALLENS_API_KEY to a secret of at least {MIN_KEY_CHARS} characters")
    header = APIKeyHeader(name="X-API-Key", auto_error=False)

    def authorise(key: Annotated[str | None, Security(header)]) -> None:
        if not secrets.compare_digest((key or "").encode(), api_key.encode()):
            raise HTTPException(401, "missing or wrong X-API-Key")

    app = FastAPI(title="DealLens", version="0.1.0")
    locked: list[Any] = [Depends(authorise)]

    async def bad_request(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, 400)

    async def model_failed(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, 502)

    app.add_exception_handler(ToolError, bad_request)
    app.add_exception_handler(UnsafeSqlError, bad_request)
    app.add_exception_handler(analyst.AgentError, model_failed)
    app.add_exception_handler(llm.LlmError, model_failed)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/companies", dependencies=locked)
    def companies(name: str) -> list[dict[str, Any]]:
        return [dict(c) for c in platform.find_company(name)]

    @app.get("/companies/{cik}", dependencies=locked)
    def company(cik: int) -> dict[str, Any]:
        return platform.get_company_profile(cik)

    @app.post("/sql", dependencies=locked)
    def sql(body: SqlRequest) -> Table:
        return platform.query_financials(body.sql, body.max_rows)

    @app.post("/search", dependencies=locked)
    def search(body: SearchRequest) -> list[Hit]:
        return platform.search_filings(body.query, body.k, body.ciks, body.fiscal_years, body.items)

    @app.post("/ask", dependencies=locked)
    def ask(body: AskRequest) -> analyst.Answer:
        return analyst.ask(platform, model(), body.question)

    return app


def main(argv: list[str] | None = None) -> int:
    import uvicorn

    parser = argparse.ArgumentParser(prog="deallens-api", description="Serve the REST API.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)
    data_dir = Settings.from_env().data_dir
    try:
        if lake_url := os.environ.get("DEALLENS_LAKE_URL"):
            data_dir = data_dir / "from_lake"  # never over a full index built on this machine
            bundle.fetch(bundle.LakeStore(lake_url), data_dir)
        app = create_app(Platform(data_dir), os.environ.get("DEALLENS_API_KEY", ""))
    except (FileNotFoundError, ValueError, bundle.BundleError) as exc:
        parser.error(str(exc))
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
