"""Fixtures shared by the tests."""
import shutil
import sqlite3
from pathlib import Path

import pytest

from app.tools import IncidentTools

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def pack(tmp_path):
    """A private copy of the pack that a test may damage."""
    shutil.copytree(ROOT / "docs", tmp_path / "pack" / "docs")
    (tmp_path / "pack" / "data").mkdir()
    shutil.copy(ROOT / "data" / "ops.sqlite", tmp_path / "pack" / "data")

    def change(*statements):
        db = sqlite3.connect(tmp_path / "pack" / "data" / "ops.sqlite")
        for statement in statements:
            db.execute(statement)
        db.commit()
        db.close()
        return IncidentTools(tmp_path / "pack")
    return change
