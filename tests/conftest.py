"""Fixtures shared by several test modules."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fakes import write_chunks, write_warehouse

from deallens.agent.tools import Platform
from deallens.retrieval import build_index


@pytest.fixture(scope="session")
def platform(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Platform]:
    """The platform over a tiny warehouse and a keyword-only passage index."""
    data_dir = tmp_path_factory.mktemp("platform")
    write_warehouse(data_dir)
    write_chunks(data_dir)
    build_index.build(data_dir)
    platform = Platform(data_dir)
    yield platform
    platform.close()
