import base64
import io
import zipfile
import uuid
from html import escape

from src.terminology import PLACEHOLDER_RE
from src.translation import Translator


PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aZ9kAAAAASUVORK5CYII=")


def write_docx(path, sections, *, image=None, toc=True):
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    paragraphs = ['<w:p><w:r><w:t>Cover information</w:t></w:r></w:p>']
    if toc:
        paragraphs.append('<w:p><w:pPr><w:pStyle w:val="TOC1"/></w:pPr><w:r><w:t>Cached table of contents entry</w:t></w:r></w:p>')
    for level, title, body in sections:
        paragraphs.append(f'<w:p><w:pPr><w:pStyle w:val="Heading{level}"/></w:pPr><w:r><w:t>{escape(title)}</w:t></w:r></w:p>')
        if body:
            paragraphs.append(f'<w:p><w:r><w:t>{escape(body)}</w:t></w:r></w:p>')
        if image is not None:
            paragraphs.append('<w:p><w:r><w:drawing><wp:inline><wp:docPr id="1" name="image" descr="Diagram"/><a:graphic><a:graphicData><pic:pic><pic:blipFill><a:blip r:embed="img"/></pic:blipFill></pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>')
    styles = ''.join(f'<w:style w:type="paragraph" w:styleId="Heading{i}"><w:name w:val="heading {i}"/><w:pPr><w:outlineLvl w:val="{i-1}"/><w:numPr><w:ilvl w:val="{i-1}"/><w:numId w:val="1"/></w:numPr></w:pPr></w:style>' for i in range(1,10))
    styles += '<w:style w:type="paragraph" w:styleId="TOC1"><w:name w:val="toc 1"/></w:style>'
    levels = ''.join(f'<w:lvl w:ilvl="{i}"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="{".".join("%"+str(j) for j in range(1,i+2))}"/></w:lvl>' for i in range(9))
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w') as archive:
        archive.writestr('[Content_Types].xml','<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        archive.writestr('_rels/.rels','<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="doc" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        archive.writestr('word/document.xml',f'<w:document xmlns:w="{w}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"><w:body>{"".join(paragraphs)}</w:body></w:document>')
        archive.writestr('word/styles.xml',f'<w:styles xmlns:w="{w}">{styles}</w:styles>')
        archive.writestr('word/numbering.xml',f'<w:numbering xmlns:w="{w}"><w:abstractNum w:abstractNumId="1">{levels}</w:abstractNum><w:num w:numId="1"><w:abstractNumId w:val="1"/></w:num></w:numbering>')
        archive.writestr('word/_rels/document.xml.rels','<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="styles" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/><Relationship Id="numbering" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering" Target="numbering.xml"/><Relationship Id="img" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/image.png"/></Relationships>')
        if image is not None:
            archive.writestr('word/media/image.png',image)
    path.write_bytes(output.getvalue())
    return path


def fake_translator(lang):
    tr = Translator.__new__(Translator)
    tr.source_lang, tr.target_lang = lang, 3-lang
    tr._cache = {}
    class Engine:
        def translate(self, text):
            return ("نص مترجم " if lang == 2 else "Translated text ") + " ".join(PLACEHOLDER_RE.findall(text))
    tr._translator = Engine()
    return tr


def compile_fixture(tmp_path, *, paired=True, extra=False, image=None, arabic_image=None, translator_factory=fake_translator, **kwargs):
    from src.faq.hybrid import compile_hybrid
    from src.results.pio import pio_options
    en_sections = [(1, "Account Overview", "Original English answer")]
    ar_sections = [(1, "نظرة عامة Account Overview", "الإجابة العربية الأصلية")]
    if extra:
        en_sections.append((2, "English Exclusive", "An English-only operation"))
        ar_sections.append((2, "عملية خاصة", "عملية عربية فقط"))
    en = write_docx(tmp_path / "english.docx", en_sections, image=image)
    paths = {2: en}
    if paired:
        paths[1] = write_docx(tmp_path / "arabic.docx", ar_sections, image=image if arabic_image is None else arabic_image)
    job_id = uuid.uuid4().hex
    result = compile_hybrid(paths=paths, work_dir=tmp_path / "work", job_dir=tmp_path / "jobs" / job_id,
                            job_id=job_id, options=pio_options(filename="Test.docx", created_by="Author", country_code=400, inst_code=1, bank_map_code="TEST"),
                            console=1, subconsole=0, translator_factory=translator_factory, **kwargs)
    return result, paths
