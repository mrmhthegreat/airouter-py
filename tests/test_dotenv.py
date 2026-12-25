"""Loading a .env file when the command starts."""
from __future__ import annotations

import os

import pytest

from airouter import dotenv as D


@pytest.mark.parametrize("line,want", [
    ("A=1", ("A", "1")), ("export A=1", ("A", "1")), (" A = x y ", ("A", "x y")), ("A=v # note", ("A", "v")),
    ("A=a#b", ("A", "a#b")), ('A="x # y" # c', ("A", "x # y")), (r'A="l\n\"q\" \\"', ("A", 'l\n"q" \\')),
    ("A='$x \\n' z", ("A", "$x \\n")), ('A="open', ("A", "open")), ("A=", ("A", "")), ("A=b=c", ("A", "b=c")),
    ("# A=1", None), ("", None), ("just text", None), ("1A=2", None), ("A B=2", None)])
def test_parse_line(line, want):
    assert D.parse_env_line(line) == want


def test_which_file():
    assert D.env_file_choice("") == (".env", False)
    assert D.env_file_choice(" OFF ") == ("", False)
    assert D.env_file_choice("/etc/a.env") == ("/etc/a.env", True)


def test_load(tmp_path, monkeypatch):
    for k in ("AIR_T1", "AIR_T2"):
        monkeypatch.setenv(k, "x")
        monkeypatch.delenv(k)
    monkeypatch.setenv("AIR_KEPT", "real")
    path = os.environ["PATH"]
    f = tmp_path / ".env"
    f.write_bytes(b"\xef\xbb\xbfAIR_T1=one\r\nAIR_T2='two'\nAIR_KEPT=file\nPATH=/evil\nLD_PRELOAD=x\nPYTHONPATH=x\nnonsense\n")
    f.chmod(0o600)
    r = D.load_env_file(str(f))
    assert (os.environ["AIR_T1"], os.environ["AIR_T2"], os.environ["AIR_KEPT"]) == ("one", "two", "real")
    assert os.environ["PATH"] == path and r.denied == ["PATH", "LD_PRELOAD", "PYTHONPATH"]
    assert r.kept == ["AIR_KEPT"] and r.skipped == 1 and not r.loose
    if os.name != "nt":
        f.chmod(0o644)
        assert D.load_env_file(str(f)).loose


def test_startup(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AIROUTER_ENV_FILE", raising=False)
    D.startup_env(["serve"])  # no file: nothing to say
    assert capsys.readouterr().err == ""
    (tmp_path / ".env").write_text("AIR_T3=secret-value\n")
    monkeypatch.setenv("AIR_T3", "x")
    D.startup_env(["ask"])
    assert capsys.readouterr().err == ""
    D.startup_env(["serve"])
    err = capsys.readouterr().err
    assert "loaded 0 variable(s)" in err and "secret-value" not in err
    monkeypatch.setenv("AIROUTER_ENV_FILE", "missing.env")
    with pytest.raises(SystemExit):
        D.startup_env(["ask"])


def test_too_large_or_a_folder(tmp_path):
    (tmp_path / "big").write_bytes(b"#" * (D.MAX_ENV_FILE_BYTES + 1))
    with pytest.raises(ValueError):
        D.load_env_file(str(tmp_path / "big"))
    with pytest.raises(OSError):
        D.load_env_file(str(tmp_path))
