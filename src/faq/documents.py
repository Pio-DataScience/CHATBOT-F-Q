"""Numbering-aware DOCX sections for hybrid bilingual compilation.

Only an in-memory copy is annotated. Original documents are never rewritten.
"""

import base64
import hashlib
import io
import re
import zipfile
from html import escape
from pathlib import Path

import mammoth
from bs4 import BeautifulSoup
from lxml import etree

from src.terminology import html_text


W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NS = {"w": W}
A = "{" + W + "}"
MAX_EXPANDED_BYTES = 256 * 1024 * 1024
MAX_XML_BYTES = 32 * 1024 * 1024


def _xml(data):
    root = etree.fromstring(data, etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False))
    if root.getroottree().docinfo.doctype:
        raise ValueError("DOCX XML must not contain a document type")
    return root


class Numbering:
    def __init__(self, root):
        self.definitions, self.counters = {}, {}
        if root is None:
            return
        abstracts = {n.get(A + "abstractNumId"): n for n in root.findall("w:abstractNum", NS)}
        for num in root.findall("w:num", NS):
            ref = num.find("w:abstractNumId", NS)
            abstract = abstracts.get(ref.get(A + "val")) if ref is not None else None
            if abstract is None:
                continue
            levels = {int(l.get(A + "ilvl")): l for l in abstract.findall("w:lvl", NS)}
            starts = {}
            for override in num.findall("w:lvlOverride", NS):
                level = int(override.get(A + "ilvl"))
                full = override.find("w:lvl", NS)
                if full is not None:
                    levels[level] = full
                start = override.find("w:startOverride", NS)
                if start is not None:
                    starts[level] = int(start.get(A + "val"))
            definitions = {}
            for level, element in levels.items():
                def value(tag, default):
                    child = element.find("w:" + tag, NS)
                    return child.get(A + "val", default) if child is not None else default
                definitions[level] = {
                    "start": starts.get(level, int(value("start", "1"))),
                    "text": value("lvlText", "%" + str(level + 1)),
                    "format": value("numFmt", "decimal"),
                    "restart": value("lvlRestart", None),
                }
            self.definitions[num.get(A + "numId")] = definitions

    def advance(self, num_id, level):
        definitions = self.definitions.get(num_id, {})
        if level not in definitions or not 0 <= level <= 8:
            return None
        counters = self.counters.setdefault(num_id, [None] * 9)
        counters[level] = definitions[level]["start"] if counters[level] is None else counters[level] + 1
        for child in range(level + 1, 9):
            restart = definitions.get(child, {}).get("restart")
            if restart != "0" and (restart is None or level < int(restart)):
                counters[child] = None

        def render(match):
            ancestor = int(match.group(1)) - 1
            definition = definitions.get(ancestor, {"start": 1, "format": "decimal"})
            value = counters[ancestor] if counters[ancestor] is not None else definition["start"]
            fmt = definition["format"]
            if fmt in ("upperLetter", "lowerLetter"):
                letters, n = "", value
                while n > 0:
                    n, rem = divmod(n - 1, 26)
                    letters = chr(65 + rem) + letters
                return letters.lower() if fmt == "lowerLetter" else letters
            if fmt in ("upperRoman", "lowerRoman"):
                roman, n = "", value
                for number, symbol in ((1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"), (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")):
                    count, n = divmod(n, number)
                    roman += symbol * count
                return roman.lower() if fmt == "lowerRoman" else roman
            return str(value).zfill(2) if fmt == "decimalZero" else str(value)
        return re.sub(r"%([1-9])", render, definitions[level]["text"])


