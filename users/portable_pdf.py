"""Single-page rendering for Rkive's two signed, table-based Word forms."""
from base64 import b64encode
from hashlib import sha256
from html import escape
from pathlib import Path
import re

from docx import Document
from docx.oxml.ns import qn
import pymupdf as pdf


# The distributed templates share a Windows EMF letterhead. Use its raster
# export on Linux only when the original asset matches.
LETTERHEAD = 'fc5f041d9f7f0cddc426c221183bb42f0321a63cddf11538f84b22a261c70326'


def _paragraph(p, *, left=False):
    parts = []
    for run in p.runs:
        text = escape(run.text.replace('\u00a0', ' ')).replace('\n', '<br>')
        # Keep fi/fl/ff searchable as separate letters in PDF text extraction.
        text = re.sub(r'f(?=[fil])', '<span>f</span>', text)
        if text.strip():
            parts.append(f'<b>{text}</b>' if run.bold else text)
        for image in run._r.xpath('.//wp:inline'):
            blip = image.xpath('.//a:blip')[0]
            part = p.part.related_parts[blip.get(qn('r:embed'))]
            if part.content_type != 'image/png':
                raise ValueError('Unsupported signature format')
            width = int(image.xpath('./wp:extent')[0].get('cx')) / 12700
            data = b64encode(part.blob).decode('ascii')
            parts.append(f'<img style="width:{width}pt" src="data:image/png;base64,{data}">')
    if not parts:
        return ''
    align = 'center' if p.alignment == 1 and not left else 'left'
    return f'<div style="text-align:{align}">{"".join(parts)}</div>'


def _table(table, *, header=False):
    result = []
    for row in table.rows:
        cells = list(dict.fromkeys(row.cells))
        approval = len(cells) == 1 and 'Approved:' in cells[0].text
        total = sum(c.width for c in cells)
        result.append('<table><tr>')
        for cell in cells:
            width = 100 * cell.width / total
            result.append(f'<td style="width:{width:.2f}%">')
            for p in cell.paragraphs:
                if header and any('PAGE' in (field.text or '') for field in p._p.xpath('.//w:instrText')):
                    result.append('1 of 1')
                else:
                    result.append(_paragraph(p, left=approval))
            result.append('</td>')
        result.append('</tr></table>')
    return ''.join(result)


def render(source, target):
    doc = Document(source)
    header = doc.sections[0].header
    if len(doc.tables) != 1 or len(header.tables) != 1 or len(doc.sections) != 1:
        raise ValueError('Unsupported form layout')
    images = [
        part.related_parts[b.get(qn('r:embed'))].blob
        for part, root in ((doc.part, doc.element), (header.part, header._element))
        for b in root.xpath('.//wp:anchor//a:blip')
    ]
    if len(images) != 1 or sha256(images[0]).hexdigest() != LETTERHEAD:
        raise ValueError('Unsupported letterhead')
    body = ''.join(_paragraph(p) for p in doc.paragraphs) + _table(doc.tables[0])
    css = """
        body { margin:0; font-family:serif; line-height:1.12; }
        table { width:100%; border-collapse:collapse; border-spacing:0; }
        td { border:0.5pt solid #555; vertical-align:middle; padding:2pt 4pt; }
    """
    with pdf.open() as output:
        page = output.new_page(width=595, height=842)
        logo = Path(__file__).resolve().parents[1] / 'rkive/templates/word_templates/letterhead.png'
        page.insert_image(pdf.Rect(34, 24, 402, 90), filename=str(logo))
        for box, html, size in (
            ((412, 22, 561, 94), _table(header.tables[0], header=True), 8),
            ((34, 100, 561, 818), body, 12),
        ):
            spare, _ = page.insert_htmlbox(
                pdf.Rect(box), html, css=css + f'body {{font-size:{size}pt}}', scale_low=0.78,
            )
            if spare < 0:
                raise ValueError('Form does not fit on one page')
        expected = len(doc.tables[0]._tbl.xpath('.//wp:inline'))
        if not expected or len(page.get_image_info()) != expected + 1:
            raise ValueError('Incomplete signature rendering')
        output.subset_fonts()
        output.save(str(target), garbage=4, deflate=True)
