"""Layout shared by the institutional nomination and oral defense forms."""
from copy import deepcopy
from io import BytesIO

from docx import Document
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_LEADER, WD_TAB_ALIGNMENT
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
        return (len(rows) >= 31 and len(rows[0].cells) == 8 and len(choices) == 7
                and all(len(row._tr.tc_lst) == 2 for row in rows[13:18])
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


def _body_font(run):
    fonts = run._r.get_or_add_rPr().get_or_add_rFonts()
    for attr in ('asciiTheme', 'hAnsiTheme'):
        fonts.attrib.pop(qn('w:' + attr), None)
    run.font.name = 'Times New Roman'
    run.font.size = Pt(12)


def paragraph(p, text='', *, bold=False, center=True):
    p.clear()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER if center else WD_ALIGN_PARAGRAPH.LEFT
    fmt = p.paragraph_format
    fmt.space_before = fmt.space_after = Pt(0)
    fmt.line_spacing = 1.0
    run = p.add_run(clean(text))
    _body_font(run)
    run.underline = False
    run.bold = bold
    return run


def picture(p, snapshot, width, height):
    run = paragraph(p)
    # Word reserves the paragraph mark's descent even on an image-only line.
    # A 12pt mark shifts the image upwards and clips the top of the ink.
    props = p._p.get_or_add_pPr()
    for mark in props.findall(qn('w:rPr')):
        props.remove(mark)
    mark = OxmlElement('w:rPr')
    size = OxmlElement('w:sz')
    size.set(qn('w:val'), '2')
    mark.append(size)
    props.append(mark)
    run.font.size = Pt(1)
    p.paragraph_format.space_before = Pt(2)
    run.add_picture(signature_strip(snapshot, width, height), width=Pt(width))


def _rule(p, side='bottom'):
    border = OxmlElement('w:pBdr')
    line = OxmlElement('w:' + side)
    line.set(qn('w:val'), 'single')
    line.set(qn('w:sz'), '4')
    border.append(line)
    p._p.get_or_add_pPr().insert_element_before(border, 'w:spacing', 'w:ind', 'w:jc')


def _faculty_rows(rows, members, *, panel=False):
    from docx.table import _Row
    while len(rows) < len(members):
        clone = deepcopy(rows[-1]._tr)
        rows[-1]._tr.addnext(clone)
        rows.append(_Row(clone, rows[-1]._parent))
    height = 150 // len(rows)
    for i, (row, (_, name, snapshot)) in enumerate(zip(rows, members), 1):
        cells = list(dict.fromkeys(row.cells))
        if panel:
            number, printed, signed, role = cells
            paragraph(number.paragraphs[0], f'{i}.')
            for cell in (number, role):
                cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.BOTTOM
                cell.paragraphs[0].paragraph_format.space_after = Pt(6)
        else:
            label, printed, signed = cells
            label.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            name = f'{i}.  {name}'
        printed.vertical_alignment = signed.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.BOTTOM
        p = printed.paragraphs[0]
        paragraph(p, name, center=False)
        p.paragraph_format.space_after = Pt(6)
        if panel:
            p.paragraph_format.right_indent = Pt(16)
        _rule(p)
        picture(signed.paragraphs[0], snapshot, 108 if panel else 120, height)


def _defense_grid(table, rows):
    """Split two Word grid columns for signatures, retaining all other boundaries."""
    grid = table._tbl.tblGrid
    original = list(grid.gridCol_lst)
    splits = {0: 84, 5: 23}
    for row in rows:
        start = 0
        for cell in row._tr.tc_lst:
            end = start + cell.grid_span
            cell.grid_span += sum(start <= i < end for i in splits)
            start = end
    for i, width in splits.items():
        col = original[i]
        extra = deepcopy(col)
        extra.w = col.w - Pt(width)
        col.w = Pt(width)
        col.addnext(extra)
    for row in rows[13:18]:
        label, name = row._tr.tc_lst
        signed = row._tr.add_tc()
        start = 0
        for cell, end in ((label, 1), (name, 7), (signed, 10)):
            cell.grid_span = end - start
            cell.width = sum(col.w for col in grid.gridCol_lst[start:end])
            start = end
    props = table._tbl.tblPr
    for tag in ('tblBorders', 'tblCellMar'):
        for old in props.findall(qn('w:' + tag)):
            props.remove(old)
    borders = OxmlElement('w:tblBorders')
    for side in ('top', 'left', 'bottom', 'right', 'insideH', 'insideV'):
        edge = OxmlElement('w:' + side)
        edge.set(qn('w:val'), 'single')
        edge.set(qn('w:sz'), '4')
        borders.append(edge)
    props.insert_element_before(borders, 'w:tblLayout', 'w:tblLook')
    padding = OxmlElement('w:tblCellMar')
    for side in ('left', 'right'):
        margin = OxmlElement('w:' + side)
        margin.set(qn('w:w'), '50')
        margin.set(qn('w:type'), 'dxa')
        padding.append(margin)
    props.insert_element_before(padding, 'w:tblLook')


def _defense(table, members, head, dean):
    rows = list(table.rows)
    # Only discard the appended signature sheet and empty spacer rows.
    for row in rows[31:] + [rows[i] for i in (4, 6, 8, 11, 18, 20, 22, 25, 26, 28)]:
        table._tbl.remove(row._tr)
    _defense_grid(table, rows[:31])
    # Recover the space occupied by empty title paragraphs and the oversized
    # first field without changing the font or wrapping any printed labels.
    for p in rows[0].cells[0].paragraphs:
        if not p.text.strip():
            p.paragraph_format.line_spacing = Pt(8)
    rows[1].height = Pt(16)
    for cell in dict.fromkeys(rows[5].cells):
        for border in cell._tc.xpath('./w:tcPr/w:tcBorders'):
            border.getparent().remove(border)
        if cell.text.strip() == 'X':
            cell.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER
    for index in (1, 2, 3, 7, 9, 10, 19):
        cell = rows[index].cells[-1]
        for p in cell.paragraphs:
            if index == 3 and not p.text.strip() and len(cell.paragraphs) > 1:
                cell._tc.remove(p._p)
                continue
            for run in p.runs:
                run.underline = False
    for p in rows[3].cells[-1].paragraphs:
        _rule(p, 'between')
    for i in (21, 27):
        for cell in dict.fromkeys(rows[i].cells):
            for p in cell.paragraphs[1:]:
                if not p.text.strip():
                    cell._tc.remove(p._p)
    _faculty_rows(rows[13:18], members)
    for index, column, (name, signature) in (
        (23, 0, members[1][1:]), (29, 0, head), (29, -1, dean)
    ):
        p = rows[index].cells[column].paragraphs[0]
        picture(p.insert_paragraph_before(), signature, 182, 34)
        paragraph(p, name, bold=True)
        rows[index + 1].cells[column].paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER


def _nomination(table, members, head, proponents, lead):
    rows = list(table.rows)
    # Match the defense body while leaving the university header untouched.
    for row in rows:
        for cell in dict.fromkeys(row.cells):
            for p in cell.paragraphs:
                for run in p.runs:
                    if run.text.strip():
                        _body_font(run)
    # Word displays nonprinting gridlines for the template's borderless cells.
    # Give those edges a light dotted rule for PDF, keeping the solid field rules.
    for edge in table._tbl.xpath('./w:tr/w:tc/w:tcPr/w:tcBorders/*'):
        if edge.get(qn('w:val')) == 'nil':
            edge.set(qn('w:val'), 'dotted')
            edge.set(qn('w:sz'), '4')
            edge.set(qn('w:color'), '888888')
    fields = rows[3].cells[0].paragraphs
    names = ', '.join(name for field in proponents for name in field.splitlines() if name)
    for p, label, value, offset in ((fields[0], 'Research Proponents:', names, 139),
                                    (fields[2], 'Lead Researcher:', lead, 132)):
        label_run = paragraph(p, label, center=False)
        label_run.add_tab()
        p.paragraph_format.tab_stops.clear_all()
        p.paragraph_format.tab_stops.add_tab_stop(Pt(offset))
        # These two inline values wrap across the original full-width cell.
        run = p.add_run(value)
        _body_font(run)
        run.underline = True
    paragraph(fields[4], 'Nominated Faculty Members:\t\u00a0', center=False)
    stops = fields[4].paragraph_format.tab_stops
    stops.clear_all()
    stops.add_tab_stop(Pt(420), WD_TAB_ALIGNMENT.RIGHT, WD_TAB_LEADER.LINES)
    _faculty_rows(rows[6:11], members, panel=True)
    approval = rows[-1].cells[0].paragraphs
    # Keep the sign-off over the original left-hand designation, reserving
    # the template's blank signature space for the recorded ink.
    for i in (0, 3, 5, 9, 10):
        approval[i].paragraph_format.line_spacing = Pt(1)
    picture(approval[6], head[1], 182, 34)
    approval[6].alignment = WD_ALIGN_PARAGRAPH.LEFT
    paragraph(approval[7], head[0], bold=True, center=False)
    approval[8].alignment = WD_ALIGN_PARAGRAPH.LEFT


def layout(document, members, head, dean=None, *, proponents=(), lead=''):
    table = document.tables[0]
    if dean:
        _defense(table, members, head, dean)
    else:
        _nomination(table, members, head, proponents, lead)
    for p in document.paragraphs:
        if not p.text and not p._p.xpath('.//w:drawing'):
            p.paragraph_format.line_spacing = Pt(1)
            p.paragraph_format.space_after = Pt(0)
