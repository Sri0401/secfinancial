"""Serving bundle tests. A folder stands in for the lake: Azure is never contacted."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fakes import write_chunks, write_warehouse

from deallens.agent.tools import Platform
from deallens.serving import api, bundle


class FolderStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.reads: list[str] = []

    def read(self, name: str) -> Iterator[bytes]:
        self.reads.append(name)
        yield (self.root / name).read_bytes()


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Path:
    data_dir = tmp_path_factory.mktemp("bundle")
    write_warehouse(data_dir)
    write_chunks(data_dir)
    return bundle.build(data_dir)


def test_a_fetched_bundle_serves_numbers_and_text(built: Path, tmp_path: Path) -> None:
    bundle.fetch(FolderStore(built), tmp_path)
    platform = Platform(tmp_path)
    assert platform.query_financials("SELECT count(*) FROM metric_annual").rows == [[3]]
    assert platform.search_filings("steel shortages")[0].cik == 2
    platform.close()


def test_fetch_skips_files_already_there(built: Path, tmp_path: Path) -> None:
    bundle.fetch(FolderStore(built), tmp_path)
    again = FolderStore(built)
    bundle.fetch(again, tmp_path)
    assert again.reads == [bundle.MANIFEST]


def test_fetch_refuses_a_file_that_does_not_match(built: Path, tmp_path: Path) -> None:
    class Damaged(FolderStore):
        def read(self, name: str) -> Iterator[bytes]:
            yield from super().read(name)
            if name != bundle.MANIFEST:
                yield b"x"

    with pytest.raises(bundle.BundleError, match="checksum"):
        bundle.fetch(Damaged(built), tmp_path)
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]


@pytest.mark.parametrize("manifest", ["not json", "{}", json.dumps({"files": {}}), "[]"])
def test_fetch_refuses_a_bad_manifest(tmp_path: Path, manifest: str) -> None:
    (tmp_path / bundle.MANIFEST).write_text(manifest)
    with pytest.raises(bundle.BundleError, match="not valid"):
        bundle.fetch(FolderStore(tmp_path), tmp_path / "out")


def test_build_says_what_is_missing(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="dbt build"):
        bundle.build(tmp_path)


def test_lake_url_must_be_https() -> None:
    with pytest.raises(bundle.BundleError, match="https"):
        bundle.LakeStore("http://x.test")


def test_api_never_downloads_over_local_data(
    built: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_warehouse(tmp_path)
    local = tmp_path / "warehouse" / "deallens.duckdb"
    before = local.read_bytes()
    monkeypatch.setenv("DEALLENS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DEALLENS_LAKE_URL", "https://lake.test")
    monkeypatch.setenv("DEALLENS_API_KEY", "a-test-key-of-enough-length")
    monkeypatch.setattr(bundle, "LakeStore", lambda url: FolderStore(built))
    monkeypatch.setattr("uvicorn.run", lambda *args, **kwargs: None)
    assert api.main([]) == 0
    assert local.read_bytes() == before
    assert (tmp_path / "from_lake" / "index" / "passages.duckdb").is_file()
