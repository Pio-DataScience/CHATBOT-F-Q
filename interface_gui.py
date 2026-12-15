"""Streamlit GUI for FAQ document compilation and publication."""

import os
import hashlib
import json

import requests
import streamlit as st


API_BASE_URL = os.getenv("API_BASE_URL", "http://localhost:8000")


def load_product_options():
    """Load product options from the API."""
    try:
        response = requests.get(f"{API_BASE_URL}/options/product", timeout=10)
        response.raise_for_status()
        return response.json().get("products", [])
    except requests.exceptions.RequestException as exc:
        st.error(f"Failed to load product options: {exc}")
        return []


def load_console_options(product):
    """Load console options for a product from the API."""
    try:
        response = requests.get(
            f"{API_BASE_URL}/options/console/{product}", timeout=10
        )
        response.raise_for_status()
        return response.json().get("consoles", [])
    except requests.exceptions.RequestException as exc:
        st.error(f"Failed to load console options: {exc}")
        return []


def load_subconsole_options(product, console_id):
    """Load subconsole options for a console from the API."""
    try:
        response = requests.get(
            f"{API_BASE_URL}/options/subconsole/{product}/{console_id}", timeout=10
        )
        response.raise_for_status()
        return response.json().get("subconsoles", [])
    except requests.exceptions.RequestException as exc:
        st.error(f"Failed to load subconsole options: {exc}")
        return []


