"""Output JSON Schema loader.

Loads the v1 envelope schema from package data so it ships with the installed wheel.
"""

from importlib.resources import files


def load_schema_text() -> str:
    """Return the raw JSON Schema text for the v1 output envelope."""
    return files("cm5_availability_cli.schemas").joinpath("output.schema.json").read_text(encoding="utf-8")
