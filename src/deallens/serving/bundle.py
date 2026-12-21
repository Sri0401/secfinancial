"""The data the deployed API needs, packed small: build it here, download it there.

The full search index holds three chunking strategies and their vectors (1 GB). The API needs the
marts and one strategy with keyword search, so the bundle holds only those, laid out so that
`tools.Platform` can open it like any data folder.

Reads:   data/warehouse/deallens.duckdb, data/silver/sec_10k_chunks/strategy=section/
Writes:  data/gold/serving/  warehouse/deallens.duckdb, index/passages.duckdb
                             manifest.json (each file's size and SHA-256)

In the cloud, `fetch` downloads the bundle from the lake when the container starts, as the
container's managed identity, and refuses files that do not match the manifest.

Usage:
    deallens-bundle          # build; the README shows how to upload it
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

import duckdb

from deallens.agent.sql_guard import MARTS
from deallens.agent.tools import warehouse_path
from deallens.config import Settings
from deallens.processing import build_chunks
from deallens.retrieval.build_index import add_passages, index_path

STRATEGY = "section"
MANIFEST = "manifest.json"
PREFIX = "serving"  # the bundle's folder in the lake's gold container
FILES = ("warehouse/deallens.duckdb", "index/passages.duckdb")
_LIMITS: dict[str, str | bool | int | float | list[str]] = {"memory_limit": "500MB", "threads": 2}


class BundleError(RuntimeError):
    pass


class Store(Protocol):
    """Where the bundle is downloaded from. Tests use a folder."""

    def read(self, name: str) -> Iterator[bytes]: ...


def bundle_dir(data_dir: Path) -> Path:
    return data_dir / "gold" / PREFIX


def build(data_dir: Path) -> Path:
    warehouse = warehouse_path(data_dir)
    chunks = build_chunks.output_dir(data_dir) / f"strategy={STRATEGY}"
    if not warehouse.is_file():
        raise FileNotFoundError(f"{warehouse} does not exist: run `dbt build` first")
    if not chunks.is_dir():
        raise FileNotFoundError(f"{chunks} does not exist: run `deallens-chunks` first")
    target = bundle_dir(data_dir)
    (target / MANIFEST).unlink(missing_ok=True)  # no manifest: not a finished bundle

    with duckdb.connect(_fresh(warehouse_path(target)), config=_LIMITS) as con:
        con.execute(f"ATTACH '{_quoted(warehouse)}' AS source (READ_ONLY)")
        con.execute("CREATE SCHEMA marts")
        for mart in sorted(MARTS):
            con.execute(f"CREATE TABLE marts.{mart} AS SELECT * FROM source.marts.{mart}")
    with duckdb.connect(_fresh(index_path(target)), config=_LIMITS) as con:
        con.execute("INSTALL fts; LOAD fts")
        add_passages(con, chunks, STRATEGY)

    manifest = {
        "built_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "files": {
            name: {"bytes": (target / name).stat().st_size, "sha256": _sha256(target / name)}
            for name in FILES
        },
    }
    (target / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return target


def fetch(store: Store, target: Path) -> None:
    """Download the bundle into `target`. A file that does not match the manifest is refused."""
    try:
        files = json.loads(b"".join(store.read(MANIFEST)))["files"]
        expected = {name: str(files[name]["sha256"]) for name in FILES}
    except (ValueError, KeyError, TypeError) as exc:
        raise BundleError(f"the bundle's {MANIFEST} is not valid") from exc
    for name, sha256 in expected.items():
        path = target / name
        if path.is_file() and _sha256(path) == sha256:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".part")
        digest = hashlib.sha256()
        with partial.open("wb") as out:
            for block in store.read(name):
                digest.update(block)
                out.write(block)
        if digest.hexdigest() != sha256:
            partial.unlink()
            raise BundleError(f"{name} does not match its checksum: upload the bundle again")
        os.replace(partial, path)


class LakeStore:
    """The gold container, read as the managed identity in AZURE_CLIENT_ID (or your az login)."""

    def __init__(self, account_url: str) -> None:
        from azure.identity import DefaultAzureCredential
        from azure.storage.blob import ContainerClient

        if not account_url.startswith("https://"):
            raise BundleError("DEALLENS_LAKE_URL must start with https://")
        self._container = ContainerClient(account_url, "gold", credential=DefaultAzureCredential())

    def read(self, name: str) -> Iterator[bytes]:
        from azure.core.exceptions import AzureError

        try:
            yield from self._container.download_blob(f"{PREFIX}/{name}").chunks()
        except AzureError as exc:
            raise BundleError(f"could not read {name} from the lake: {exc}") from exc


def _fresh(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    return path.as_posix()


def _quoted(path: Path) -> str:
    return path.as_posix().replace("'", "''")


def _sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(prog="deallens-bundle", description=__doc__.split("\n")[0]).parse_args(
        argv
    )
    try:
        target = build(Settings.from_env().data_dir)
    except (FileNotFoundError, duckdb.Error) as exc:
        print(exc, file=sys.stderr)
        return 2
    for name in FILES:
        print(f"{target / name}: {(target / name).stat().st_size / 1e6:.0f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
