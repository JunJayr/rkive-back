"""Layout shared by the institutional nomination and oral defense forms."""
from io import BytesIO

from docx import Document
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt
from PIL import Image, ImageChops, ImageDraw, ImageOps


def clean(value):
    return value.rstrip(' ,\t\r\n') if isinstance(value, str) else value


def matches_defense(path, stage):
    """Reject misplaced uploads and templates for another defense stage."""
    from zipfile import BadZipFile
    from docx.opc.exceptions import PackageNotFoundError
    from lxml.etree import XMLSyntaxError
    try:
        rows = Document(path).tables[0].rows
        choices = [c.text.strip().lower() for c in dict.fromkeys(rows[5].cells)]
        return (len(rows) >= 31 and len(choices) == 7
                and [choices[i + 1] for i in (1, 3, 5) if choices[i]] == [stage]
                and 'datetime_defense' in rows[9].cells[-1].text
                and 'place_defense' in rows[10].cells[-1].text
                and 'Panel Evaluators' in rows[12].cells[0].text
                and 'Department Chair' in rows[30].cells[0].text)
    except (IndexError, KeyError, ValueError, OSError, BadZipFile, PackageNotFoundError, XMLSyntaxError):
        return False


def signature_strip(snapshot, width, height):
    """Composite ink over a rule at 360 dpi without changing the signed original."""
    scale = 5
    strip = Image.new('RGBA', (width * scale, height * scale))
    y = strip.height - 6 * scale
    ImageDraw.Draw(strip).line((0, y, strip.width, y), fill='#222222', width=3)
    if snapshot:
        if isinstance(snapshot, (bytes, memoryview)):
            data = bytes(snapshot)
        else:
            with snapshot.open('rb') as source:
                data = source.read()
        with Image.open(BytesIO(data)) as src:
            ink = ImageOps.exif_transpose(src).convert('RGBA')
        r, g, b, alpha = ink.split()
        paper = ImageChops.darker(ImageChops.darker(r, g), b)
        alpha = ImageChops.multiply(alpha, paper.point(lambda v: 0 if v >= 240 else 255))
        bounds = alpha.getbbox()
        if not bounds:
            raise ValueError('Empty signature')
        ink.putalpha(alpha)
        ink = ImageOps.contain(ink.crop(bounds), (strip.width - 40, strip.height - 8),
                               Image.Resampling.LANCZOS)
        strip.alpha_composite(ink, ((strip.width - ink.width) // 2, strip.height - ink.height - 4))
    buf = BytesIO()
    strip.save(buf, 'PNG')
    buf.seek(0)
    return buf


def paragraph(p, text='', size=10, bold=False, center=True):
    p.clear()
    if p._p.pPr is not None:
        p._p.remove(p._p.pPr)
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER if center else WD_ALIGN_PARAGRAPH.LEFT
    fmt = p.paragraph_format
    fmt.space_before = fmt.space_after = Pt(0)
    fmt.line_spacing = 1.0
    run = p.add_run(clean(text))
    run.font.name = 'Times New Roman'
    run.font.size = Pt(size)
    run.bold = bold
    return run


def picture(p, snapshot, width, height):
    paragraph(p, size=1).add_picture(signature_strip(snapshot, width, height), width=Pt(width))


def grid(cell, widths):
    cell.text = ''
    paragraph(cell.paragraphs[0], size=1)
    table = cell.add_table(rows=0, cols=len(widths))
    table.autofit = False
    for col, width in zip(table.columns, widths):
        col.width = Pt(width)
    paragraph(cell.paragraphs[-1], size=1)
    for p in cell.paragraphs:
        p.paragraph_format.line_spacing = Pt(2)
    return table


def roster_grid(cell, members, height, endorsement=False):
    table = grid(cell, (85, 210, 143))
    if not endorsement:
        for c, title in zip(table.add_row().cells, ('', 'Name', 'Signature')):
            paragraph(c.paragraphs[0], title, bold=True)
    for i, (role, name, snapshot) in enumerate(members, 1):
        row = table.add_row()
        row.height = Pt(height + 3)
        label, printed, signed = row.cells
        for c in row.cells:
            c.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.BOTTOM
        paragraph(label.paragraphs[0], 'Endorsed by\nAdviser:' if endorsement else f'{i}. {role}', center=False)
        p = printed.paragraphs[0]
        paragraph(p, name)
        border = OxmlElement('w:pBdr')
        line = OxmlElement('w:bottom')
        line.set(qn('w:val'), 'single')
        line.set(qn('w:sz'), '5')
        border.append(line)
        p._p.get_or_add_pPr().insert(0, border)
        for c in (label, printed):
            c.paragraphs[0].paragraph_format.space_after = Pt(6)
        picture(signed.paragraphs[0], snapshot, 130, height)


def approval(cell, heading, name, snapshot, designation):
    paragraph(cell.paragraphs[0], heading, bold=True)
    picture(cell.add_paragraph(), snapshot, 175, 40)
    paragraph(cell.add_paragraph(), name, bold=True)
    paragraph(cell.add_paragraph(), designation, size=9)


def layout(document, members, head, dean=None):
    table = document.tables[0]
    rows = list(table.rows)
    defense = dean is not None
    # Keep the original institutional header, research fields and stage boxes.
    start = 13 if defense else 5
    for row in rows[start:]:
        table._tbl.remove(row._tr)
    if defense:
        for i in (4, 6, 8, 11):
            table._tbl.remove(rows[i]._tr)
        proponents = rows[3].cells[-1]
        names = [clean(p.text.strip()) for p in proponents.paragraphs]
        proponents.text = ''
        paragraph(proponents.paragraphs[0], ', '.join(filter(None, names)), center=False)
    for i, row in enumerate(rows[:start]):
        if not i:
            continue
        for cell in dict.fromkeys(row.cells):
            for p in cell.paragraphs:
                fmt = p.paragraph_format
                fmt.space_before = Pt(0)
                fmt.space_after = Pt(5 if defense and i in (3, 5, 7, 10) else 0)
                fmt.line_spacing = 1.0
                for run in p.runs:
                    run.font.size = Pt(10.5 if p.text.strip() else 4)
    def section():
        cells = table.add_row().cells
        return cells[0].merge(cells[-1])

    height = min(35, 175 // len(members)) if defense else min(48, 250 // len(members))
    roster_grid(section(), members, height)
    if defense:
        table._tbl.append(rows[19]._tr)  # Documenter
        for cell in dict.fromkeys(rows[19].cells):
            for run in cell.paragraphs[0].runs:
                run.font.size = Pt(10.5)
        adviser = next(m for m in members if m[0] == 'Adviser')
        roster_grid(section(), [adviser], height, endorsement=True)
        left, right = grid(section(), (219, 219)).add_row().cells
        approval(left, 'Recommending Approval:', *head, rows[30].cells[0].text)
        approval(right, 'Approved:', *dean, rows[30].cells[-1].text)
    else:
        policy = next(p.text for p in rows[-1].cells[0].paragraphs if 'shall perform' in p.text)
        p = section().paragraphs[0]
        paragraph(p, policy, size=11, center=False)
        p.paragraph_format.space_before = p.paragraph_format.space_after = Pt(12)
        approval(section(), 'Approved:', *head, 'Name and Signature of Department Chair/Unit Coordinator')
