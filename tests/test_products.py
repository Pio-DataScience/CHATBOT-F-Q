import json

import pytest

import src.products as products_module
from src.db.product_options import ProductOptionsError
from src.products import (
    ProductConfigError,
    ProductDataSourceError,
    ProductNotFoundError,
    ProductSelectionError,
    get_consoles,
    get_product,
    get_subconsoles,
    list_products,
    load_product_config,
    validate_selection,
)


CONSOLES = [
    {
        "id": 1002,
        "console_code": 1,
        "utility_code": 2,
        "desc_eng": "ETL Management Center",
        "desc_nat": "ETL",
    },
    {
        "id": 2002,
        "console_code": 2,
        "utility_code": 2,
        "desc_eng": "Engines Utilities",
        "desc_nat": "Engines",
    },
]
SUBCONSOLES = {
    1002: [
        {
            "id": 3,
            "console_id": 1002,
            "console_code": 1,
            "utility_code": 2,
            "desc_eng": "Scheduling",
            "desc_nat": "Scheduling",
        }
    ],
    2002: [
        {
            "id": 32,
            "console_id": 2002,
            "console_code": 2,
            "utility_code": 2,
            "desc_eng": "Risk Appetite",
            "desc_nat": "Risk Appetite",
        }
    ],
}
BPM_CONSOLES = [
    {"id": 1, "desc_eng": "Collection Suite", "desc_nat": "Collection Suite"},
    {"id": 6, "desc_eng": "Cheques Management", "desc_nat": "Cheques Management"},
]
BPM_SUBCONSOLES = {
    1: [
        {
            "id": 3,
            "console_id": 1,
            "desc_eng": "Remedial",
            "desc_nat": "Remedial",
        }
    ],
    6: [],
}


@pytest.fixture(autouse=True)
def oracle_options(monkeypatch):
    monkeypatch.setattr(
        products_module,
        "fetch_oracle_consoles",
        lambda source: [
            dict(item)
            for item in (
                CONSOLES
                if source["adapter"] == "pio_utilities"
                else BPM_CONSOLES
            )
        ],
    )
    monkeypatch.setattr(
        products_module,
        "fetch_oracle_subconsoles",
        lambda source, console_id: [
            dict(item)
            for item in (
                SUBCONSOLES
                if source["adapter"] == "pio_utilities"
                else BPM_SUBCONSOLES
            ).get(console_id, [])
        ],
    )


def test_bankbi_loads_database_backed_composite_hierarchy():
    bankbi = get_product("BANKBI")

    assert bankbi["enabled"] is True
    assert bankbi["options_source"] == {
        "type": "oracle",
        "adapter": "pio_utilities",
        "schema": "BI_DWH",
        "console_table": "PIO_UTILITIES",
        "subconsole_table": "PIO_SUB_UTILITIES",
        "console_code_multiplier": 1000,
    }
    assert bankbi["consoles"] == []
    assert [console["id"] for console in get_consoles("BANKBI")] == [1002, 2002]
    assert get_subconsoles("BANKBI", 2002)[0]["id"] == 32
    selection = validate_selection("BANKBI", 2002, 32)
    assert selection["console"]["console_code"] == 2
    assert selection["console"]["utility_code"] == 2
    assert selection["subconsole"]["console_id"] == 2002


def test_bpm_is_enabled_with_direct_database_ids_and_optional_subconsole():
    summaries = {product["id"]: product for product in list_products()}

    assert summaries["BANKBI"]["options_source"] == "oracle"
    assert summaries["BPM"]["options_source"] == "oracle"
    assert summaries["BPM"]["enabled"] is True
    assert summaries["BPM"]["disabled_reason"] is None
    assert get_product("BPM")["consoles"] == []
    assert [item["id"] for item in get_consoles("BPM")] == [1, 6]
    assert validate_selection("BPM", 1, 3)["subconsole"]["id"] == 3
    assert validate_selection("BPM", 6, 0)["subconsole"] is None
    with pytest.raises(ProductSelectionError, match="subconsole 0"):
        validate_selection("BPM", 1, 0)


def test_selection_rejects_unknown_console_and_wrong_relationships():
    with pytest.raises(ProductNotFoundError, match="unknown product"):
        validate_selection("OTHER", 2002, 32)
    with pytest.raises(ProductSelectionError, match="console 9999"):
        validate_selection("BANKBI", 9999, 32)
    with pytest.raises(ProductSelectionError, match="subconsole 3"):
        validate_selection("BANKBI", 2002, 3)


def test_database_errors_are_exposed_as_product_source_errors(monkeypatch):
    def unavailable(_source):
        raise ProductOptionsError("connection failed")

    monkeypatch.setattr(products_module, "fetch_oracle_consoles", unavailable)
    with pytest.raises(ProductDataSourceError, match="BANKBI console options"):
        get_consoles("BANKBI")

    monkeypatch.setattr(products_module, "fetch_oracle_consoles", lambda _source: [])
    with pytest.raises(ProductDataSourceError, match="no database console options"):
        get_consoles("BANKBI")


@pytest.mark.parametrize(
    "mutation",
    [
        lambda config: config["products"].append(dict(config["products"][0])),
        lambda config: config["products"][0].update(id="OTHER"),
        lambda config: config["products"][0].update(options_source={"type": "other"}),
        lambda config: config["products"][0]["options_source"].update(
            adapter="other"
        ),
        lambda config: config["products"][0]["options_source"].update(
            schema="BI_DWH;DELETE"
        ),
        lambda config: config["products"][0]["options_source"].update(
            console_code_multiplier=1
        ),
        lambda config: config["products"][0]["consoles"].append(
            {
                "id": 1,
                "desc_eng": "Invalid",
                "desc_nat": "Invalid",
                "subconsoles": [],
            }
        ),
        lambda config: config.update(version=2),
    ],
)
def test_invalid_configuration_fails_closed(tmp_path, mutation):
    config = load_product_config()
    mutation(config)
    path = tmp_path / "products.json"
    path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(ProductConfigError):
        load_product_config(path)
