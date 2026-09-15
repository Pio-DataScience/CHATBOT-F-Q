"""Validated product configuration with file or Oracle-backed options."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from src.db.product_options import (
    ProductOptionsError,
    fetch_oracle_consoles,
    fetch_oracle_subconsoles,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PRODUCTS_CONFIG_PATH = PROJECT_ROOT / "config" / "products.json"
ALLOWED_PRODUCT_IDS = frozenset({"BANKBI", "BPM"})
_ORACLE_IDENTIFIER_RE = re.compile(r"^[A-Z][A-Z0-9_$#]{0,127}$")


class ProductError(ValueError):
    """Base class for product configuration and selection errors."""


class ProductConfigError(ProductError):
    """Raised when the static product configuration is unusable."""


class ProductNotFoundError(ProductError):
    """Raised when a requested product does not exist."""


class ProductDisabledError(ProductError):
    """Raised when a requested product is not enabled."""


class ProductSelectionError(ProductError):
    """Raised when console ownership or selection is invalid."""


class ProductDataSourceError(ProductError):
    """Raised when configured product options cannot be loaded."""


def _require_nonempty_string(value: Any, location: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ProductConfigError(f"{location} must be a non-empty string")


def _require_id(value: Any, location: str) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ProductConfigError(f"{location} must be a positive integer")


def validate_product_config(config: Any) -> dict[str, Any]:
    """Validate and return a product configuration document."""
    if not isinstance(config, dict):
        raise ProductConfigError("product configuration must be an object")
    if type(config.get("version")) is not int or config["version"] != 3:
        raise ProductConfigError("product configuration version must be 3")

    products = config.get("products")
    if not isinstance(products, list) or not products:
        raise ProductConfigError("products must be a non-empty list")

    product_ids: set[str] = set()
    for product_index, product in enumerate(products):
        location = f"products[{product_index}]"
        if not isinstance(product, dict):
            raise ProductConfigError(f"{location} must be an object")

        product_id = product.get("id")
        _require_nonempty_string(product_id, f"{location}.id")
        if product_id not in ALLOWED_PRODUCT_IDS:
            raise ProductConfigError(f"unsupported product id: {product_id!r}")
        if product_id in product_ids:
            raise ProductConfigError(f"duplicate product id: {product_id}")
        product_ids.add(product_id)

        _require_nonempty_string(product.get("name"), f"{location}.name")
        enabled = product.get("enabled")
        if not isinstance(enabled, bool):
            raise ProductConfigError(f"{location}.enabled must be a boolean")
        disabled_reason = product.get("disabled_reason")
        if enabled:
            if disabled_reason is not None and not isinstance(disabled_reason, str):
                raise ProductConfigError(
                    f"{location}.disabled_reason must be a string or null"
                )
        else:
            _require_nonempty_string(disabled_reason, f"{location}.disabled_reason")

        source = product.get("options_source")
        if not isinstance(source, dict):
            raise ProductConfigError(f"{location}.options_source must be an object")
        source_type = source.get("type")
        if source_type == "file":
            if set(source) != {"type"}:
                raise ProductConfigError(
                    f"{location}.options_source contains unsupported file settings"
                )
        elif source_type == "oracle":
            common_source_fields = {
                "type",
                "adapter",
                "schema",
                "console_table",
                "subconsole_table",
            }
            adapter = source.get("adapter")
            if adapter == "pio_utilities":
                expected_source_fields = common_source_fields | {
                    "console_code_multiplier"
                }
            elif adapter == "pio_console":
                expected_source_fields = common_source_fields
            else:
                raise ProductConfigError(
                    f"{location}.options_source.adapter must be pio_utilities or pio_console"
                )
            if set(source) != expected_source_fields:
                raise ProductConfigError(
                    f"{location}.options_source must contain exactly: "
                    + ", ".join(sorted(expected_source_fields))
                )
            for field in ("schema", "console_table", "subconsole_table"):
                value = source.get(field)
                if not isinstance(value, str) or not _ORACLE_IDENTIFIER_RE.fullmatch(
                    value
                ):
                    raise ProductConfigError(
                        f"{location}.options_source.{field} must be an uppercase Oracle identifier"
                    )
            if adapter == "pio_utilities":
                multiplier = source.get("console_code_multiplier")
                if (
                    not isinstance(multiplier, int)
                    or isinstance(multiplier, bool)
                    or multiplier < 2
                ):
                    raise ProductConfigError(
                        f"{location}.options_source.console_code_multiplier must be an integer greater than 1"
                    )
        else:
            raise ProductConfigError(
                f"{location}.options_source.type must be file or oracle"
            )

        consoles = product.get("consoles")
        if not isinstance(consoles, list):
            raise ProductConfigError(f"{location}.consoles must be a list")
        if source_type == "oracle" and consoles:
            raise ProductConfigError(
                f"database-backed product {product_id} cannot contain file console values"
            )
        if not enabled and consoles:
            raise ProductConfigError(f"disabled product {product_id} cannot own consoles")

        console_ids: set[int] = set()
        subconsole_owners: dict[int, int] = {}
        for console_index, console in enumerate(consoles):
            console_location = f"{location}.consoles[{console_index}]"
            if not isinstance(console, dict):
                raise ProductConfigError(f"{console_location} must be an object")
            console_id = console.get("id")
            _require_id(console_id, f"{console_location}.id")
            if console_id in console_ids:
                raise ProductConfigError(
                    f"duplicate console id {console_id} in product {product_id}"
                )
            console_ids.add(console_id)
            for field in ("desc_eng", "desc_nat"):
                _require_nonempty_string(
                    console.get(field), f"{console_location}.{field}"
                )

            subconsoles = console.get("subconsoles")
            if not isinstance(subconsoles, list):
                raise ProductConfigError(
                    f"{console_location}.subconsoles must be a list"
                )
            for subconsole_index, subconsole in enumerate(subconsoles):
                sub_location = (
                    f"{console_location}.subconsoles[{subconsole_index}]"
                )
                if not isinstance(subconsole, dict):
                    raise ProductConfigError(f"{sub_location} must be an object")
                subconsole_id = subconsole.get("id")
                _require_id(subconsole_id, f"{sub_location}.id")
                owner = subconsole.get("console_id")
                _require_id(owner, f"{sub_location}.console_id")
                if owner != console_id:
                    raise ProductConfigError(
                        f"subconsole {subconsole_id} declares console {owner}, "
                        f"but is nested under console {console_id}"
                    )
                if subconsole_id in subconsole_owners:
                    raise ProductConfigError(
                        f"subconsole {subconsole_id} is owned by multiple consoles "
                        f"in product {product_id}"
                    )
                subconsole_owners[subconsole_id] = console_id
                for field in ("desc_eng", "desc_nat"):
                    _require_nonempty_string(
                        subconsole.get(field), f"{sub_location}.{field}"
                    )

    return config


def load_product_config(path: str | Path | None = None) -> dict[str, Any]:
    """Load product configuration relative to the project root and validate it."""
    config_path = Path(path) if path is not None else PRODUCTS_CONFIG_PATH
    try:
        with config_path.open("r", encoding="utf-8") as source:
            config = json.load(source)
    except (OSError, json.JSONDecodeError) as exc:
        raise ProductConfigError(
            f"could not load product configuration: {config_path}"
        ) from exc
    return validate_product_config(config)


def list_products(path: str | Path | None = None) -> list[dict[str, Any]]:
    """Return public product summaries, including disabled products."""
    products = load_product_config(path)["products"]
    return [
        {
            "id": product["id"],
            "name": product["name"],
            "enabled": product["enabled"],
            "disabled_reason": product.get("disabled_reason"),
            "options_source": product["options_source"]["type"],
        }
        for product in products
    ]


def get_product(product_id: str, path: str | Path | None = None) -> dict[str, Any]:
    """Return full details for one configured product."""
    if not isinstance(product_id, str):
        raise ProductNotFoundError("product must be a string")
    for product in load_product_config(path)["products"]:
        if product["id"] == product_id:
            return product
    raise ProductNotFoundError(f"unknown product: {product_id}")


def get_product_details(
    product_id: str, path: str | Path | None = None
) -> dict[str, Any]:
    """Alias for callers that prefer an explicit details operation."""
    return get_product(product_id, path)


def get_consoles(product_id: str, path: str | Path | None = None) -> list[dict]:
    """Return console options for a product."""
    return _consoles_for_product(get_product(product_id, path))


def get_subconsoles(
    product_id: str, console_id: int, path: str | Path | None = None
) -> list[dict]:
    """Return subconsole options owned by a product console."""
    if not isinstance(console_id, int) or isinstance(console_id, bool):
        raise ProductSelectionError("console id must be an integer")
    product = get_product(product_id, path)
    console = next(
        (item for item in _consoles_for_product(product) if item["id"] == console_id),
        None,
    )
    if console is None:
        raise ProductSelectionError(
            f"console {console_id} does not belong to product {product_id}"
        )
    return _subconsoles_for_product(product, console_id, console)


def _consoles_for_product(product: dict[str, Any]) -> list[dict[str, Any]]:
    source = product["options_source"]
    if source["type"] == "file":
        return product["consoles"]
    try:
        consoles = fetch_oracle_consoles(source)
    except ProductOptionsError as exc:
        raise ProductDataSourceError(
            f"{product['id']} console options are unavailable: {exc}"
        ) from exc
    if not consoles:
        raise ProductDataSourceError(
            f"{product['id']} has no database console options"
        )
    return consoles


def _subconsoles_for_product(
    product: dict[str, Any], console_id: int, console: dict[str, Any]
) -> list[dict[str, Any]]:
    source = product["options_source"]
    if source["type"] == "file":
        return console["subconsoles"]
    try:
        return fetch_oracle_subconsoles(source, console_id)
    except ProductOptionsError as exc:
        raise ProductDataSourceError(
            f"{product['id']} sub-console options are unavailable: {exc}"
        ) from exc


def validate_selection(
    product_id: str,
    console_id: int,
    subconsole_id: int,
    path: str | Path | None = None,
) -> dict[str, Any]:
    """Validate an enabled product and its console/subconsole relationship."""
    if not isinstance(console_id, int) or isinstance(console_id, bool):
        raise ProductSelectionError("console id must be an integer")
    if not isinstance(subconsole_id, int) or isinstance(subconsole_id, bool):
        raise ProductSelectionError("subconsole id must be an integer")
    product = get_product(product_id, path)
    if not product["enabled"]:
        raise ProductDisabledError(
            product["disabled_reason"] or f"product {product_id} is disabled"
        )

    console = next(
        (item for item in _consoles_for_product(product) if item["id"] == console_id),
        None,
    )
    if console is None:
        raise ProductSelectionError(
            f"console {console_id} does not belong to product {product_id}"
        )

    subconsoles = _subconsoles_for_product(product, console_id, console)
    if not subconsoles and subconsole_id == 0:
        subconsole = None
    else:
        subconsole = next(
            (item for item in subconsoles if item["id"] == subconsole_id), None
        )
        if subconsole is None:
            raise ProductSelectionError(
                f"subconsole {subconsole_id} does not belong to console {console_id} "
                f"for product {product_id}"
            )

    return {"product": product, "console": console, "subconsole": subconsole}


load_products = load_product_config
get_products = list_products
validate_product_selection = validate_selection
