"""The weekly report as a branded PDF (A4), in the same look as the ZH. emails and the audit page.

Pure Python (reportlab), no images and no web fonts, so a report is about 10-25 KB: small enough that mail
filters do not distrust the attachment. Page one carries the website name, the score and what changed this week;
the rest lists every finding with its exact evidence and a way to verify it.

build_pdf() takes the view dict made by report_mail.weekly_view(); nothing here touches the database.
"""
import io
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.platypus import (BaseDocTemplate, Flowable, Frame, KeepTogether, PageTemplate, Paragraph, Spacer,
                                Table, TableStyle)

INK = colors.HexColor('#0a0a0a')
INK2 = colors.HexColor('#3d0b10')
RED = colors.HexColor('#C8141E')
GOOD = colors.HexColor('#1f9d55')
WARN = colors.HexColor('#c98a00')
BAD = colors.HexColor('#c0262d')
MUTED = colors.HexColor('#6b6560')
PAPER = colors.HexColor('#f6f4f0')
LINE = colors.HexColor('#e3ded7')
STATUS = {'pass': GOOD, 'warn': WARN, 'fail': BAD}
MARK = {'pass': 'OK', 'warn': '!', 'fail': 'X'}
PAGE_W, PAGE_H = A4
MARGIN = 18 * mm
SAFE = {'→': '->', '—': '-', '–': '-', '‘': "'", '’': "'", '“': '"', '”': '"',
        '…': '...', ' ': ' ', '•': '*', '✓': 'OK', '✕': 'X'}


def clean(text):
    """The built-in PDF fonts cover Latin-1 only: map common symbols, replace anything else with '?'."""
    text = str(text if text is not None else '')
    for old, new in SAFE.items():
        text = text.replace(old, new)
    return text.encode('latin-1', 'replace').decode('latin-1')


def para(text, style):
    return Paragraph(escape(clean(text)), style)


STYLES = {
    'body': ParagraphStyle('body', fontName='Helvetica', fontSize=9.5, leading=13.5, textColor=INK),
    'small': ParagraphStyle('small', fontName='Helvetica', fontSize=8, leading=11, textColor=MUTED),
    'title': ParagraphStyle('title', fontName='Times-Italic', fontSize=30, leading=33, textColor=INK),
    'site': ParagraphStyle('site', fontName='Helvetica-Bold', fontSize=13, leading=17, textColor=INK),
    'h2': ParagraphStyle('h2', fontName='Times-Italic', fontSize=19, leading=23, textColor=INK, spaceBefore=14,
                         spaceAfter=6, keepWithNext=1),
    'h3': ParagraphStyle('h3', fontName='Helvetica-Bold', fontSize=10.5, leading=14, textColor=RED, spaceBefore=10,
                         spaceAfter=4, keepWithNext=1),
    'check': ParagraphStyle('check', fontName='Helvetica-Bold', fontSize=10, leading=13.5, textColor=INK),
    'label': ParagraphStyle('label', fontName='Helvetica-Bold', fontSize=7, leading=10, textColor=MUTED,
                            spaceBefore=5),
    'code': ParagraphStyle('code', fontName='Courier', fontSize=8, leading=10.5, textColor=INK),
}


class ScoreRing(Flowable):
    """The score as a ring: green, amber or red by how high it is."""

    def __init__(self, score, size=34 * mm):
        super().__init__()
        self.score, self.size = score, size
        self.width = self.height = size

    def draw(self):
        canvas, size = self.canv, self.size
        color = GOOD if self.score >= 80 else (WARN if self.score >= 55 else BAD)
        pad = 4 * mm
        canvas.setLineWidth(7)
        canvas.setStrokeColor(LINE)
        canvas.circle(size / 2, size / 2, size / 2 - pad, stroke=1, fill=0)
        canvas.setStrokeColor(color)
        canvas.setLineCap(1)
        canvas.arc(pad, pad, size - pad, size - pad, startAng=90, extent=-3.6 * max(1, self.score))
        canvas.setFillColor(INK)
        canvas.setFont('Times-Italic', 30)
        canvas.drawCentredString(size / 2, size / 2 - 3, str(self.score))
        canvas.setFont('Helvetica', 6.5)
        canvas.setFillColor(MUTED)
        canvas.drawCentredString(size / 2, size / 2 - 13, 'OUT OF 100')


