"""Build portable read-only copies from HTML pages supplied by a permitted crawler."""
from __future__ import annotations

from datetime import datetime, timezone
from html import escape
import io
import base64
import hashlib
import json
import re
import tempfile
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED, ZIP_STORED


def xml_safe(value: str) -> str:
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", value)


def esc(value: str) -> str:
    return escape(xml_safe(value), quote=True)


BOOK_CSS = """
@page { size: A5; margin: 18mm 16mm 19mm; }
* { box-sizing: border-box; }
body { font-family: 'Noto Serif CJK SC', 'Noto Serif CJK TC', 'Noto Serif', Georgia, serif;
       font-size: 11.3pt; line-height: 1.87; color: #2c302f; margin: 0; }
.cover { break-after: page; page-break-after: always; padding-top: 30%; text-align:center; }
.cover h1 { font-size: 28pt; letter-spacing:-.5pt; margin-bottom: 16px; }
.cover small { font-family: sans-serif; text-transform:uppercase; letter-spacing: 2px; color:#7c8582; }
.chapter { break-before:page; page-break-before: always; }
h1,h2 { font-family: 'Noto Sans CJK SC','Noto Sans CJK TC', sans-serif; line-height: 1.5; }
h2 { font-size: 17pt; font-weight: 650; padding-bottom: 10px; margin:0 0 26px; border-bottom:1px solid #ddd; }
img { max-width:100%; max-height: 60mm; object-fit:contain; vertical-align:middle; }
img.glyph { height:1.1em; width:auto; max-height:1.1em; vertical-align:-.15em; }
.warning { font-size:9pt; color:#855; border-left:2px solid #855; padding-left:8px; }
p { margin: 0 0 .8em; white-space: pre-wrap; overflow-wrap: anywhere; }
.toc { break-after:page; page-break-after:always; }
.toc h2 {border:none} .toc a {color:inherit;text-decoration:none}
.toc li {list-style:none; border-bottom:1px solid #eee; padding:.25em 0; font-size:10pt}
.source-note {font-family:sans-serif; font-size: 9pt; color:#737c79; margin-top:16px}
@media screen {
  body{background:#f8f7f2;max-width:750px;margin:0 auto;padding:30px 22px}
  .cover{padding-top:5rem;min-height:240px}
  .chapter{margin-top:60px;padding-top:22px;border-top:1px solid #ddd}
  .toc{margin-bottom:50px}.toc ol{padding:0}
}
"""


def content_paragraphs(text):
    return [piece.strip() for piece in re.split(r"\n\s*\n", text) if piece.strip()]


def rich_paragraphs(item, asset_writer=None):
    if not item.get("blocks"):
        return "\n".join(f"<p>{esc(p)}</p>" for p in content_paragraphs(item["text"]))
    from PIL import Image
    paragraphs=[]
    dimensions={}
    for block in item["blocks"]:
        parts=[]
        for part in block:
            if isinstance(part,str): parts.append(esc(part)); continue
            raw=part["data"]
            src=asset_writer(raw) if asset_writer else "data:image/png;base64,"+base64.b64encode(raw).decode("ascii")
            if raw not in dimensions:
                with Image.open(io.BytesIO(raw)) as im: dimensions[raw]=im.height <= 100 and im.width <= 100
            glyph=dimensions[raw]
            parts.append(f'<img class="{"glyph" if glyph else "illustration"}" src="{esc(src)}" alt="{esc(part.get("alt") or "Image")} " />')
        paragraphs.append("<p>"+"".join(parts)+"</p>")
    return "\n".join(paragraphs)


def warnings_html(item):
    if not item.get("warnings"): return ""
    return '<p class="warning">Archive notes: '+esc("; ".join(item["warnings"]))+'</p>'


def chapter_inner(item, asset_writer=None):
    return f'<section class="chapter" id="chapter-{item["n"]:03d}"><h2>{esc(item["title"])}</h2>\n{rich_paragraphs(item, asset_writer)}{warnings_html(item)}</section>'

