"""cm5-availability-cli — Click-based command interface."""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import click

from cm5_availability_cli import __version__

EXIT_OK = 0
EXIT_USAGE = 1  # default Click behavior
EXIT_MISSING_CREDENTIALS = 2
EXIT_ERPNEXT_FAILURE = 3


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
    "--farnell-api-app-name",
    envvar="FARNELL_API_APP_NAME",
    help="Farnell (Element14) API application name.",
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
@click.option(
    "-v",
    "--verbose",
    is_flag=True,
    help="Log warnings to stderr (silent by default).",
)
def main(
    items: str | None,
    distributors: str | None,
    warehouses: str,
    low_stock_threshold: int,
    describe: bool,
    farnell_api_key: str | None,
    farnell_api_app_name: str | None,
    digikey_client_id: str | None,
    digikey_client_secret: str | None,
    mouser_api_app_name: str | None,
    mouser_api_key: str | None,
    digikey_token_path: str | None,
    verbose: bool,
) -> None:
    """Emit a JSON snapshot of CM5 module availability across distributors and ERPNext."""
    if describe:
        from cm5_availability_cli.core.schema import load_schema_text

        click.echo(load_schema_text())
        sys.exit(EXIT_OK)

    logging.basicConfig(
        level=logging.WARNING if verbose else logging.ERROR,
        format="%(levelname)s %(name)s: %(message)s",
    )

    from cm5_availability_cli.core.distributors.base import CANONICAL_DISTRIBUTORS

    requested_distributors = _parse_csv(distributors) or list(CANONICAL_DISTRIBUTORS)
    requested_distributors = [d.lower() for d in requested_distributors]
    requested_items = _parse_csv(items)
    requested_warehouses = _parse_csv(warehouses) or ["Stores - HL"]

    # Resolve missing-credentials → exit 2.
    missing: list[str] = []
    if "farnell" in requested_distributors and not farnell_api_key:
        missing.append("FARNELL_API_KEY")
    if "digikey" in requested_distributors and not (
        digikey_client_id and digikey_client_secret
    ):
        missing.append("DIGIKEY_API_CLIENT_ID/SECRET")
    if "mouser" in requested_distributors and not mouser_api_key:
        missing.append("MOUSER_API_KEY")
    if missing:
        click.echo(
            f"Missing credentials for requested distributors: {', '.join(missing)}",
            err=True,
        )
        sys.exit(EXIT_MISSING_CREDENTIALS)

    # Fetch ERPNext data; fatal on failure.
    from cm5_availability_cli.core.erpnext_source import (
        ERPNextSourceError,
        fetch_items,
    )

    try:
        all_items = fetch_items(warehouses=requested_warehouses)
    except ERPNextSourceError as exc:
        click.echo(f"ERPNext source failed: {exc}", err=True)
        sys.exit(EXIT_ERPNEXT_FAILURE)

    if requested_items:
        wanted = set(requested_items)
        all_items = [it for it in all_items if it.item_code in wanted]

    # Build distributor clients only for requested+credentialed distributors.
    from cm5_availability_cli.core.distributors.base import (
        CANONICAL_DISTRIBUTORS,
        DistributorClient,
    )
    from cm5_availability_cli.core.distributors.digikey import DigikeyClient
    from cm5_availability_cli.core.distributors.digikey_token import DigikeyTokenCache
    from cm5_availability_cli.core.distributors.farnell import FarnellClient
    from cm5_availability_cli.core.distributors.mouser import MouserClient
    from cm5_availability_cli.core.fx import FXConverter

    clients: list[DistributorClient] = []
    if "farnell" in requested_distributors and farnell_api_key:
        clients.append(FarnellClient(api_key=farnell_api_key, api_app_name=farnell_api_app_name))
    if "mouser" in requested_distributors and mouser_api_key:
        clients.append(MouserClient(api_key=mouser_api_key, api_app_name=mouser_api_app_name))
    if "digikey" in requested_distributors and digikey_client_id and digikey_client_secret:
        token_cache = DigikeyTokenCache(Path(digikey_token_path)) if digikey_token_path else None
        clients.append(
            DigikeyClient(
                client_id=digikey_client_id,
                client_secret=digikey_client_secret,
                token_cache=token_cache,
            )
        )

    fx = FXConverter()
    try:
        from cm5_availability_cli.core.aggregator import run_aggregator

        envelope = run_aggregator(
            items=all_items,
            clients=clients,
            fx=fx,
            low_stock_threshold=low_stock_threshold,
        )

        # Reflect 'no_key' / 'skipped' in summary for distributors we didn't dispatch.
        configured_names = {c.name for c in clients}
        for name in CANONICAL_DISTRIBUTORS:
            if name in requested_distributors and name not in configured_names:
                envelope["summary"][name] = "no_key"
            elif name not in requested_distributors:
                envelope["summary"][name] = "skipped"

        click.echo(json.dumps(envelope, indent=2, default=str))
    finally:
        for client in clients:
            client.close()
        fx.close()

    sys.exit(EXIT_OK)


def _parse_csv(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in value.split(",") if part.strip()]


if __name__ == "__main__":
    main()
