"""Read product console and sub-console options from Oracle."""

from __future__ import annotations

import os
import re
from decimal import Decimal
from typing import Any

import oracledb


_IDENTIFIER_RE = re.compile(r"^[A-Z][A-Z0-9_$#]{0,127}$")


class ProductOptionsError(RuntimeError):
    """Raised when database-backed product options cannot be loaded."""


def _positive_integer(value: Any, label: str) -> int:
    if isinstance(value, bool):
        raise ProductOptionsError(f"{label} must be a positive integer")
    if isinstance(value, Decimal):
        if value != value.to_integral_value():
            raise ProductOptionsError(f"{label} must be a positive integer")
        value = int(value)
    if not isinstance(value, int) or value <= 0:
        raise ProductOptionsError(f"{label} must be a positive integer")
    return value


def encode_console_id(console_code: Any, utility_code: Any, multiplier: int) -> int:
    """Encode the PIO_UTILITIES composite key as one result console code."""
    parent = _positive_integer(console_code, "CONSOLE_CODE")
    utility = _positive_integer(utility_code, "UTILITIY_CODE")
    if utility >= multiplier:
        raise ProductOptionsError(
            f"UTILITIY_CODE must be less than the configured multiplier {multiplier}"
        )
    return parent * multiplier + utility


def decode_console_id(encoded_id: Any, multiplier: int) -> tuple[int, int]:
    """Decode one result console code into the PIO_UTILITIES composite key."""
    encoded = _positive_integer(encoded_id, "console id")
    console_code, utility_code = divmod(encoded, multiplier)
    if console_code <= 0 or utility_code <= 0:
        raise ProductOptionsError("console id is not a valid encoded composite key")
    return console_code, utility_code


def _qualified_table(source: dict[str, Any], key: str) -> str:
    schema = source.get("schema")
    table = source.get(key)
    if not isinstance(schema, str) or not _IDENTIFIER_RE.fullmatch(schema):
        raise ProductOptionsError("Oracle schema is invalid")
    if not isinstance(table, str) or not _IDENTIFIER_RE.fullmatch(table):
        raise ProductOptionsError(f"Oracle {key} is invalid")
    return f"{schema}.{table}"


def _connect():
    settings = {
        "dsn": os.getenv("DB_DSN", "").strip(),
        "user": os.getenv("DB_USER", "").strip(),
        "password": os.getenv("DB_PASS", ""),
    }
    if not all(settings.values()):
        raise ProductOptionsError(
            "Oracle product option credentials are not fully configured"
        )
    try:
        return oracledb.connect(**settings)
    except Exception as exc:
        raise ProductOptionsError("Oracle product options database is unavailable") from exc


def _description(value: Any, fallback: str) -> str:
    return value.strip() if isinstance(value, str) and value.strip() else fallback


def _fetch_rows(
    source: dict[str, Any],
    table_key: str,
    columns: str,
    where: str,
    order_by: str,
    parameters: dict[str, int] | None = None,
) -> list[tuple]:
    table = _qualified_table(source, table_key)
    sql = f"SELECT {columns} FROM {table} WHERE {where} ORDER BY {order_by}"
    connection = _connect()
    try:
        cursor = connection.cursor()
        try:
            if parameters is None:
                cursor.execute(sql)
            else:
                cursor.execute(sql, parameters)
            return cursor.fetchall()
        finally:
            cursor.close()
    except Exception as exc:
        raise ProductOptionsError("Could not read Oracle product options") from exc
    finally:
        connection.close()


def fetch_oracle_consoles(source: dict[str, Any]) -> list[dict[str, Any]]:
    """Load console options using the configured Oracle table adapter."""
    adapter = source.get("adapter")
    if adapter == "pio_utilities":
        rows = _fetch_rows(
            source,
            "console_table",
            "CONSOLE_CODE, UTILITIY_CODE, UTILITY_ENGLISH_NAME, UTILITY_NATIVE_NAME",
            "CONSOLE_CODE IS NOT NULL AND UTILITIY_CODE IS NOT NULL",
            "CONSOLE_CODE, UTILITIY_CODE",
        )
        return _composite_consoles(rows, source["console_code_multiplier"])
    if adapter == "pio_console":
        rows = _fetch_rows(
            source,
            "console_table",
            "ID, DESC_ENG, DESC_NAT",
            "ID IS NOT NULL",
            "ID",
        )
        return _direct_consoles(rows)
    raise ProductOptionsError(f"unsupported Oracle product option adapter: {adapter!r}")


