from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import streamlit as st
from streamlit.testing.v1 import AppTest


def test_pio_controls_status_default_and_format_switching():
    def response(url, **_kwargs):
        if "/options/product" in url:
            data = {"products": [{"id": "BPM", "name": "BPM", "enabled": True}]}
        elif "/options/console/" in url:
            data = {"consoles": [{"id": 6, "desc_eng": "Example"}]}
        else:
            data = {"subconsoles": []}
        if "/translation/status" in url:
            data = {"directions": {"en-ar": {"ready": True}, "ar-en": {"ready": True}}}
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
        control(app.selectbox, "Requested output languages").select("English + Arabic").run()
        assert control(app.button, "Compile Document").disabled
        control(app.selectbox, "Document/source language").select("English").run()
        assert not control(app.button, "Compile Document").disabled
        control(app.button, "Compile Document").click().run()
        assert "Please upload a DOCX file first" in app.error[0].value
        control(app.selectbox, "Intent status").select("DRAFT").run()
        assert control(app.selectbox, "Intent status").value == "DRAFT"
        control(app.selectbox, "Package database").select("sql_server").run()
        assert not app.exception
        control(app.selectbox, "Result package format").select("Existing v2 results").run()
        assert not app.exception
        assert control(app.selectbox, "Image format in result package").value == "Asset files (recommended)"
        assert not any(element.label == "Requested output languages" for element in app.selectbox)


def test_gui_sends_explicit_output_languages_and_fallback_choice():
    def response(url, **kwargs):
        if "/options/product" in url:
            data = {"products": [{"id": "BPM", "name": "BPM", "enabled": True}]}
        elif "/options/console/" in url:
            data = {"consoles": [{"id": 6, "desc_eng": "Example"}]}
        elif "/translation/status" in url:
            data = {"directions": {"en-ar": {"ready": True}, "ar-en": {"ready": True}}}
        else:
            data = {"subconsoles": []}
        return SimpleNamespace(status_code=200, json=lambda: data, raise_for_status=lambda: None)

    def control(elements, label):
        return next(element for element in elements if element.label == label)

    upload = SimpleNamespace(name="manual.docx", size=4, getvalue=lambda: b"PKxx")
    published = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"job_id": "test", "publication_status": "pending"})
    with patch("requests.get", side_effect=response), patch("requests.post", return_value=published) as post, patch.object(st, "file_uploader", return_value=upload):
        app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "interface_gui.py"))
        app.run()
        control(app.selectbox, "Result package format").select("PIO intent package").run()
        control(app.selectbox, "Document/source language").select("English").run()
        control(app.selectbox, "Requested output languages").select("English + Arabic").run()
        control(app.text_input, "Created by (required)").set_value("Author")
        control(app.text_input, "Bank-map code (required)").set_value("CAP")
        control(app.number_input, "Country code (required)").set_value(400)
        control(app.number_input, "Institution code (required)").set_value(1)
        app.run()
        control(app.button, "Compile Document").click().run()
        assert not app.exception
        assert post.call_args.kwargs["data"]["translate"] is True
        assert post.call_args.kwargs["data"]["output_format"] == "pio"
        assert post.call_args.kwargs["data"]["translation_fallback"] == "lmstudio"
        control(app.checkbox, "Use local AI fallback for untranslated content").uncheck().run()
        control(app.button, "Compile Document").click().run()
        assert post.call_args.kwargs["data"]["translation_fallback"] == "none"
        control(app.selectbox, "Requested output languages").select("Source language only").run()
        control(app.button, "Compile Document").click().run()
        assert not app.exception
        assert post.call_args.kwargs["data"]["translate"] is False
