"""cm5-availability-cli — Click-based command interface."""

import sys

import click

from cm5_availability_cli import __version__


@click.command()
@click.version_option(__version__, prog_name="cm5-availability-cli")
@click.option(
    "--items",
    envvar="CM5_ITEMS",
    help="Comma-separated ERPNext item codes (default: all SOM-CM5*).",
)
@click.option(
    "--distributors",
    envvar="CM5_DISTRIBUTORS",
    help="Comma-separated subset of farnell,digikey,mouser (default: all).",
)
@click.option(
    "--warehouses",
    envvar="CM5_WAREHOUSES",
    default="Stores - HL",
    show_default=True,
    help="Comma-separated ERPNext warehouse names.",
)
@click.option(
    "--low-stock-threshold",
    envvar="CM5_LOW_STOCK_THRESHOLD",
    type=int,
    default=5,
    show_default=True,
    help="Stock quantity at or below which a distributor row is marked low_stock.",
)
@click.option(
    "--describe",
    is_flag=True,
    help="Print the output JSON Schema and exit.",
)
@click.option(
    "--farnell-api-key",
    envvar="FARNELL_API_KEY",
    help="Farnell (Element14) Product Search API key.",
)
@click.option(
    "--digikey-client-id",
    envvar="DIGIKEY_API_CLIENT_ID",
    help="Digikey OAuth2 client ID.",
)
@click.option(
    "--digikey-client-secret",
    envvar="DIGIKEY_API_CLIENT_SECRET",
    help="Digikey OAuth2 client secret.",
)
@click.option(
    "--mouser-api-app-name",
    envvar="MOUSER_API_APP_NAME",
    help="Mouser API application name.",
)
@click.option(
    "--mouser-api-key",
    envvar="MOUSER_API_KEY",
    help="Mouser Search API key.",
)
@click.option(
    "--digikey-token-path",
    envvar="CM5_DIGIKEY_TOKEN_PATH",
    help="Override path for the Digikey OAuth2 access-token cache file.",
)
def main(
    items: str | None,
    distributors: str | None,
    warehouses: str,
    low_stock_threshold: int,
    describe: bool,
    farnell_api_key: str | None,
    digikey_client_id: str | None,
    digikey_client_secret: str | None,
    mouser_api_app_name: str | None,
    mouser_api_key: str | None,
    digikey_token_path: str | None,
) -> None:
    """Emit a JSON snapshot of CM5 module availability across distributors and ERPNext."""
    if describe:
        from cm5_availability_cli.core.schema import load_schema_text

        click.echo(load_schema_text())
        sys.exit(0)

    # Aggregator wiring lands in Unit 7.
    click.echo(
        '{"error": "aggregator not yet implemented (Unit 7 pending)"}',
        err=False,
    )
    sys.exit(0)


if __name__ == "__main__":
    main()
