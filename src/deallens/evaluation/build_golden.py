"""Build the retrieval golden set: generate questions with a local LLM, then label passages.

Reads:   data/silver/sec_10k_chunks/strategy=*/ (see deallens-chunks)
Writes:  data/gold/retrieval_v1/
             manifest.json      model, prompt version, sampling seed and settings
             candidates.jsonl   every passage tried: the model's reply and why it was rejected
             questions.jsonl    the accepted questions, with their evidence quotes
             qrels.parquet      graded relevant passages per question and chunking strategy

`generate` needs a local Ollama server with the model pulled. It can be stopped and resumed:
passages already tried are skipped. `label` needs no model and can be rerun at any time, for
example after the passages are re-chunked.

Usage:
    deallens-golden generate --limit 5   # try a few first
    deallens-golden generate             # 100 passages per Item (1, 1A, 7, 7A)
    deallens-golden label
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

from deallens.config import Settings
from deallens.evaluation import golden
from deallens.evaluation.ollama import DEFAULT_URL, OllamaClient, OllamaError
from deallens.processing import build_chunks

DEFAULT_MODEL = "qwen3:4b-instruct-2507-q4_K_M"
SOURCE_STRATEGY = "section"  # questions are written from whole paragraphs
MIN_TOKENS = 80


def output_dir(data_dir: Path) -> Path:
    return data_dir / "gold" / "retrieval_v1"


def question_id(chunk_id: str) -> str:
    return "rq-" + hashlib.md5(chunk_id.encode(), usedforsecurity=False).hexdigest()[:10]


def sample_passages(data_dir: Path, per_item: int, seed: int) -> list[golden.Passage]:
    """Up to `per_item` passages per Item, at most one per company and Item, in a seeded order.

    Passages shorter than MIN_TOKENS, or that are mostly table (more than 5 cell separators),
    are left out. md5 rather than DuckDB's hash(), so the sample does not change with DuckDB.
    """
    source = build_chunks.output_dir(data_dir) / f"strategy={SOURCE_STRATEGY}" / "*.parquet"
    rows = duckdb.execute(
        """
        SELECT chunk_id, cik, company_name, fiscal_year, item, text
        FROM (
            SELECT *, md5(chunk_id || ?) AS draw FROM read_parquet(?)
            WHERE n_tokens >= ? AND len(text) - len(replace(text, '|', '')) <= 5
            QUALIFY row_number() OVER (PARTITION BY item, cik ORDER BY draw) = 1
        )
        QUALIFY row_number() OVER (PARTITION BY item ORDER BY draw) <= ?
        ORDER BY draw
        """,
        [str(seed), source.as_posix(), MIN_TOKENS, per_item],
    ).fetchall()
    return [golden.Passage(*row) for row in rows]


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _check_manifest(target: Path, manifest: dict[str, Any]) -> None:
    path = target / "manifest.json"
    if path.is_file():
        old = json.loads(path.read_text(encoding="utf-8"))
        fixed = ("model", "prompt_version", "seed", "per_item", "options")
        changed = [key for key in fixed if old.get(key) != manifest.get(key)]
        if changed:
            raise RuntimeError(
                f"{target} was generated with other {', '.join(changed)}: "
                "delete it, or use the same settings, to continue"
            )
        manifest["started_at"] = old.get("started_at", manifest["started_at"])
    target.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def generate(
    data_dir: Path,
    client: OllamaClient,
    model: str = DEFAULT_MODEL,
    per_item: int = 100,
    seed: int = 13,
    limit: int | None = None,
) -> Counter[str]:
    """Ask the model for one question per sampled passage. Returns counts of the outcomes."""
    client.require_model(model)
    options = {"temperature": 0.2, "seed": seed, "num_ctx": 4096}
    target = output_dir(data_dir)
    _check_manifest(
        target,
        {
            "model": model,
            "ollama_version": client.version(),
            "prompt_version": golden.PROMPT_VERSION,
            "seed": seed,
            "per_item": per_item,
            "options": options,
            "source_strategy": SOURCE_STRATEGY,
            "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        },
    )
    candidates = target / "candidates.jsonl"
    done = {row["chunk_id"] for row in _read_jsonl(candidates)}
    todo = [p for p in sample_passages(data_dir, per_item, seed) if p.chunk_id not in done]
    outcomes: Counter[str] = Counter()
    start = time.monotonic()
    with candidates.open("a", encoding="utf-8") as out:
        for n, passage in enumerate(todo[:limit], 1):
            try:
                reply = client.chat_json(
                    model, golden.SYSTEM, golden.prompt(passage), golden.SCHEMA, options
                )
            except OllamaError as exc:  # a malformed reply is recorded, not fatal
                if "invalid JSON" not in str(exc) and "not an object" not in str(exc):
                    raise
                reply = {"error": str(exc)}
            reasons = ["no valid reply"] if "error" in reply else golden.check(reply, passage)
            row = {
                "chunk_id": passage.chunk_id,
                "cik": passage.cik,
                "company_name": passage.company_name,
                "fiscal_year": passage.fiscal_year,
                "item": passage.item,
                "reply": reply,
                "accepted": not reasons,
                "reasons": reasons,
            }
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
            out.flush()  # each answer is kept even if the run is stopped
            outcomes["accepted" if not reasons else reasons[0]] += 1
            if n % 10 == 0 or n == len(todo[:limit]):
                rate = n / max(time.monotonic() - start, 1e-3)
                left = (len(todo[:limit]) - n) / rate / 60
                print(
                    f"{n}/{len(todo[:limit])} passages, {outcomes['accepted']} accepted, "
                    f"{rate * 60:.0f}/min, about {left:.0f} min left",
                    flush=True,
                )
    _write_questions(target)
    return outcomes


def _write_questions(target: Path) -> list[dict[str, Any]]:
    questions = [
        {
            "question_id": question_id(row["chunk_id"]),
            "question": row["reply"]["question"].strip(),
            "answer": row["reply"]["answer"].strip(),
            "evidence_quote": row["reply"]["evidence_quote"].strip(),
            "source_chunk_id": row["chunk_id"],
            "cik": row["cik"],
            "company_name": row["company_name"],
            "fiscal_year": row["fiscal_year"],
            "item": row["item"],
        }
        for row in _read_jsonl(target / "candidates.jsonl")
        if row["accepted"]
    ]
    (target / "questions.jsonl").write_text(
        "".join(json.dumps(q, ensure_ascii=False) + "\n" for q in questions), encoding="utf-8"
    )
    return questions


def label(data_dir: Path) -> dict[str, dict[str, float]]:
    """Grade every passage that contains a question's evidence quote, in every strategy."""
    target = output_dir(data_dir)
    questions = _read_jsonl(target / "questions.jsonl")
    if not questions:
        raise FileNotFoundError(f"no questions in {target}: run `deallens-golden generate` first")
    chunks = build_chunks.output_dir(data_dir)
    by_cik: dict[int, list[dict[str, Any]]] = {}
    for q in questions:
        by_cik.setdefault(q["cik"], []).append(q)

    qrels: list[tuple[str, str, str, int, int, float]] = []
    for strategy in build_chunks.STRATEGIES:
        for cik, qs in by_cik.items():
            passages = [
                (chunk_id, year, golden.normalize(text))
                for chunk_id, year, text in duckdb.execute(
                    "SELECT chunk_id, fiscal_year, text FROM read_parquet(?)",
                    [(chunks / f"strategy={strategy}" / f"cik={cik}.parquet").as_posix()],
                ).fetchall()
            ]
            for q in qs:
                quote = golden.normalize(q["evidence_quote"])
                for chunk_id, year, text in passages:
                    share = golden.normalized_coverage(quote, text)
                    if share >= golden.MIN_COVERAGE:
                        grade = 2 if year == q["fiscal_year"] else 1
                        qrels.append((q["question_id"], strategy, chunk_id, year, grade, share))

    with duckdb.connect() as con:
        con.execute(
            "CREATE TABLE qrels (question_id VARCHAR, strategy VARCHAR, chunk_id VARCHAR, "
            "fiscal_year INTEGER, grade INTEGER, coverage DOUBLE)"
        )
        con.executemany("INSERT INTO qrels VALUES (?, ?, ?, ?, ?, ?)", qrels)
        path = (target / "qrels.parquet").as_posix()
        con.execute(f"COPY (SELECT * FROM qrels ORDER BY ALL) TO '{path}' (FORMAT parquet)")
        summary = {
            strategy: {
                "questions_without_evidence": float(missing),
                "grade_2_per_question": float(g2),
                "grade_1_per_question": float(g1),
            }
            for strategy, missing, g2, g1 in con.execute(
                """
                WITH q AS (SELECT unnest(?) AS question_id),
                s AS (SELECT unnest(?) AS strategy),
                per AS (
                    SELECT s.strategy, q.question_id,
                        count(*) FILTER (WHERE r.grade = 2) AS g2,
                        count(*) FILTER (WHERE r.grade = 1) AS g1
                    FROM q CROSS JOIN s
                    LEFT JOIN qrels r USING (question_id, strategy)
                    GROUP BY ALL
                )
                SELECT strategy, count(*) FILTER (WHERE g2 = 0), avg(g2), avg(g1)
                FROM per GROUP BY strategy ORDER BY strategy
                """,
                [[q["question_id"] for q in questions], list(build_chunks.STRATEGIES)],
            ).fetchall()
        }
    for strategy, stats in summary.items():
        print(
            f"{strategy}: {stats['grade_2_per_question']:.2f} passages of grade 2 and "
            f"{stats['grade_1_per_question']:.2f} of grade 1 per question; "
            f"{stats['questions_without_evidence']:.0f} questions with no grade-2 passage"
        )
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="deallens-golden", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    gen = sub.add_parser("generate", help="write questions with a local LLM (Ollama)")
    gen.add_argument("--model", default=DEFAULT_MODEL)
    gen.add_argument("--per-item", type=int, default=100, help="passages per Item (default 100)")
    gen.add_argument("--seed", type=int, default=13)
    gen.add_argument("--limit", type=int, help="try only the next N passages")
    gen.add_argument("--ollama-url", default=DEFAULT_URL)
    sub.add_parser("label", help="find the passages that contain each evidence quote")
    args = parser.parse_args(argv)
    data_dir = Settings.from_env().data_dir
    try:
        if args.command == "generate":
            with OllamaClient(args.ollama_url) as client:
                outcomes = generate(
                    data_dir, client, args.model, args.per_item, args.seed, args.limit
                )
            print("outcomes:", dict(outcomes.most_common()))
        else:
            label(data_dir)
    except (FileNotFoundError, RuntimeError) as exc:
        print(exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
