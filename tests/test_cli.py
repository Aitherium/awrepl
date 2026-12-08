"""CLI tests for awrepl (`--version`, `--self-test`, `run`)."""

import json
import subprocess
import sys

import awrepl
import pytest
from awrepl.cli import main


class TestVersionFlag:
    def test_version_flag_subprocess(self):
        proc = subprocess.run(
            [sys.executable, "-m", "awrepl", "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0
        assert f"awrepl {awrepl.__version__}" in proc.stdout

    def test_short_version_flag_subprocess(self):
        proc = subprocess.run(
            [sys.executable, "-m", "awrepl", "-V"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0
        assert f"awrepl {awrepl.__version__}" in proc.stdout

    def test_version_flag_direct_main(self, capsys):
        with pytest.raises(SystemExit) as exc_info:
            main(["--version"])
        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert f"awrepl {awrepl.__version__}" in captured.out

    def test_version_matches_installed_metadata(self):
        from importlib.metadata import PackageNotFoundError, version

        try:
            installed = version("awrepl")
        except PackageNotFoundError:
            pytest.skip("awrepl package metadata not installed in this environment")
        assert awrepl.__version__ == installed


class TestSelfTestFlag:
    def test_self_test_subprocess(self):
        proc = subprocess.run(
            [sys.executable, "-m", "awrepl", "--self-test"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0
        assert "SELF-TEST: awrepl ok" in proc.stdout

    def test_self_test_direct_main(self, capsys):
        rc = main(["--self-test"])
        assert rc == 0
        captured = capsys.readouterr()
        assert "SELF-TEST: awrepl ok" in captured.out


class TestRunSubcommand:
    def test_run_plain_output(self):
        proc = subprocess.run(
            [sys.executable, "-m", "awrepl", "run", "x = 6 * 7; print(x)"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0
        assert proc.stdout.strip() == "42"

    def test_run_json_output(self):
        proc = subprocess.run(
            [sys.executable, "-m", "awrepl", "--json", "run", "2 + 2"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0
        payload = json.loads(proc.stdout)
        assert payload["value"] == "4"
        assert payload["exception"] is None
