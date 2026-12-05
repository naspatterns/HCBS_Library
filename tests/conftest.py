"""Shared fixtures: a fake Drive tree and helpers to run the indexers on it."""
from __future__ import annotations

import hashlib
import sqlite3
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "indexer"))
sys.path.insert(0, str(REPO))

import build_index  # noqa: E402


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class FakeDrive:
    """A temp directory standing in for the Drive for Desktop mount.

    Drive IDs are derived from the inode, so moving or renaming a file keeps
    its ID (like Drive) while copying it gives a new one (like a re-upload).
    """

    def __init__(self, tmp_path: Path):
        self.root = tmp_path / "drive"
        self.root.mkdir()
        self.db = tmp_path / "catalog.sqlite"
        self.cfg_path = tmp_path / "config.yaml"
        self.text_root = tmp_path / "ocr_text"
        self.text_root.mkdir()
        self.plan = tmp_path / "plan.tsv"
        self.include: list[str] = []

    def add(self, relpath: str, content: str = "x") -> Path:
        p = self.root / relpath
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def write_config(self, include: list[str] | None = None,
                     library_root: str | None = None) -> None:
        self.include = include or []
        cfg = {"library_root": library_root} if library_root else {}
        self.cfg_path.write_text(yaml.safe_dump({
            **cfg,
            "drive_root": str(self.root),
            "include_folders": self.include,
            "file_extensions": [".pdf"],
            "soft_delete": True,
            "ocr": {"text_root": str(self.text_root)},
        }, allow_unicode=True), encoding="utf-8")

    def index(self, *extra: str) -> int:
        return build_index.main([
            "--config", str(self.cfg_path), "--db", str(self.db),
            "--plan-out", str(self.plan), *extra,
        ])

    def rows(self) -> dict[str, dict]:
        con = sqlite3.connect(str(self.db))
        con.row_factory = sqlite3.Row
        out = {r["id"]: dict(r) for r in con.execute("SELECT * FROM documents")}
        con.close()
        return out

    def plan_rows(self) -> list[list[str]]:
        lines = self.plan.read_text(encoding="utf-8").splitlines()[1:]
        return [ln.split("\t") for ln in lines]


@pytest.fixture
def drive(tmp_path, monkeypatch):
    monkeypatch.setattr(
        build_index, "get_drive_file_id",
        lambda path: f"id{Path(path).stat().st_ino}",
    )
    return FakeDrive(tmp_path)
