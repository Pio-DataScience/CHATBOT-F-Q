import json

import pytest

from src.products import (
    ProductConfigError,
    ProductDisabledError,
    ProductNotFoundError,
    ProductSelectionError,
    get_product,
    list_products,
    load_product_config,
    validate_selection,
)


def test_bankbi_hierarchy_matches_configured_ownership():
    bankbi = get_product("BANKBI")

    assert bankbi["enabled"] is True
    assert [console["id"] for console in bankbi["consoles"]] == list(range(1, 9))
    assert {
        console["id"]: [subconsole["id"] for subconsole in console["subconsoles"]]
        for console in bankbi["consoles"]
    } == {
        1: [1, 2, 3],
        2: [4],
        3: [6, 9],
        4: [7],
        5: [8, 700],
        6: [],
        7: [10, 11],
        8: [12],
    }


def test_bpm_is_visible_but_disabled():
    products = {product["id"]: product for product in list_products()}

    assert products["BPM"]["enabled"] is False
    assert products["BPM"]["disabled_reason"]
    assert get_product("BPM")["consoles"] == []
    with pytest.raises(ProductDisabledError, match="not available"):
        validate_selection("BPM", 1, 1)


def test_selection_rejects_unknown_product_and_wrong_relationships():
    with pytest.raises(ProductNotFoundError, match="unknown product"):
        validate_selection("OTHER", 1, 1)
    with pytest.raises(ProductSelectionError, match="console 99"):
        validate_selection("BANKBI", 99, 1)
    with pytest.raises(ProductSelectionError, match="subconsole 4"):
        validate_selection("BANKBI", 1, 4)

    assert validate_selection("BANKBI", 1, 2)["subconsole"]["console_id"] == 1
    assert validate_selection("BANKBI", 6, 0)["subconsole"] is None


@pytest.mark.parametrize(
    "mutation",
    [
        lambda config: config["products"].append(dict(config["products"][0])),
        lambda config: config["products"][0].update(id="OTHER"),
        lambda config: config["products"][0]["consoles"][1]["subconsoles"][0].update(
            console_id=1
        ),
        lambda config: config["products"][0]["consoles"][1]["subconsoles"].append(
            dict(config["products"][0]["consoles"][0]["subconsoles"][0])
        ),
        lambda config: config["products"][0]["consoles"][0].update(id="1"),
    ],
)
def test_invalid_configuration_fails_closed(tmp_path, mutation):
    config = load_product_config()
    mutation(config)
    path = tmp_path / "products.json"
    path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(ProductConfigError):
        load_product_config(path)
