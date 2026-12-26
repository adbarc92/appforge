"""atomic_write_text replaces a file completely or not at all."""

import os

import pytest

from backend.atomic_io import atomic_write_text


def test_creates_and_replaces(tmp_path):
    target = tmp_path / "f.txt"
    atomic_write_text(target, "a much longer first version")
    atomic_write_text(str(target), "café")
    assert target.read_bytes() == "café".encode()
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize("failing", ["fsync", "replace"])
def test_failure_keeps_the_old_file_and_cleans_up(tmp_path, monkeypatch, failing):
    target = tmp_path / "f.txt"
    target.write_text("old", encoding="utf-8")

    def fail(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(os, failing, fail)
    with pytest.raises(OSError, match="disk full"):
        atomic_write_text(target, "new")
    assert target.read_text(encoding="utf-8") == "old"
    assert list(tmp_path.iterdir()) == [target]


def test_missing_parent_directory_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        atomic_write_text(tmp_path / "missing" / "f.txt", "x")
