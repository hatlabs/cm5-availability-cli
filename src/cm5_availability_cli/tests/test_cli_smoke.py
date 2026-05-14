"""Smoke tests for cli.py — verify the command is callable and packaging works."""

import json
import subprocess
import sys

from click.testing import CliRunner

from cm5_availability_cli import __version__
from cm5_availability_cli.cli import main


def test_help_succeeds():
    runner = CliRunner()
    result = runner.invoke(main, ["--help"])
    assert result.exit_code == 0
    assert "cm5-availability-cli" in result.output.lower() or "CM5" in result.output


def test_version_flag():
    runner = CliRunner()
    result = runner.invoke(main, ["--version"])
    assert result.exit_code == 0
    assert __version__ in result.output


def test_describe_emits_valid_json_schema():
    """The --describe flag must emit a parseable JSON document that names the v1 envelope."""
    runner = CliRunner()
    result = runner.invoke(main, ["--describe"])
    assert result.exit_code == 0
    schema = json.loads(result.output)
    assert "$schema" in schema
    assert schema.get("title", "").startswith("cm5-availability-cli")
    # The envelope shape we promise downstream
    required = set(schema.get("required", []))
    assert {"run_id", "schema_version", "fetched_at", "summary", "items"} <= required


def test_describe_packaged_resource_loads():
    """Schema must load from package resources, not from a file path on disk."""
    from cm5_availability_cli.core.schema import load_schema_text

    text = load_schema_text()
    assert text.startswith("{")
    json.loads(text)  # parses cleanly