def book_html(title, chapters, include_toc=True, asset_writer=None):
    nav = ""
    if include_toc:
        nav = '<section class="toc"><h2>Contents</h2><ol>' + "".join(
            f'<li><a href="#chapter-{it["n"]:03d}">{esc(it["title"])}</a></li>' for it in chapters
        ) + '</ol></section>'
    return f'''<!doctype html><html lang="und"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(title)}</title>
<style>{BOOK_CSS}</style></head><body><section class="cover"><small>Personal offline reading copy</small>
<h1>{esc(title)}</h1><p>{len(chapters)} saved pages</p></section>{nav}
{''.join(chapter_inner(it, asset_writer) for it in chapters)}</body></html>'''


def one_chapter_html(item, title, asset_writer=None):
    return f'''<!doctype html><html lang="und"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(item["title"])}</title><style>{BOOK_CSS}</style></head><body>
<p class="source-note">{esc(title)} / {item["n"]}</p>{chapter_inner(item, asset_writer)}</body></html>'''


def export_zip(target: Path, title: str, chapters: list[dict], failures: list[dict], report=None):
    with ZipFile(target, "w", compression=ZIP_DEFLATED, compresslevel=7) as z:
        seen = {}
        def asset(raw):
            if raw not in seen:
                name="images/"+hashlib.sha256(raw).hexdigest()+".png"
                z.writestr(name,raw);seen[raw]=name
            return seen[raw]
        z.writestr("index.html", book_html(title, chapters, asset_writer=asset))
        for item in chapters:
            z.writestr(f"chapters/page-{item['n']:03d}.html", one_chapter_html(item, title, lambda raw:"../"+asset(raw)))
        z.writestr("manifest.json", json.dumps({"title": title, "saved": len(chapters),
                       "failures": failures, "pages": [{k: item[k] for k in ("n", "title", "url")} for item in chapters],
                       "report": report, "note": "Permitted reading text and supported inline images; scripts, inaccessible assets and protected content are excluded."},
                       ensure_ascii=False, indent=2))
        z.writestr("README.txt", "Extract the entire ZIP and open index.html in a browser. Keep the images folder alongside it. This is a read-only offline text archive of permitted pages.\n"
                    "Supported inline images are included. Image text is not OCR-transcribed. Scripts and login-only content are excluded.\n"
                    "Review manifest.json for any skipped/failed pages.\n")


def export_txt(target, title, chapters):
    sections=[title]
    for item in chapters:
        sections.extend([item["title"],item["text"]])
        if item.get("warnings"): sections.append("[Archive notes: "+"; ".join(item["warnings"])+"]")
    target.write_text("\n\n".join(sections),encoding="utf-8")


def export_pdf(target: Path, title: str, chapters: list[dict]):
    try:
        from weasyprint import HTML
    except ImportError as exc:
        raise RuntimeError("PDF rendering is unavailable: install weasyprint from requirements.txt") from exc
    with tempfile.TemporaryDirectory(prefix="ph-pdf-", dir=target.parent) as tmp:
        folder=Path(tmp)
        saved={}
        def asset(raw):
            if raw not in saved:
                name=hashlib.sha256(raw).hexdigest()+".png"
                file=folder/name
                file.write_bytes(raw); saved[raw]=file.as_uri()
            return saved[raw]
        html = book_html(title, chapters, asset_writer=asset)
        HTML(string=html, base_url=folder.as_uri()).write_pdf(target)


