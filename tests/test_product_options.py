from decimal import Decimal

import pytest

import src.db.product_options as product_options
from src.db.product_options import (
    ProductOptionsError,
    decode_console_id,
    encode_console_id,
    fetch_oracle_consoles,
    fetch_oracle_subconsoles,
)


SOURCE = {
    "type": "oracle",
    "adapter": "pio_utilities",
    "schema": "BI_DWH",
    "console_table": "PIO_UTILITIES",
    "subconsole_table": "PIO_SUB_UTILITIES",
    "console_code_multiplier": 1000,
}
DIRECT_SOURCE = {
    "type": "oracle",
    "adapter": "pio_console",
    "schema": "UNI_REPOS",
    "console_table": "PIO_CONSOLE",
    "subconsole_table": "PIO_SUB_CONSOLE",
}


class FakeCursor:
    def __init__(self, console_rows, subconsole_rows):
        self.console_rows = console_rows
        self.subconsole_rows = subconsole_rows
        self.sql = ""
        self.parameters = None
        self.closed = False

    def execute(self, sql, parameters=None):
        self.sql = sql
        self.parameters = parameters

    def fetchall(self):
        if "PIO_SUB_" in self.sql:
            return self.subconsole_rows
        return self.console_rows

    def close(self):
        self.closed = True


class FakeConnection:
    def __init__(self, console_rows=(), subconsole_rows=()):
        self.cursor_instance = FakeCursor(console_rows, subconsole_rows)
        self.closed = False

    def cursor(self):
        return self.cursor_instance

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def database_environment(monkeypatch):
    monkeypatch.setenv("DB_DSN", "db.example/service")
    monkeypatch.setenv("DB_USER", "reader")
    monkeypatch.setenv("DB_PASS", "secret")


def test_composite_console_encoding_is_reversible_and_collision_safe():
    assert encode_console_id(2, 2, 1000) == 2002
    assert encode_console_id(Decimal("6"), Decimal("1"), 1000) == 6001
    assert decode_console_id(2002, 1000) == (2, 2)
    with pytest.raises(ProductOptionsError, match="less than"):
        encode_console_id(2, 1000, 1000)
    with pytest.raises(ProductOptionsError, match="valid encoded"):
        decode_console_id(2000, 1000)


def test_fetches_consoles_and_normalizes_descriptions(monkeypatch):
    connection = FakeConnection(
        console_rows=[
            (1, 2, "ETL Management Center", "ETL"),
            (2, 2, "Engines Utilities", None),
        ]
    )
    monkeypatch.setattr(product_options.oracledb, "connect", lambda **_kwargs: connection)

    consoles = fetch_oracle_consoles(SOURCE)

    assert [item["id"] for item in consoles] == [1002, 2002]
    assert consoles[1]["console_code"] == 2
    assert consoles[1]["utility_code"] == 2
    assert consoles[1]["desc_nat"] == "Console 2:2"
    assert "FROM BI_DWH.PIO_UTILITIES" in connection.cursor_instance.sql
    assert connection.cursor_instance.parameters is None
    assert connection.cursor_instance.closed is True
    assert connection.closed is True


def test_fetches_subconsoles_with_both_composite_keys_bound(monkeypatch):
    connection = FakeConnection(
        subconsole_rows=[(32, "Risk Appetite", "Risk Appetite")]
    )
    monkeypatch.setattr(product_options.oracledb, "connect", lambda **_kwargs: connection)

    subconsoles = fetch_oracle_subconsoles(SOURCE, 2002)

    assert subconsoles == [
        {
            "id": 32,
            "console_id": 2002,
            "console_code": 2,
            "utility_code": 2,
            "desc_eng": "Risk Appetite",
            "desc_nat": "Risk Appetite",
        }
    ]
    assert connection.cursor_instance.parameters == {
        "console_code": 2,
        "utility_code": 2,
    }
    assert "FROM BI_DWH.PIO_SUB_UTILITIES" in connection.cursor_instance.sql


def test_fetches_direct_bpm_console_and_subconsole_ids(monkeypatch):
    console_connection = FakeConnection(
        console_rows=[
            (1, "Collection Suite", "Collection Suite"),
            (6, "Cheques Management", "Cheques Management"),
        ]
    )
    subconsole_connection = FakeConnection(
        subconsole_rows=[(3, 1, "Remedial", "Remedial")]
    )
    connections = iter((console_connection, subconsole_connection))
    monkeypatch.setattr(
        product_options.oracledb, "connect", lambda **_kwargs: next(connections)
    )

    consoles = fetch_oracle_consoles(DIRECT_SOURCE)
    subconsoles = fetch_oracle_subconsoles(DIRECT_SOURCE, 1)

    assert consoles == [
        {"id": 1, "desc_eng": "Collection Suite", "desc_nat": "Collection Suite"},
        {
            "id": 6,
            "desc_eng": "Cheques Management",
            "desc_nat": "Cheques Management",
        },
    ]
    assert subconsoles == [
        {
            "id": 3,
            "console_id": 1,
            "desc_eng": "Remedial",
            "desc_nat": "Remedial",
        }
    ]
    assert "FROM UNI_REPOS.PIO_CONSOLE" in console_connection.cursor_instance.sql
    assert subconsole_connection.cursor_instance.parameters == {"console_id": 1}
    assert "FROM UNI_REPOS.PIO_SUB_CONSOLE" in subconsole_connection.cursor_instance.sql


def test_direct_adapter_rejects_mismatched_subconsole_owner(monkeypatch):
    connection = FakeConnection(
        subconsole_rows=[(4, 2, "Legal", "Legal")]
    )
    monkeypatch.setattr(product_options.oracledb, "connect", lambda **_kwargs: connection)

    with pytest.raises(ProductOptionsError, match="belongs to console 2"):
        fetch_oracle_subconsoles(DIRECT_SOURCE, 1)


def test_missing_credentials_and_connection_failures_are_sanitized(monkeypatch):
    monkeypatch.delenv("DB_DSN")
    with pytest.raises(ProductOptionsError, match="not fully configured"):
        fetch_oracle_consoles(SOURCE)

    monkeypatch.setenv("DB_DSN", "db.example/service")

    def unavailable(**_kwargs):
        raise RuntimeError("password and host details")

    monkeypatch.setattr(product_options.oracledb, "connect", unavailable)
    with pytest.raises(ProductOptionsError, match="database is unavailable") as error:
        fetch_oracle_consoles(SOURCE)
    assert "password and host" not in str(error.value)