class CategoryBars(Flowable):
    """One line per category: name, bar, score."""

    def __init__(self, categories, width):
        super().__init__()
        self.categories, self.width = categories, width
        self.row = 8 * mm
        self.height = self.row * max(1, len(categories))

    def draw(self):
        canvas = self.canv
        bar_x, bar_w = 48 * mm, self.width - 48 * mm - 16 * mm
        for index, cat in enumerate(self.categories):
            y = self.height - (index + 1) * self.row + 2 * mm
            canvas.setFillColor(INK)
            canvas.setFont('Helvetica', 9)
            canvas.drawString(0, y, clean(cat['name']))
            canvas.setFillColor(LINE)
            canvas.roundRect(bar_x, y - 0.5 * mm, bar_w, 3 * mm, 1.5 * mm, stroke=0, fill=1)
            score = cat['score']
            canvas.setFillColor(GOOD if score >= 80 else (WARN if score >= 55 else BAD))
            canvas.roundRect(bar_x, y - 0.5 * mm, max(2 * mm, bar_w * score / 100), 3 * mm, 1.5 * mm, stroke=0, fill=1)
            canvas.setFillColor(MUTED)
            canvas.setFont('Helvetica-Bold', 8.5)
            canvas.drawRightString(self.width, y, f'{score}/100')


def chip(status):
    return Table([[MARK[status]]], colWidths=[8 * mm], rowHeights=[6 * mm], style=TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), STATUS[status]), ('TEXTCOLOR', (0, 0), (-1, -1), colors.white),
        ('FONTNAME', (0, 0), (-1, -1), 'Helvetica-Bold'), ('FONTSIZE', (0, 0), (-1, -1), 7),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'), ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('ROUNDEDCORNERS', [3, 3, 3, 3])]))


def evidence_box(text, width):
    box = Table([[para(text, STYLES['code'])]], colWidths=[width], style=TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), PAPER), ('LINEBEFORE', (0, 0), (0, -1), 2.2, RED),
        ('LEFTPADDING', (0, 0), (-1, -1), 7), ('RIGHTPADDING', (0, 0), (-1, -1), 6),
        ('TOPPADDING', (0, 0), (-1, -1), 4), ('BOTTOMPADDING', (0, 0), (-1, -1), 4)]))
    return box


def finding(check, width):
    """One failing or amber check with its evidence, why it matters, the fix and how to verify it."""
    inner = width - 11 * mm
    head = Table([[chip(check['status']), para(check['title'], STYLES['check'])]], colWidths=[11 * mm, inner],
                 style=TableStyle([('VALIGN', (0, 0), (-1, -1), 'MIDDLE'), ('LEFTPADDING', (0, 0), (-1, -1), 0),
                                   ('BOTTOMPADDING', (0, 0), (-1, -1), 2)]))
    rows = [head, para('EVIDENCE', STYLES['label']), evidence_box(check['evidence'], width)]
    if check.get('why'):
        rows += [para('WHY IT MATTERS', STYLES['label']), para(check['why'], STYLES['body'])]
    if check.get('fix'):
        rows += [para('HOW TO FIX IT', STYLES['label']), para(check['fix'], STYLES['body'])]
    if check.get('verify'):
        rows += [para('CHECK IT YOURSELF', STYLES['label']), evidence_box(check['verify'], width)]
    rows.append(Spacer(1, 9))
    return KeepTogether(rows)


def bullets(title, items, empty, color):
    out = [para(title, STYLES['h3'])]
    if not items:
        out.append(para(empty, STYLES['small']))
    for item in items:
        out.append(Paragraph(f'<font color="{color.hexval().replace("0x", "#")}">&#9632;</font>&nbsp;&nbsp;'
                             f'{escape(clean(item))}', STYLES['body']))
    return out


