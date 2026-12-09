from pathlib import Path
import hashlib
import json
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


def test_document_names_require_explicit_approval_and_reset_when_upload_changes():
    def get(url, **_kwargs):
        if "/options/product" in url:
            data = {"products": [{"id": "BPM", "name": "BPM", "enabled": True}]}
        elif "/options/console/" in url:
            data = {"consoles": [{"id": 6, "desc_eng": "Example"}]}
        elif "/translation/status" in url:
            data = {"directions": {"en-ar": {"ready": True}}}
        else:
            data = {"subconsoles": []}
        return SimpleNamespace(status_code=200, json=lambda: data, raise_for_status=lambda: None)

    upload = [SimpleNamespace(name="first.docx", size=4, getvalue=lambda: b"first document")]
    posts = []

    def post(url, **kwargs):
        posts.append((url, kwargs))
        if url.endswith("/translation/terms"):
            data = {"document_sha256": hashlib.sha256(upload[0].getvalue()).hexdigest(), "candidates": [
                {"text": "FutureDesk Collections®", "reason": "Trademark", "context": "Use FutureDesk Collections®", "occurrences": 2},
            ]}
        else:
            data = {"job_id": "test", "publication_status": "pending"}
        return SimpleNamespace(json=lambda: data, raise_for_status=lambda: None)

    def control(elements, label):
        return next(element for element in elements if element.label == label)

    with patch("requests.get", side_effect=get), patch("requests.post", side_effect=post), patch.object(st, "file_uploader", side_effect=lambda *a, **k: upload[0]):
        app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "interface_gui.py"), default_timeout=15).run()
        control(app.selectbox, "Result package format").select("PIO intent package").run()
        control(app.selectbox, "Document/source language").select("English").run()
        control(app.selectbox, "Requested output languages").select("English + Arabic").run()
        control(app.text_input, "Created by (required)").set_value("Author")
        control(app.text_input, "Bank-map code (required)").set_value("CAP")
        control(app.number_input, "Country code (required)").set_value(400)
        control(app.number_input, "Institution code (required)").set_value(1)
        app.run()
        control(app.button, "Suggest names from this document").click().run()
        assert not app.exception
        assert control(app.multiselect, "Names to keep unchanged").value == []
        assert posts[-1][1]["data"]["use_ai"] is False
        control(app.multiselect, "Names to keep unchanged").select("FutureDesk Collections®").run()
        label = "I reviewed these names and approve keeping them unchanged for this document only"
        assert control(app.checkbox, label).value is False
        control(app.button, "Compile Document").click().run()
        assert "Review and approve" in app.error[0].value
        assert not any(url.endswith("/compile") for url, _ in posts)
        control(app.checkbox, label).check().run()
        control(app.button, "Compile Document").click().run()
        assert not app.exception
        params = posts[-1][1]["data"]
        assert json.loads(params["preserve_terms"]) == ["FutureDesk Collections®"]
        assert params["terminology_document_sha256"] == hashlib.sha256(b"first document").hexdigest()
        control(app.text_area, "Additional names to keep unchanged (one per line)").set_value("NewFlow").run()
        assert control(app.checkbox, label).value is False
        upload[0] = SimpleNamespace(name="second.docx", size=5, getvalue=lambda: b"different document")
        app.run()
        assert not app.exception
        assert control(app.multiselect, "Names to keep unchanged").value == []
        assert control(app.text_area, "Additional names to keep unchanged (one per line)").value == ""
        assert not any(element.label == label for element in app.checkbox)


def test_hybrid_upload_review_and_compile_send_both_files_and_explicit_mapping():
    def get(url, **kwargs):
        if '/options/product' in url:
            data = {'products': [{'id': 'BPM', 'name': 'BPM', 'enabled': True}]}
        elif '/options/console/' in url:
            data = {'consoles': [{'id': 6, 'desc_eng': 'Example'}]}
        else:
            data = {'subconsoles': []}
        return SimpleNamespace(status_code=200, json=lambda: data, raise_for_status=lambda: None)
    en = SimpleNamespace(name='english.docx', size=4, getvalue=lambda: b'english')
    ar = SimpleNamespace(name='arabic.docx', size=4, getvalue=lambda: b'arabic')
    hashes = {'2': hashlib.sha256(en.getvalue()).hexdigest(), '1': hashlib.sha256(ar.getvalue()).hexdigest()}
    preview = {'document_hashes': hashes, 'matches': [{'english_id': '2:p000001', 'arabic_id': '1:p000001', 'method': 'source_label_and_context'}], 'proposals': [], 'documents': [
        {'lang': 2, 'sections': [{'id': '2:p000001', 'number': '1', 'heading': 'Account Overview'}]},
        {'lang': 1, 'sections': [{'id': '1:p000001', 'number': '1', 'heading': 'حساب Account Overview'}]},
    ]}
    calls = []
    def post(url, **kwargs):
        calls.append((url, kwargs))
        data = preview if url.endswith('/hybrid/preview') else {'job_id': 'test', 'publication_status': 'pending'}
        return SimpleNamespace(json=lambda: data, raise_for_status=lambda: None)
    def uploader(label, **kwargs):
        return en if label.startswith('English original') else ar if label.startswith('Arabic original') else None
    def control(elements, label):
        return next(e for e in elements if e.label == label)
    with patch('requests.get', side_effect=get), patch('requests.post', side_effect=post), patch.object(st, 'file_uploader', side_effect=uploader):
        app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / 'interface_gui.py'), default_timeout=30).run()
        control(app.selectbox, 'Document processing mode').select('Hybrid bilingual sources').run()
        assert not app.exception
        assert control(app.selectbox, 'Result package format').value == 'PIO intent package'
        assert not any(e.label == 'Document/source language' for e in app.selectbox)
        control(app.text_input, 'Created by (required)').set_value('Author')
        control(app.text_input, 'Bank-map code (required)').set_value('CAP')
        control(app.number_input, 'Country code (required)').set_value(400)
        control(app.number_input, 'Institution code (required)').set_value(1)
        app.run()
        control(app.button, 'Preview source alignment').click().run()
        assert not app.exception
        label = 'I approve these topic matches; unmatched sections will be translated'
        assert control(app.checkbox, label).value is False
        control(app.button, 'Compile Document').click().run()
        assert 'Approve the reviewed' in app.error[0].value
        control(app.checkbox, label).check().run()
        control(app.button, 'Compile Document').click().run()
        assert not app.exception
        params = calls[-1][1]['data']
        assert params['processing_mode'] == 'hybrid'
        assert json.loads(params['hybrid_document_hashes']) == hashes
        assert len(json.loads(params['alignment_review'])['matches']) == 1
        assert set(calls[-1][1]['files']) == {'english_file', 'arabic_file'}
        assert params['translation_fallback'] == 'lmstudio'
        control(app.button, 'Set or remove topic match').click().run()
        assert not app.exception
        assert control(app.checkbox, label).value is False
        control(app.checkbox, label).check().run()
        control(app.button, 'Compile Document').click().run()
        assert json.loads(calls[-1][1]['data']['alignment_review'])['matches'] == []
