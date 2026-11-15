from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from streamlit.testing.v1 import AppTest


def test_pio_controls_status_default_and_format_switching():
    def response(url, **_kwargs):
        if "/options/product" in url:
            data = {"products": [{"id": "BPM", "name": "BPM", "enabled": True}]}
        elif "/options/console/" in url:
            data = {"consoles": [{"id": 6, "desc_eng": "Example"}]}
        else:
            data = {"subconsoles": []}
        return SimpleNamespace(status_code=200, json=lambda: data, raise_for_status=lambda: None)

    def control(elements, label):
        return next(element for element in elements if element.label == label)

    with patch("requests.get", side_effect=response):
        app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "interface_gui.py"))
        app.run()
        assert not app.exception
        control(app.selectbox, "Result package format").select("PIO intent package").run()
        assert not app.exception
        assert control(app.selectbox, "Intent status").value == "ACTIVE"
        assert control(app.selectbox, "Package database").value == "oracle"
        assert control(app.number_input, "Country code (required)").value is None
        assert control(app.number_input, "Institution code (required)").value is None
        assert not any(element.label == "Image format in result package" for element in app.selectbox)
        control(app.selectbox, "Intent status").select("DRAFT").run()
        assert control(app.selectbox, "Intent status").value == "DRAFT"
        control(app.selectbox, "Package database").select("sql_server").run()
        assert not app.exception
        control(app.selectbox, "Result package format").select("Existing v2 results").run()
        assert not app.exception
        assert control(app.selectbox, "Image format in result package").value == "Asset files (recommended)"