def decorate(view):
    """Header band and footer for every page."""
    brand = clean(view['brand'])

    def draw(canvas, doc):
        canvas.saveState()
        band = 22 * mm
        path = canvas.beginPath()
        path.rect(0, PAGE_H - band, PAGE_W, band)
        canvas.clipPath(path, stroke=0, fill=0)
        canvas.linearGradient(0, PAGE_H - band, PAGE_W, PAGE_H, (INK, INK2), extend=False)
        canvas.restoreState()
        canvas.saveState()
        canvas.setFillColor(colors.HexColor('#F5F4F0'))
        canvas.setFont('Times-Italic', 25)
        canvas.drawString(MARGIN, PAGE_H - 14.5 * mm, brand)
        width = stringWidth(brand, 'Times-Italic', 25)
        canvas.setFillColor(RED)
        canvas.drawString(MARGIN + width + 0.5, PAGE_H - 14.5 * mm, '.')
        canvas.setFillColor(colors.HexColor('#a39f9a'))
        canvas.setFont('Helvetica', 7.5)
        canvas.drawRightString(PAGE_W - MARGIN, PAGE_H - 13 * mm, 'WEEKLY WEBSITE REPORT')
        canvas.setStrokeColor(RED)
        canvas.setLineWidth(1.2)
        canvas.line(0, PAGE_H - band, PAGE_W, PAGE_H - band)
        canvas.setStrokeColor(LINE)
        canvas.setLineWidth(0.5)
        canvas.line(MARGIN, 14 * mm, PAGE_W - MARGIN, 14 * mm)
        canvas.setFillColor(MUTED)
        canvas.setFont('Helvetica', 7)
        canvas.drawString(MARGIN, 9.5 * mm, clean(f"Read-only public check of {view['site']}, {view['checked']}. "
                                                   "It only requests public pages."))
        canvas.drawRightString(PAGE_W - MARGIN, 9.5 * mm, f'Page {doc.page}')
        canvas.restoreState()
    return draw


def build_pdf(view):
    """The report as PDF bytes. `view` comes from report_mail.weekly_view()."""
    buffer = io.BytesIO()
    doc = BaseDocTemplate(buffer, pagesize=A4, leftMargin=MARGIN, rightMargin=MARGIN, topMargin=30 * mm,
                          bottomMargin=20 * mm, title=clean(f"{view['site']} weekly report"),
                          author=clean(view['brand']), subject='Weekly website report')
    width = PAGE_W - 2 * MARGIN
    doc.addPageTemplates([PageTemplate(id='report', frames=[Frame(MARGIN, 20 * mm, width, PAGE_H - 50 * mm,
                                                                  leftPadding=0, rightPadding=0, topPadding=0,
                                                                  bottomPadding=0)], onPage=decorate(view))])
    counts = view['counts']
    story = [
        para('Weekly website report', STYLES['title']),
        Spacer(1, 4),
        Paragraph(f'<link href="{escape(view["url"])}" color="#C8141E">{escape(clean(view["site"]))}</link>',
                  STYLES['site']),
        para(f"Week ending {view['week_ending']}  |  {view['url']}", STYLES['small']),
        Spacer(1, 10),
    ]
    summary = [para(view['intro'], STYLES['body']), Spacer(1, 5),
               para(f"{counts['fail']} to fix   |   {counts['warn']} to improve   |   {counts['pass']} already good",
                    STYLES['small'])]
    story.append(Table([[ScoreRing(view['score']), summary]], colWidths=[40 * mm, width - 40 * mm],
                       style=TableStyle([('VALIGN', (0, 0), (-1, -1), 'MIDDLE'), ('LEFTPADDING', (0, 0), (-1, -1), 0)])))
    story.append(Spacer(1, 6))
    if view['first']:
        story += bullets(f"Found in this first check ({len(view['new'])})",
                         [f"{c['title']}: {c['evidence']}" for c in view['new']],
                         'Everything checked passes.', BAD)
    else:
        story += bullets(f"New this week ({len(view['new'])})", [f"{c['title']}: {c['evidence']}" for c in view['new']],
                         'No new issues this week.', BAD)
        story += bullets(f"Fixed since last week ({len(view['fixed'])})", view['fixed'],
                         'Nothing was fixed since the last report.', GOOD)
        story += bullets(f"Still open ({len(view['open'])})", [c['title'] for c in view['open']],
                         'Nothing else is open.', WARN)
    story += [para('Scores by area', STYLES['h2']), CategoryBars(view['categories'], width)]
    story.append(para('Findings, with the evidence', STYLES['h2']))
    for cat in view['categories']:
        story.append(para(f"{cat['name']}  ({cat['score']}/100)", STYLES['h3']))
        ordered = sorted(cat['checks'], key=lambda c: {'fail': 0, 'warn': 1, 'pass': 2}[c['status']])
        for check in (c for c in ordered if c['status'] != 'pass'):
            story.append(finding(check, width))
        good = [c['title'] for c in ordered if c['status'] == 'pass']
        if good:
            story.append(para('Already good: ' + '; '.join(good) + '.', STYLES['small']))
            story.append(Spacer(1, 6))
    story.append(KeepTogether([
        para('Want these fixed?', STYLES['h2']),
        para(f"Reply to the email this report came with and {view['signoff']} will go through the findings with "
             f"you. You can also book a 15 minute call: {view['booking_url']}", STYLES['body'])]))
    doc.build(story)
    return buffer.getvalue()
