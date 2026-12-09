import os
from pathlib import Path

import pytest

from deallens.config import load_dotenv


@pytest.mark.parametrize("bom", [b"", b"\xef\xbb\xbf"])
def test_dotenv_reads_first_key_with_or_without_bom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bom: bytes
) -> None:
    monkeypatch.delenv("DEALLENS_TEST_KEY", raising=False)
    env = tmp_path / ".env"
    env.write_bytes(bom + b'DEALLENS_TEST_KEY="Example Org ops@example.com"\r\nOTHER=1\r\n')
    load_dotenv(env)
    assert os.environ["DEALLENS_TEST_KEY"] == "Example Org ops@example.com"


def test_dotenv_does_not_override_existing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEALLENS_TEST_KEY", "from-shell")
    env = tmp_path / ".env"
    env.write_text("DEALLENS_TEST_KEY=from-file\n", encoding="utf-8")
    load_dotenv(env)
    assert os.environ["DEALLENS_TEST_KEY"] == "from-shell"