def _composite_consoles(
    rows: list[tuple], multiplier: int
) -> list[dict[str, Any]]:
    """Map PIO_UTILITIES rows to encoded console options."""

    consoles: list[dict[str, Any]] = []
    seen: set[int] = set()
    for row in rows:
        console_code = _positive_integer(row[0], "CONSOLE_CODE")
        utility_code = _positive_integer(row[1], "UTILITIY_CODE")
        encoded_id = encode_console_id(console_code, utility_code, multiplier)
        if encoded_id in seen:
            raise ProductOptionsError(f"duplicate encoded console id: {encoded_id}")
        seen.add(encoded_id)
        fallback = f"Console {console_code}:{utility_code}"
        consoles.append(
            {
                "id": encoded_id,
                "console_code": console_code,
                "utility_code": utility_code,
                "desc_eng": _description(row[2], fallback),
                "desc_nat": _description(row[3], fallback),
            }
        )
    return consoles


def _direct_consoles(rows: list[tuple]) -> list[dict[str, Any]]:
    """Map PIO_CONSOLE rows to direct-ID console options."""
    consoles: list[dict[str, Any]] = []
    seen: set[int] = set()
    for row in rows:
        console_id = _positive_integer(row[0], "ID")
        if console_id in seen:
            raise ProductOptionsError(f"duplicate console id: {console_id}")
        seen.add(console_id)
        fallback = f"Console {console_id}"
        consoles.append(
            {
                "id": console_id,
                "desc_eng": _description(row[1], fallback),
                "desc_nat": _description(row[2], fallback),
            }
        )
    return consoles


def fetch_oracle_subconsoles(
    source: dict[str, Any], encoded_console_id: int
) -> list[dict[str, Any]]:
    """Load sub-console options using the configured Oracle table adapter."""
    adapter = source.get("adapter")
    if adapter == "pio_utilities":
        multiplier = source["console_code_multiplier"]
        console_code, utility_code = decode_console_id(
            encoded_console_id, multiplier
        )
        rows = _fetch_rows(
            source,
            "subconsole_table",
            "SUB_UTILITIY_CODE, SUB_UTILITY_ENGLISH_NAME, SUB_UTILITY_NATIVE_NAME",
            "CONSOLE_CODE = :console_code AND UTILITIY_CODE = :utility_code "
            "AND SUB_UTILITIY_CODE IS NOT NULL",
            "SUB_UTILITIY_CODE",
            {"console_code": console_code, "utility_code": utility_code},
        )
        return _composite_subconsoles(
            rows, encoded_console_id, console_code, utility_code
        )
    if adapter == "pio_console":
        console_id = _positive_integer(encoded_console_id, "console id")
        rows = _fetch_rows(
            source,
            "subconsole_table",
            "ID, CONSOLE_ID, DESC_ENG, DESC_NAT",
            "CONSOLE_ID = :console_id AND ID IS NOT NULL",
            "ID",
            {"console_id": console_id},
        )
        return _direct_subconsoles(rows, console_id)
    raise ProductOptionsError(f"unsupported Oracle product option adapter: {adapter!r}")


def _composite_subconsoles(
    rows: list[tuple],
    encoded_console_id: int,
    console_code: int,
    utility_code: int,
) -> list[dict[str, Any]]:
    """Map PIO_SUB_UTILITIES rows to sub-console options."""

    subconsoles: list[dict[str, Any]] = []
    seen: set[int] = set()
    for row in rows:
        subconsole_id = _positive_integer(row[0], "SUB_UTILITIY_CODE")
        if subconsole_id in seen:
            raise ProductOptionsError(
                f"duplicate sub-console id {subconsole_id} for console {encoded_console_id}"
            )
        seen.add(subconsole_id)
        fallback = f"Sub-console {subconsole_id}"
        subconsoles.append(
            {
                "id": subconsole_id,
                "console_id": encoded_console_id,
                "console_code": console_code,
                "utility_code": utility_code,
                "desc_eng": _description(row[1], fallback),
                "desc_nat": _description(row[2], fallback),
            }
        )
    return subconsoles


def _direct_subconsoles(
    rows: list[tuple], console_id: int
) -> list[dict[str, Any]]:
    """Map PIO_SUB_CONSOLE rows to direct-ID sub-console options."""
    subconsoles: list[dict[str, Any]] = []
    seen: set[int] = set()
    for row in rows:
        subconsole_id = _positive_integer(row[0], "ID")
        owner = _positive_integer(row[1], "CONSOLE_ID")
        if owner != console_id:
            raise ProductOptionsError(
                f"sub-console {subconsole_id} belongs to console {owner}, not {console_id}"
            )
        if subconsole_id in seen:
            raise ProductOptionsError(
                f"duplicate sub-console id {subconsole_id} for console {console_id}"
            )
        seen.add(subconsole_id)
        fallback = f"Sub-console {subconsole_id}"
        subconsoles.append(
            {
                "id": subconsole_id,
                "console_id": console_id,
                "desc_eng": _description(row[2], fallback),
                "desc_nat": _description(row[3], fallback),
            }
        )
    return subconsoles
