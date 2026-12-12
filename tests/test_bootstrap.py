import os
import sys

import pytest

from hmut import bootstrap


@pytest.fixture
def execs(monkeypatch):
    calls = []
    monkeypatch.setattr(os, "execve", lambda path, args, env: calls.append((path, args, env)))
    monkeypatch.setattr(sys, "argv", ["hmut", "version"])
    monkeypatch.delenv(bootstrap.GUARD_ENV, raising=False)
    return calls


def test_python_package_install_is_untouched(execs):
    bootstrap.ensure_own_files()
    assert execs == []


def test_own_files_start_normally(execs, monkeypatch, tmp_path):
    (tmp_path / bootstrap.marker_name()).touch()
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    bootstrap.ensure_own_files()
    assert execs == []


@pytest.mark.skipif(os.name == "nt", reason="posix yeniden başlatma")
def test_files_of_another_version_restart_once(execs, monkeypatch, tmp_path):
    (tmp_path / bootstrap.marker_name("0.0.1")).touch()
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    bootstrap.ensure_own_files()
    [(path, args, env)] = execs
    assert (path, args[1:]) == (sys.executable, ["version"])
    assert env[bootstrap.RESET_ENV] == "1"
    monkeypatch.setenv(bootstrap.GUARD_ENV, "1")
    bootstrap.ensure_own_files()
    assert len(execs) == 1