def extract_document(path, lang):
    if type(lang) is not int or lang not in (1, 2):
        raise ValueError("Document language must be Arabic (1) or English (2)")
    path = Path(path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    prefix = "FAQ_" + digest[:12] + "_"
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            if len({i.filename for i in infos}) != len(infos):
                raise ValueError("DOCX contains duplicate ZIP entries")
            if sum(i.file_size for i in infos) > MAX_EXPANDED_BYTES:
                raise ValueError("Expanded DOCX exceeds the hybrid extraction limit")
            for name in ("word/document.xml", "word/styles.xml", "word/numbering.xml"):
                if name in archive.namelist() and archive.getinfo(name).file_size > MAX_XML_BYTES:
                    raise ValueError("DOCX XML exceeds the hybrid extraction limit")
            document = _xml(archive.read("word/document.xml"))
            has_styles = "word/styles.xml" in archive.namelist()
            styles_root = _xml(archive.read("word/styles.xml")) if has_styles else etree.Element(A + "styles", nsmap={"w": W})
            styles = {s.get(A + "styleId"): s for s in styles_root.findall("w:style", NS)}
            numbering = Numbering(_xml(archive.read("word/numbering.xml")) if "word/numbering.xml" in archive.namelist() else None)

            def property_for(style_id, query):
                seen = set()
                while style_id in styles and style_id not in seen:
                    seen.add(style_id)
                    style = styles[style_id]
                    found = style.find(query, NS)
                    if found is not None:
                        return found
                    parent = style.find("w:basedOn", NS)
                    style_id = parent.get(A + "val") if parent is not None else None
                return None

            heading_info, toc_count, stack = {}, 0, []
            existing_ids = [int(b.get(A + "id", "0")) for b in document.findall(".//w:bookmarkStart", NS) if b.get(A + "id", "").isdigit()]
            bookmark_id = max(existing_ids, default=0) + 1
            for ordinal, paragraph in enumerate(document.findall(".//w:p", NS), 1):
                style_tag = paragraph.find("w:pPr/w:pStyle", NS)
                style_id = style_tag.get(A + "val") if style_tag is not None else None
                name = styles[style_id].find("w:name", NS) if style_id in styles else None
                label = name.get(A + "val", "") if name is not None else ""
                # Cached Word TOC entries are navigation, never FAQ answers.
                if re.fullmatch(r"toc\s*\d+", label, re.IGNORECASE) or re.fullmatch(r"TOC\d+", style_id or "", re.IGNORECASE):
                    # Keep Word field begin/end markers balanced during
                    # conversion; remove the marked HTML paragraphs afterward.
                    if style_tag is not None:
                        style_tag.set(A + "val", prefix + "TOC")
                    toc_count += 1
                    continue
                def prop(query):
                    direct = paragraph.find(query, NS)
                    return direct if direct is not None else property_for(style_id, query)
                num = prop("w:pPr/w:numPr/w:numId")
                ilvl = prop("w:pPr/w:numPr/w:ilvl")
                outline = prop("w:pPr/w:outlineLvl")
                level = int(outline.get(A + "val")) + 1 if outline is not None else None
                if level is None:
                    match = re.fullmatch(r"heading\s*([1-9])", label, re.IGNORECASE)
                    level = int(match.group(1)) if match else None
                num_level = int(ilvl.get(A + "val")) if ilvl is not None else max(0, (level or 1) - 1)
                number = numbering.advance(num.get(A + "val"), num_level) if num is not None else None
                text = "".join(t.text or "" for t in paragraph.findall(".//w:t", NS)).strip()
                if not level or not 1 <= level <= 9 or not text:
                    continue
                if any(parent.tag in {A + "tbl", A + "tc", A + "txbxContent"} for parent in paragraph.iterancestors()):
                    raise ValueError("A heading is nested inside a table/text box; its section boundaries require review")
                while stack and stack[-1]["level"] >= level:
                    stack.pop()
                section_id = f"{lang}:p{ordinal:06d}"
                anchor = prefix + str(ordinal)
                heading_info[anchor] = {
                    "id": section_id, "heading": text, "level": level, "number": number,
                    "paragraph": ordinal, "parent_id": stack[-1]["id"] if stack else None,
                    "parent_headings": [s["heading"] for s in stack],
                }
                stack.append(heading_info[anchor])
                ppr = paragraph.find("w:pPr", NS)
                if ppr is None:
                    ppr = etree.Element(A + "pPr")
                    paragraph.insert(0, ppr)
                pstyle = ppr.find("w:pStyle", NS)
                if pstyle is None:
                    pstyle = etree.SubElement(ppr, A + "pStyle")
                pstyle.set(A + "val", prefix + "Heading" + str(level))
                start = etree.Element(A + "bookmarkStart", {A + "id": str(bookmark_id), A + "name": anchor})
                end = etree.Element(A + "bookmarkEnd", {A + "id": str(bookmark_id)})
                paragraph.insert(1, start)
                paragraph.insert(2, end)
                bookmark_id += 1
            for level in range(1, 10):
                style = etree.SubElement(styles_root, A + "style", {A + "type": "paragraph", A + "styleId": prefix + "Heading" + str(level)})
                etree.SubElement(style, A + "name", {A + "val": prefix + "Heading" + str(level)})
            toc_style = etree.SubElement(styles_root, A + "style", {A + "type": "paragraph", A + "styleId": prefix + "TOC"})
            etree.SubElement(toc_style, A + "name", {A + "val": prefix + "TOC"})
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as copied:
                for info in infos:
                    content = etree.tostring(document) if info.filename == "word/document.xml" else etree.tostring(styles_root) if info.filename == "word/styles.xml" else archive.read(info.filename)
                    copied.writestr(info, content)
                if not has_styles:
                    copied.writestr("word/styles.xml", etree.tostring(styles_root))
    except (zipfile.BadZipFile, KeyError, etree.XMLSyntaxError) as exc:
        raise ValueError("Cannot extract a valid DOCX document structure") from exc
    def image_attributes(image):
        with image.open() as source:
            return {"src": f"data:{image.content_type};base64," + base64.b64encode(source.read()).decode("ascii")}
    buffer.seek(0)
    style_map = "\n".join(f"p[style-name='{prefix}Heading{i}'] => h{min(i, 6)}:fresh" for i in range(1, 10))
    style_map += f"\np[style-name='{prefix}TOC'] => p.faq-toc:fresh"
    converted = mammoth.convert_to_html(buffer, style_map=style_map, convert_image=mammoth.images.inline(image_attributes))
    soup = BeautifulSoup(converted.value, "html.parser")
    for toc in soup.select(".faq-toc"):
        toc.decompose()
    if not heading_info:
        if not soup.get_text(strip=True) and not soup.find("img"):
            raise ValueError("The document contains no extractable answer content")
        direction, code = ("rtl", "ar") if lang == 1 else ("ltr", "en")
        answer = f'<div class="faq-a" dir="{direction}" lang="{code}">{str(soup)}</div>'
        key = f"{lang}:p000000"
        section = {"id": key, "slug": key, "source_order": 1, "heading": path.stem, "level": 1, "number": None,
                   "paragraph": 0, "parent_id": None, "parent_headings": [], "empty": False,
                   "fragment_html": f"<section><h1>{escape(path.stem)}</h1>{answer}</section>", "excerpt": html_text(answer).strip()[:360]}
        return {"lang": lang, "filename": path.name, "sha256": digest, "sections": [section],
                "extraction": {"toc_paragraphs_excluded": toc_count, "front_matter_html_nodes_excluded": 0,
                               "heading_levels": [], "warning": "No recognized headings; the whole document was retained as one source section, using the filename as its title"}}
    sections, content, current, seen = [], [], None, set()
    preamble_nodes = 0

    def finish():
        if current is None:
            return
        direction, code = ("rtl", "ar") if lang == 1 else ("ltr", "en")
        answer = f'<div class="faq-a" dir="{direction}" lang="{code}">' + "".join(content) + "</div>"
        sections.append({**current, "slug": current["id"], "source_order": len(sections) + 1,
                         "fragment_html": f'<section><h{min(current["level"], 6)}>{escape(current["heading"])}</h{min(current["level"], 6)}>{answer}</section>',
                         "excerpt": html_text(answer).strip()[:360], "empty": not html_text(answer).strip() and "<img" not in answer})
    for node in soup.contents:
        anchors = [a for a in getattr(node, "find_all", lambda *a, **k: [])("a", id=True) if a["id"] in heading_info]
        if anchors:
            if len(anchors) != 1 or getattr(node, "name", None) not in {"h1", "h2", "h3", "h4", "h5", "h6"}:
                raise ValueError("Ambiguous converted heading boundaries; no source sections were discarded")
            finish()
            anchor = anchors[0]["id"]
            if anchor in seen:
                raise ValueError("Duplicate source heading anchor")
            seen.add(anchor)
            current, content = heading_info[anchor], []
        elif current is not None:
            content.append(str(node))
        elif str(node).strip():
            preamble_nodes += 1
    finish()
    if seen != set(heading_info):
        raise ValueError("Not every source heading survived conversion; no partial extraction was accepted")
    return {"lang": lang, "filename": path.name, "sha256": digest, "sections": sections,
            "extraction": {"toc_paragraphs_excluded": toc_count, "front_matter_html_nodes_excluded": preamble_nodes,
                           "heading_levels": sorted({s["level"] for s in sections})}}
