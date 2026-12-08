"""Tests for the useful task-pack handlers (stdlib-only ones).

The file handlers confine paths to PDCI_WORKER_DATA_DIR; the fixture points that
at a temp dir and drops sample files in it.
"""

from __future__ import annotations

import hashlib
import os

import pytest

from pdci.worker.handlers import run_task


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    monkeypatch.setenv("PDCI_WORKER_DATA_DIR", str(tmp_path))
    return tmp_path


def test_hash_file(sandbox):
    (sandbox / "a.bin").write_bytes(b"hello world")
    out = run_task("hash_file", {"path": "a.bin"})
    assert out["digest"] == hashlib.sha256(b"hello world").hexdigest()
    assert out["bytes"] == 11


def test_hash_file_rejects_escape(sandbox):
    # A path that climbs out of the sandbox must be refused.
    with pytest.raises(PermissionError):
        run_task("hash_file", {"path": "../../etc/passwd"})


def test_word_count(sandbox):
    (sandbox / "t.txt").write_text("one two three\nfour five\n", encoding="utf-8")
    out = run_task("word_count", {"path": "t.txt"})
    assert out["lines"] == 2
    assert out["words"] == 5


def test_csv_stats(sandbox):
    (sandbox / "d.csv").write_text(
        "name,score,age\nalice,10,30\nbob,20,40\ncarol,30,50\n", encoding="utf-8"
    )
    out = run_task("csv_stats", {"path": "d.csv"})
    assert out["rows"] == 3
    assert set(out["columns"]) == {"name", "score", "age"}
    assert out["numeric_stats"]["score"]["sum"] == 60
    assert out["numeric_stats"]["age"]["mean"] == 40
    assert "name" not in out["numeric_stats"]  # non-numeric column excluded


def test_gzip_file(sandbox):
    data = b"x" * 10000  # highly compressible
    (sandbox / "big.txt").write_bytes(data)
    out = run_task("gzip_file", {"path": "big.txt"})
    assert os.path.exists(out["output"])
    assert out["bytes_in"] == 10000
    assert out["bytes_out"] < out["bytes_in"]
    assert 0 < out["ratio"] < 1


def test_unknown_handler_errors(sandbox):
    with pytest.raises(RuntimeError):
        run_task("does_not_exist", {})