def export_epub(target: Path, title: str, chapters: list[dict]):
    identifier = f"urn:uuid:{uuid4()}"
    style = BOOK_CSS.replace("@page { size: A5; margin: 18mm 16mm 19mm; }", "")
    mimetype = ZipInfo("mimetype")
    mimetype.compress_type = ZIP_STORED
    mimetype.extra = b""
    container_xml = '''<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>'''
    nav_items = "\n".join(f'<li><a href="chapters/ch{i["n"]:03d}.xhtml">{esc(i["title"])}</a></li>' for i in chapters)
    nav = f'''<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="und">
<head><title>Contents</title></head><body><nav epub:type="toc" id="toc"><h1>Contents</h1><ol>{nav_items}</ol></nav></body></html>'''
    manifest_chapters = "\n".join(
        f'<item id="chapter{i["n"]}" href="chapters/ch{i["n"]:03d}.xhtml" media-type="application/xhtml+xml"/>' for i in chapters)
    spine = "\n".join(f'<itemref idref="chapter{i["n"]}"/>' for i in chapters)
    asset_data={}
    asset_names={}
    def asset_writer(raw):
        if raw not in asset_names:
            name=hashlib.sha256(raw).hexdigest()+".png"
            asset_data[name]=raw; asset_names[raw]="../images/"+name
        return asset_names[raw]
    rich_content={item["n"]:rich_paragraphs(item,asset_writer)+warnings_html(item) for item in chapters}
    asset_manifest="".join(f'<item id="im{i}" href="images/{name}" media-type="image/png"/>' for i,name in enumerate(asset_data))
    opf = f'''<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="pub-id" version="3.0" xml:lang="und">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="pub-id">{identifier}</dc:identifier>
<dc:title>{esc(title)}</dc:title><dc:language>und</dc:language><dc:creator>PageHarbor archive</dc:creator>
<meta property="dcterms:modified">{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}</meta></metadata>
<manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
<item id="css" href="style.css" media-type="text/css"/>{manifest_chapters}{asset_manifest}</manifest>
<spine>{spine}</spine></package>'''
    with ZipFile(target, "w") as z:
        z.writestr(mimetype, "application/epub+zip")
        z.writestr("META-INF/container.xml", container_xml)
        z.writestr("OEBPS/style.css", style, compress_type=ZIP_DEFLATED)
        z.writestr("OEBPS/content.opf", opf, compress_type=ZIP_DEFLATED)
        z.writestr("OEBPS/nav.xhtml", nav, compress_type=ZIP_DEFLATED)
        for name,raw in asset_data.items():
            z.writestr("OEBPS/images/"+name,raw,compress_type=ZIP_DEFLATED)
        for item in chapters:
            content = rich_content[item["n"]]
            xhtml = f'''<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="und"><head>
<title>{esc(item["title"])}</title><link rel="stylesheet" type="text/css" href="../style.css"/></head>
<body><section><h2>{esc(item["title"])}</h2>{content}</section></body></html>'''
            z.writestr(f"OEBPS/chapters/ch{item['n']:03d}.xhtml", xhtml, compress_type=ZIP_DEFLATED)


def export_html(target, title, chapters):
    """Self-contained reader HTML, with only local embedded images."""
    image_bytes=sum(len(part['data'])*4//3+100 for item in chapters for block in item.get('blocks',[]) for part in block if isinstance(part,dict))
    if image_bytes>40*1024*1024:
        raise RuntimeError('Embedded images would make one HTML file too large. Choose offline ZIP instead.')
    target.write_text(book_html(title,chapters),encoding='utf-8')


def export_docx(target, title, chapters):
    """Editable text and inline raster images; no OCR or text rewriting."""
    from docx import Document
    from docx.shared import Inches, Pt
    from docx.oxml.ns import qn
    from PIL import Image
    placements=sum(1 for item in chapters for block in item.get('blocks',[]) for part in block if isinstance(part,dict))
    if placements>12000:
        raise RuntimeError('Too many inline image placements for safe Word export on small servers. Choose offline ZIP instead.')
    doc=Document()
    normal=doc.styles['Normal']; normal.font.name='Arial'; normal.font.size=Pt(11)
    normal.element.get_or_add_rPr().rFonts.set(qn('w:eastAsia'),'Noto Sans CJK SC')
    normal.paragraph_format.space_after=Pt(6)
    doc.add_heading(xml_safe(title),0)
    for item in chapters:
        doc.add_heading(xml_safe(item['title']),1)
        for block in item.get('blocks') or [[x] for x in content_paragraphs(item['text'])]:
            para=doc.add_paragraph()
            for part in block:
                if isinstance(part,str): para.add_run(xml_safe(part)); continue
                raw=part['data']
                with Image.open(io.BytesIO(raw)) as im: w,h=im.size
                if w<=100 and h<=100:
                    para.add_run().add_picture(io.BytesIO(raw),height=Pt(11))
                else:
                    width=min(5.5,w/96,4*w/h)
                    para.add_run().add_picture(io.BytesIO(raw),width=Inches(max(.1,width)))
        if item.get('warnings'): doc.add_paragraph(xml_safe('Archive notes: '+'; '.join(item['warnings'])))
    doc.save(target)