def compile_document(file, params, *, english_file=None, arabic_file=None):
    """Send a document and compilation parameters to the API."""
    try:
        files = {
            "file": (
                file.name,
                file.getvalue(),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        } if params.get("processing_mode") != "hybrid" else {
            key: (upload.name, upload.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
            for key, upload in (("english_file", english_file), ("arabic_file", arabic_file)) if upload is not None
        }
        response = requests.post(
            f"{API_BASE_URL}/compile",
            files=files,
            data=params,
            timeout=3600,
        )
        response.raise_for_status()
        return response.json()
    except requests.exceptions.Timeout:
        st.error("Request timed out after one hour")
    except requests.exceptions.RequestException as exc:
        st.error(f"Compilation failed: {exc}")
        if exc.response is not None:
            try:
                payload = exc.response.json()
                report = payload.get("processing_report")
                if report:
                    st.session_state["last_processing_report"] = report
                    st.error(f"Details: {payload.get('detail', 'Hybrid processing failed; see the section report below.')}")
                else:
                    st.error(f"Details: {exc.response.text}")
            except (ValueError, AttributeError):
                st.error(f"Details: {exc.response.text}")
    return None


def analyze_document_names(file, *, use_ai, lm_base, lm_model):
    try:
        response = requests.post(
            f"{API_BASE_URL}/translation/terms",
            files={"file": (file.name, file.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            data={"use_ai": use_ai, "lm_base": lm_base, "lm_model": lm_model}, timeout=180,
        )
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError) as exc:
        st.error("Could not analyze document names. You can enter names manually or retry.")
        if isinstance(exc, requests.RequestException) and exc.response is not None:
            st.error(f"Details: {exc.response.text}")
        return None


def reset_name_review():
    st.session_state["names_reviewed"] = False


def preview_hybrid_documents(english, arabic, use_ai, lm_base, lm_model):
    try:
        response = requests.post(
            f"{API_BASE_URL}/hybrid/preview",
            files={key: (file.name, file.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
                   for key, file in (("english_file", english), ("arabic_file", arabic)) if file is not None},
            data={"use_ai": use_ai, "lm_base": lm_base, "lm_model": lm_model}, timeout=600,
        )
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError) as exc:
        st.error("Could not prepare the source alignment preview.")
        if isinstance(exc, requests.RequestException) and exc.response is not None:
            st.error(exc.response.text)
        return None


def show_processing_report(report):
    from src.results.report import answer_label
    st.subheader("Section source and translation report")
    st.write(report.get("summary", {"status": report.get("status")}))
    terms = report.get("terminology", {}).get("source_grounded", {})
    if terms.get("terms"):
        with st.expander("Source-grounded terms retained in translations"):
            st.caption("These are bounded identifiers/labels evidenced in the originals, not a blanket exemption for English prose.")
            st.dataframe(terms["terms"], hide_index=True)
    for warning in terms.get("warnings", []):
        st.warning(warning)
    if report.get("status") != "complete":
        st.warning("No partial bilingual package was published. All source sections remain in this report. Fix/retry failed translations or question generation and compile again.")
    rows = []
    for section in report.get("sections", []):
        rows.append({
            "English topic": section.get("sources", {}).get("2", {}).get("heading", "—"),
            "Arabic topic": section.get("sources", {}).get("1", {}).get("heading", "—"),
            "Status": section.get("status"),
            "Arabic origin": answer_label(section.get("answers", {}).get("1", {}), 1),
            "English origin": answer_label(section.get("answers", {}).get("2", {}), 2),
            "Warnings": "; ".join(section.get("warnings", [])), "Errors": "; ".join(section.get("errors", [])),
            "Error types": ", ".join(dict.fromkeys(d.get("code", "") for d in section.get("diagnostics", []) if d.get("status") == "failed")),
        })
    st.dataframe(rows, hide_index=True)
    diagnostics = [{"intent_key": section["intent_key"], **detail} for section in report.get("sections", []) for detail in section.get("diagnostics", [])]
    if diagnostics:
        with st.expander("Processing attempts and recovery details"):
            st.json(diagnostics)
    st.download_button("Download processing report", json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8"),
                       file_name=f"{report.get('job_id', 'hybrid')}.processing.json", mime="application/json")


def main():
    st.set_page_config(
        page_title="FAQ Document Compiler", page_icon="📄", layout="wide"
    )
    st.title("FAQ Document Compilation System")
    st.markdown("---")

    try:
        health_response = requests.get(f"{API_BASE_URL}/health", timeout=30)
        if health_response.status_code != 200:
            st.error("The compiler API is not ready")
            return
        st.success("Compiler API is ready")
    except requests.exceptions.Timeout:
        st.error(f"API health check timed out. Is the API running at {API_BASE_URL}?")
        return
    except requests.exceptions.ConnectionError:
        st.error(f"Cannot connect to API at {API_BASE_URL}")
        return
    except requests.exceptions.RequestException as exc:
        st.error(f"API health check failed: {exc}")
        return

    mode_label = st.selectbox("Document processing mode", ["Single document (existing pipeline)", "Hybrid bilingual sources"])
    hybrid = mode_label == "Hybrid bilingual sources"
    col1, col2 = st.columns([1, 1])
    with col1:
        st.subheader("Document Metadata")
        products = load_product_options()
        if not products:
            st.error("No product options are available")
            return
        product_options = {
            (
                item["name"]
                if item["enabled"]
                else f"{item['name']} (Unavailable)"
            ): item
            for item in products
        }
        product_label = st.selectbox("Product", list(product_options), key="product")
        selected_product = product_options[product_label]
        product = selected_product["id"]
        product_enabled = selected_product["enabled"]
        console_id = None
        sub_console_id = None

        if not product_enabled:
            st.warning(
                selected_product.get("disabled_reason")
                or f"{selected_product['name']} is unavailable."
            )
        else:
            consoles = load_console_options(product)
            if not consoles:
                st.error("No console options are available for this product")
            else:
                console_options = {
                    (
                        f"{item['id']} ({item['console_code']}:{item['utility_code']}) - "
                        f"{item.get('desc_eng', 'N/A')}"
                        if item.get("console_code") is not None
                        else f"{item['id']} - {item.get('desc_eng', 'N/A')}"
                    ): item["id"]
                    for item in consoles
                }
                console_label = st.selectbox(
                    "Console", list(console_options), key=f"console_{product}"
                )
                console_id = console_options[console_label]

                subconsoles = load_subconsole_options(product, console_id)
                if len(subconsoles) == 1:
                    sub_console_id = subconsoles[0]["id"]
                    st.info(
                        f"Sub-console: {sub_console_id} - "
                        f"{subconsoles[0].get('desc_eng', 'N/A')}"
                    )
                elif subconsoles:
                    subconsole_options = {
                        f"{item['id']} - {item.get('desc_eng', 'N/A')}": item["id"]
                        for item in subconsoles
                    }
                    subconsole_label = st.selectbox(
                        "Sub-console",
                        list(subconsole_options),
                        key=f"subconsole_{product}_{console_id}",
                    )
                    sub_console_id = subconsole_options[subconsole_label]
                else:
                    st.info("No sub-consoles are available for this console")
                    sub_console_id = 0

        language = st.selectbox(
            "Document/source language", ["-- Select Language --", "English", "Arabic"]
        ) if not hybrid else "English"
        if language == "Arabic":
            lang, answers_to = 1, "AR"
        elif language == "English":
            lang, answers_to = 2, "OTH"
        else:
            lang, answers_to = None, None

    with col2:
        st.subheader("Output Format")
        try:
            config_response = requests.get(f"{API_BASE_URL}/translation/config", timeout=5)
            config_response.raise_for_status()
            translation_config = config_response.json()
            if not isinstance(translation_config, dict):
                translation_config = {}
        except (requests.RequestException, ValueError):
            translation_config = {}
        format_label = st.selectbox(
            "Result package format", ["PIO intent package"] if hybrid else ["Existing v2 results", "PIO intent package"]
        )
        output_format = "pio" if format_label == "PIO intent package" else "v2"
        package_fields = {}
        translate = False
        translation_fallback = "none"
        if output_format == "pio":
            st.caption("One intent per heading, with questions and an answer for the selected language.")
            if hybrid:
                st.info("Both languages: original answers for confirmed matches; the configured translation engine handles unmatched sections. Either original file may be omitted.")
            else:
                outputs = st.selectbox("Requested output languages", ["Source language only", "English + Arabic"])
                translate = outputs == "English + Arabic"
            if translate or hybrid:
                if translation_config.get("backend") == "translategemma":
                    st.info(f"Translation: TranslateGemma — {translation_config.get('model') or '(model not configured)'} at {translation_config.get('base_url', '')}. Argos: {translation_config.get('argos_mode', 'off')}.")
                    st.caption("Model availability and LM Studio template are verified on the test server; question generation uses the separate model below.")
                    if st.button("Check translation model availability"):
                        try:
                            check = requests.get(f"{API_BASE_URL}/translation/readiness", timeout=12)
                            check.raise_for_status()
                            state = check.json()
                            if state.get("ready"):
                                st.success("Configured model ID is available. The translation template still needs a test request.")
                            else:
                                st.warning(state.get("error") or "Configured model ID was not found on the translation server.")
                        except (requests.RequestException, ValueError):
                            st.warning("Translation readiness could not be checked.")
                else:
                    use_fallback = st.checkbox("Use local AI fallback for untranslated content", value=True)
                    translation_fallback = "lmstudio" if use_fallback else "none"
                    st.caption("Fallback uses the Model API URL and Model below. Only failed text segments are sent there. No cloud service is used unless you configure one.")
            package_database = st.selectbox("Package database", ["oracle", "sql_server"])
            st.caption(
                "Export metadata only; console lookups still use Oracle. "
                + ("Schema: UNI_REPOS" if package_database == "oracle" else 'Schema: empty ("")')
            )
            package_fields = {
                "package_database": package_database,
                "package_name": st.text_input("Package name (blank uses document filename)"),
                "package_version": st.text_input("Package version (blank uses compilation date)"),
                "created_by": st.text_input("Created by (required)"),
                "country_code": st.number_input("Country code (required)", min_value=0, value=None, step=1),
                "inst_code": st.number_input("Institution code (required)", min_value=0, value=None, step=1),
                "bank_map_code": st.text_input("Bank-map code (required)", max_chars=50),
                "intent_status": st.selectbox("Intent status", ["ACTIVE", "DRAFT", "INACTIVE"]),
            }
        st.subheader("Image Output")
        if output_format == "pio":
            image_mode = "assets"
            st.info("PIO uses binary image files with SHA-256 references, not inline Base64.")
        else:
            image_mode_label = st.selectbox(
                "Image format in result package",
                ["Asset files (recommended)", "Inline Base64"],
            )
            image_mode = "base64" if image_mode_label == "Inline Base64" else "assets"
        st.caption(
            "Asset files keep JSON smaller. Inline Base64 embeds every image "
            "inside the answer HTML."
        )

        st.subheader("Question Generation Settings")
        gen_questions = st.checkbox("Generate alternative questions with AI", value=True)
        col_q1, col_q2 = st.columns(2)
        with col_q1:
            qmin = st.number_input(
                "Min Questions per Section", min_value=1, value=3, step=1
            )
        with col_q2:
            qmax = st.number_input(
                "Max Questions per Section", min_value=1, value=8, step=1
            )
        q_max_words = st.number_input(
            "Max Words per Question", min_value=1, value=12, step=1
        )
        lm_base = st.text_input("Model API URL", value="http://localhost:1234/v1")
        lm_model = st.text_input("Model", value="qwen/qwen3-8b")

    st.markdown("---")
    english_file = st.file_uploader("English original DOCX (optional)", type=["docx"]) if hybrid else None
    arabic_file = st.file_uploader("Arabic original DOCX (optional)", type=["docx"]) if hybrid else None
    uploaded_file = (english_file if english_file is not None else arabic_file) if hybrid else st.file_uploader("Choose a DOCX file", type=["docx"])
    if uploaded_file is not None:
        st.info(f"File selected: {uploaded_file.name} ({uploaded_file.size / 1024:.2f} KiB)")
    source_hashes = {lang: hashlib.sha256(file.getvalue()).hexdigest() for lang, file in (("2", english_file), ("1", arabic_file)) if file is not None}
    fingerprint = hashlib.sha256(json.dumps(source_hashes, sort_keys=True).encode()).hexdigest() if hybrid else hashlib.sha256(uploaded_file.getvalue()).hexdigest() if uploaded_file is not None else None
    if st.session_state.get("terminology_document") != fingerprint:
        for key in ("name_candidates", "approved_name_candidates", "manual_preserve_terms", "names_reviewed", "hybrid_preview", "hybrid_matches", "hybrid_alignment_approved", "last_processing_report"):
            st.session_state.pop(key, None)
        st.session_state["terminology_document"] = fingerprint
    approved_terms = []
    names_reviewed = False
    alignment_review = ""
    if hybrid:
        st.subheader("Source alignment (optional review)")
        st.caption("Section numbers alone are never used to pair topics. Without a review, only conservative source-label matches are used; all other sections are translated, not discarded.")
        use_ai_alignment = st.checkbox("Suggest additional topic matches with local AI", value=False)
        if st.button("Preview source alignment", disabled=uploaded_file is None):
            with st.spinner("Extracting both outlines and preparing topic matches..."):
                preview = preview_hybrid_documents(english_file, arabic_file, use_ai_alignment, lm_base, lm_model)
            if preview and preview.get("document_hashes") == source_hashes:
                st.session_state["hybrid_preview"] = preview
                st.session_state["hybrid_matches"] = preview.get("matches", []) + preview.get("proposals", [])
                st.session_state["hybrid_alignment_approved"] = False
                for warning in preview.get("warnings", []):
                    st.warning(warning)
        preview = st.session_state.get("hybrid_preview")
        if preview:
            sections = {s["id"]: s for d in preview["documents"] for s in d["sections"]}
            current_matches = st.session_state.get("hybrid_matches", [])
            st.dataframe([{"English": sections[m["english_id"]]["heading"], "Arabic": sections[m["arabic_id"]]["heading"], "Evidence": m.get("method", "manual")} for m in current_matches], hide_index=True)
            with st.expander("Original outlines and section excerpts"):
                st.json(preview["documents"])
            english_ids = [s["id"] for d in preview["documents"] if d["lang"] == 2 for s in d["sections"]]
            arabic_ids = [s["id"] for d in preview["documents"] if d["lang"] == 1 for s in d["sections"]]
            if english_ids and arabic_ids:
                label = lambda key: "Translate instead (no confirmed match)" if key is None else f"{sections[key].get('number') or key}: {sections[key]['heading']}"
                english_choice = st.selectbox("English section to match", english_ids, format_func=label)
                arabic_choice = st.selectbox("Arabic counterpart", [None, *arabic_ids], format_func=label)
                if st.button("Set or remove topic match"):
                    current_matches = [m for m in current_matches if m["english_id"] != english_choice and (arabic_choice is None or m["arabic_id"] != arabic_choice)]
                    if arabic_choice is not None:
                        current_matches.append({"english_id": english_choice, "arabic_id": arabic_choice, "method": "user_confirmed"})
                    st.session_state["hybrid_matches"] = current_matches
                    st.session_state["hybrid_alignment_approved"] = False
                    st.rerun()
            approved_alignment = st.checkbox("I approve these topic matches; unmatched sections will be translated", key="hybrid_alignment_approved")
            if approved_alignment:
                alignment_review = json.dumps({"document_hashes": source_hashes, "matches": [{k: m[k] for k in ("english_id", "arabic_id")} for m in current_matches]})
            if st.button("Clear review and use automatic matching"):
                st.session_state.pop("hybrid_preview", None)
                st.session_state.pop("hybrid_matches", None)
                st.rerun()
    if translate or hybrid:
        st.subheader("Document-specific names")
        st.caption("Optional: suggest names, review the evidence, and explicitly select names to preserve. Nothing is approved automatically. Do not select ordinary labels or sentences.")
        use_ai_names = st.checkbox("Use local AI to suggest additional names", value=False)
        st.caption("AI suggestions send sampled document excerpts to the Model API URL above. Offline suggestions require no model server.")
        if st.button("Suggest names from this document", disabled=uploaded_file is None):
            with st.spinner("Finding candidate names for review..."):
                name_inputs = [f for f in (english_file, arabic_file) if f is not None] if hybrid else [uploaded_file]
                candidates, warnings, valid = {}, [], True
                for original in name_inputs:
                    result = analyze_document_names(original, use_ai=use_ai_names, lm_base=lm_base, lm_model=lm_model)
                    if not result or result.get("document_sha256") != hashlib.sha256(original.getvalue()).hexdigest():
                        valid = False
                        break
                    candidates.update({item["text"]: item for item in result.get("candidates", [])})
                    warnings.extend(result.get("warnings", []))
            if valid:
                if not hybrid and result.get("document_sha256") != fingerprint:
                    st.error("Name suggestions do not match this upload. Please retry.")
                else:
                    st.session_state["name_candidates"] = list(candidates.values())
                    st.session_state["approved_name_candidates"] = []
                    st.session_state["names_reviewed"] = False
                    for warning in warnings:
                        st.warning(warning)
        candidates = st.session_state.get("name_candidates", [])
        if candidates:
            with st.expander("Suggested names and evidence"):
                st.dataframe(candidates, hide_index=True)
        selected_names = st.multiselect(
            "Names to keep unchanged", [item["text"] for item in candidates],
            key="approved_name_candidates", on_change=reset_name_review,
        )
        manual_names = st.text_area(
            "Additional names to keep unchanged (one per line)", key="manual_preserve_terms",
            on_change=reset_name_review, help="Exact names/identifiers present in this document, not keywords to exempt globally.",
        )
        approved_terms = list(dict.fromkeys([*selected_names, *[line.strip() for line in manual_names.splitlines() if line.strip()]]))
        if approved_terms:
            names_reviewed = st.checkbox(
                "I reviewed these names and approve keeping them unchanged for this document only",
                key="names_reviewed",
            )

    if translate and translation_config.get("backend") != "translategemma":
        if lang is None:
            st.caption("Select the document language to check translation availability.")
        else:
            direction = "en-ar" if lang == 2 else "ar-en"
            try:
                response = requests.get(f"{API_BASE_URL}/translation/status", timeout=10)
                response.raise_for_status()
                state = response.json().get("directions", {}).get(direction, {})
                if not state.get("ready"):
                    st.warning(state.get("error") or "Argos is not ready. Any unavailable translations will be marked in the portal.")
            except (requests.exceptions.RequestException, ValueError):
                st.warning("Translation readiness could not be checked. You can still submit the job.")
        st.caption(
            "Translation retains the original and adds the other language to each intent. "
            "Review banking terminology; text inside screenshots is not translated."
        )
    if lang is not None and not hybrid:
        st.info(f"Output: {language} original" + (f" + {'Arabic' if lang == 2 else 'English'} translation" if translate else " only (no translation requested)"))
    compile_clicked = st.button(
        "Compile Document", type="primary", use_container_width=True,
        disabled=not product_enabled or console_id is None or (translate and lang is None),
    )
    if compile_clicked:
        if uploaded_file is None:
            st.error("Please upload a DOCX file first")
            return
        if hybrid and st.session_state.get("hybrid_preview") and not alignment_review:
            st.error("Approve the reviewed topic matches, or clear the review to use conservative automatic matching.")
            return
        if language == "-- Select Language --":
            st.error("Please select a document language")
            return
        if approved_terms and not names_reviewed:
            st.error("Review and approve the selected names before compiling, or clear the names list.")
            return
        if qmin > qmax:
            st.error("Minimum questions cannot exceed maximum questions")
            return
        if output_format == "pio" and (
            package_fields["country_code"] is None
            or package_fields["inst_code"] is None
            or not package_fields["bank_map_code"].strip()
            or not package_fields["created_by"].strip()
        ):
            st.error("Enter the country code, institution code, bank-map code and creator.")
            return

        params = {
            "product": product,
            "console_id": console_id,
            "sub_console_id": sub_console_id,
            "lang": lang,
            "answers_to": answers_to,
            "image_mode": image_mode,
            "output_format": output_format,
            "translate": translate,
            "translation_fallback": translation_fallback,
            "processing_mode": "hybrid" if hybrid else "single",
            "background": hybrid or translate,
            "alignment_review": alignment_review,
            "hybrid_document_hashes": json.dumps(source_hashes) if hybrid else "{}",
            "preserve_terms": json.dumps(approved_terms, ensure_ascii=True),
            "terminology_document_sha256": fingerprint if approved_terms and not hybrid else "",
            **package_fields,
            "gen_questions": gen_questions,
            "lm_base": lm_base,
            "lm_model": lm_model,
            "qmin": qmin,
            "qmax": qmax,
            "q_max_words": q_max_words,
        }
        with st.spinner("Processing document. This may take several minutes."):
            result = compile_document(uploaded_file, params, english_file=english_file, arabic_file=arabic_file) if hybrid else compile_document(uploaded_file, params)

        if result:
            if result.get("status") == "queued":
                st.success(f"Upload accepted. Job ID: {result['job_id']}")
                st.info("Processing continues on the server. The portal shows progress and results when available.")
                st.markdown(f"[Open job in the results portal]({result['portal_url']})")
                return
            if result.get("processing_report"):
                st.session_state["last_processing_report"] = result["processing_report"]
            job_id = result.get("job_id", "Unknown")
            publication_status = result.get("publication_status", "pending")
            st.success("Document compiled successfully")
            if translate:
                st.caption("Both language variants passed translation coverage checks. Review terminology and accuracy before production use.")
            st.subheader(f"Job ID: {job_id}")
            if publication_status == "published" and result.get("portal_url"):
                st.success("Publication status: Published")
                st.markdown(f"[Open published results]({result['portal_url']})")
            else:
                st.warning("Publication status: Pending")
                st.info(
                    "The result is safely queued on the API server and will be retried "
                    "when the results service is available."
                )
    if hybrid and st.session_state.get("last_processing_report"):
        show_processing_report(st.session_state["last_processing_report"])


if __name__ == "__main__":
    main()
