"""Start-up behaviour of the command line."""
import os
import subprocess
import sys
from pathlib import Path

from app.__main__ import load_env_file

CODE_DIR = Path(__file__).resolve().parents[1]


def test_env_file_allows_a_bom_quotes_and_existing_values(tmp_path, monkeypatch):
    for name in ("T_PLAIN", "T_QUOTED"):
        monkeypatch.setenv(name, "x")   # so monkeypatch removes them afterwards
        monkeypatch.delenv(name)
    monkeypatch.setenv("T_SET", "kept")
    path = tmp_path / ".env"
    path.write_text('T_PLAIN=a\n# note\nT_QUOTED="b"\nT_SET=c\n', encoding="utf-8-sig")
    load_env_file(path)
    assert [os.environ[k] for k in ("T_PLAIN", "T_QUOTED", "T_SET")] == ["a", "b", "kept"]


def test_wrong_data_dir_is_explained(tmp_path):
    done = subprocess.run([sys.executable, "-m", "app", "eval", "--cases", str(tmp_path)], cwd=CODE_DIR,
                          env={**os.environ, "DATA_DIR": str(tmp_path)}, capture_output=True, text=True)
    assert done.returncode != 0 and "Set DATA_DIR" in done.stderr
