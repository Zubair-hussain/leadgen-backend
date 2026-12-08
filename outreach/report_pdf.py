"""The weekly report as a branded PDF (A4), in the Sightline look (sightaud.com).

Pure Python (reportlab): no images and no web fonts, so a report is about 5-25 KB, small enough that mail filters do
not distrust the attachment. The logo is drawn as vectors from the site's own icon. Page one carries the website
name, the score and what changed this week; the rest lists every finding with its exact evidence and a way to
verify it.

build_pdf() takes the view dict made by report_mail.weekly_view(); nothing here touches the database.
"""
import io
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (BaseDocTemplate, Flowable, Frame, KeepTogether, PageTemplate, Paragraph, Spacer,
                                Table, TableStyle)

from .report_theme import STATUS_COLORS, THEME, score_color

C = {name: colors.HexColor(value) for name, value in THEME.items() if value.startswith('#')}
PAGE_W, PAGE_H = A4
MARGIN = 18 * mm
SAFE = {'→': '->', '—': '-', '–': '-', '‘': "'", '’': "'", '“': '"', '”': '"',
        '…': '...', ' ': ' ', '•': '*', '✓': 'OK', '✕': 'X'}
MARK = {'pass': 'OK', 'warn': '!', 'fail': 'X'}


def clean(text):
    """The built-in PDF fonts cover Latin-1 only: map common symbols, replace anything else with '?'."""
    text = str(text if text is not None else '')
    for old, new in SAFE.items():
        text = text.replace(old, new)
    return text.encode('latin-1', 'replace').decode('latin-1')


def para(text, style):
    return Paragraph(escape(clean(text)), style)


def _style(name, font='Helvetica', size=9.5, leading=13.5, color=None, **kw):
    return ParagraphStyle(name, fontName=font, fontSize=size, leading=leading, textColor=color or C['ink'], **kw)


STYLES = {
    'body': _style('body'),
    'small': _style('small', size=8, leading=11, color=C['muted']),
    'title': _style('title', 'Helvetica-Bold', 26, 29),
    'site': _style('site', 'Helvetica-Bold', 13, 17, C['blue_btn']),
    'h2': _style('h2', 'Helvetica-Bold', 15, 19, spaceBefore=16, spaceAfter=6, keepWithNext=1),
    'h3': _style('h3', 'Helvetica-Bold', 10, 14, C['blue_btn'], spaceBefore=11, spaceAfter=4, keepWithNext=1),
    'check': _style('check', 'Helvetica-Bold', 10, 13.5),
    'label': _style('label', 'Helvetica-Bold', 6.8, 10, C['muted'], spaceBefore=6),
    'code': _style('code', 'Courier', 8, 10.5),
}


def draw_logo(canvas, x, y, size):
    """The Sightline icon (sightaud.com/assets/icon.svg) as vectors: dark rounded square, blue audit ring, white
    check and magnifier handle. (x, y) is the bottom-left corner."""
    unit = size / 1024.0

    def px(value):
        return value * unit

    canvas.saveState()
    canvas.setFillColor(C['ink2'])
    canvas.roundRect(x + px(64), y + px(64), px(896), px(896), px(200), stroke=0, fill=1)
    canvas.setFillColor(colors.HexColor('#000000'))
    canvas.roundRect(x + px(64), y + px(64), px(896), px(448), px(200), stroke=0, fill=1)
    cx, cy, radius = x + px(470), y + size - px(470), px(230)
    canvas.setLineWidth(px(56))
    canvas.setStrokeColor(C['track'])
    canvas.circle(cx, cy, radius, stroke=1, fill=0)
    canvas.setStrokeColor(C['blue'])
    canvas.setLineCap(1)
    canvas.arc(cx - radius, cy - radius, cx + radius, cy + radius, startAng=90, extent=-270)
    canvas.setStrokeColor(colors.white)
    canvas.setLineWidth(px(72))
    canvas.line(x + px(640), y + size - px(640), x + px(800), y + size - px(800))
    canvas.setLineWidth(px(52))
    canvas.setLineJoin(1)
    path = canvas.beginPath()
    path.moveTo(x + px(385), y + size - px(478))
    path.lineTo(x + px(445), y + size - px(538))
    path.lineTo(x + px(565), y + size - px(410))
    canvas.drawPath(path, stroke=1, fill=0)
    canvas.restoreState()


class ScoreRing(Flowable):
    """The score as a ring in the status colour (green from 80, amber from 55, red below)."""

    def __init__(self, score, size=34 * mm):
        super().__init__()
        self.score, self.size = score, size
        self.width = self.height = size

    def draw(self):
        canvas, size, pad = self.canv, self.size, 4 * mm
        canvas.setLineWidth(7)
        canvas.setStrokeColor(C['line'])
        canvas.circle(size / 2, size / 2, size / 2 - pad, stroke=1, fill=0)
        canvas.setStrokeColor(colors.HexColor(score_color(self.score)))
        canvas.setLineCap(1)
        canvas.arc(pad, pad, size - pad, size - pad, startAng=90, extent=-3.6 * max(1, self.score))
        canvas.setFillColor(C['ink'])
        canvas.setFont('Helvetica-Bold', 26)
        canvas.drawCentredString(size / 2, size / 2 - 2, str(self.score))
        canvas.setFont('Helvetica', 6.5)
        canvas.setFillColor(C['muted'])
        canvas.drawCentredString(size / 2, size / 2 - 12, 'OUT OF 100')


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
            canvas.setFillColor(C['ink'])
            canvas.setFont('Helvetica', 9)
            canvas.drawString(0, y, clean(cat['name']))
            canvas.setFillColor(C['line'])
            canvas.roundRect(bar_x, y - 0.5 * mm, bar_w, 3 * mm, 1.5 * mm, stroke=0, fill=1)
            canvas.setFillColor(colors.HexColor(score_color(cat['score'])))
            canvas.roundRect(bar_x, y - 0.5 * mm, max(2 * mm, bar_w * cat['score'] / 100), 3 * mm, 1.5 * mm,
                             stroke=0, fill=1)
            canvas.setFillColor(C['muted'])
            canvas.setFont('Helvetica-Bold', 8.5)
            canvas.drawRightString(self.width, y, f"{cat['score']}/100")


def chip(status):
    text, tint, _solid = STATUS_COLORS[status]
    return Table([[MARK[status]]], colWidths=[8 * mm], rowHeights=[5.5 * mm], style=TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor(tint)), ('TEXTCOLOR', (0, 0), (-1, -1), colors.HexColor(text)),
        ('FONTNAME', (0, 0), (-1, -1), 'Helvetica-Bold'), ('FONTSIZE', (0, 0), (-1, -1), 7),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'), ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('ROUNDEDCORNERS', [3, 3, 3, 3])]))


def evidence_box(text, width):
    return Table([[para(text, STYLES['code'])]], colWidths=[width], style=TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), C['surface']), ('LINEBEFORE', (0, 0), (0, -1), 2.2, C['blue']),
        ('LEFTPADDING', (0, 0), (-1, -1), 7), ('RIGHTPADDING', (0, 0), (-1, -1), 6),
        ('TOPPADDING', (0, 0), (-1, -1), 4), ('BOTTOMPADDING', (0, 0), (-1, -1), 4)]))


def finding(check, width):
    """One failing or amber check with its evidence, why it matters, the fix and how to verify it."""
    head = Table([[chip(check['status']), para(check['title'], STYLES['check'])]],
                 colWidths=[11 * mm, width - 11 * mm],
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


def bullets(title, items, empty, status):
    color = STATUS_COLORS[status][2]
    out = [para(title, STYLES['h3'])]
    if not items:
        out.append(para(empty, STYLES['small']))
    for item in items:
        out.append(Paragraph(f'<font color="{color}">&#9679;</font>&nbsp;&nbsp;{escape(clean(item))}', STYLES['body']))
    return out


def decorate(view):
    """The black header band with the logo, and the footer, on every page."""
    brand = clean(view['brand'])

    def draw(canvas, doc):
        band = 22 * mm
        canvas.saveState()
        path = canvas.beginPath()
        path.rect(0, PAGE_H - band, PAGE_W, band)
        canvas.clipPath(path, stroke=0, fill=0)
        canvas.linearGradient(0, PAGE_H - band, 0, PAGE_H, (C['ink2'], C['black']), extend=False)
        canvas.restoreState()
        canvas.saveState()
        draw_logo(canvas, MARGIN, PAGE_H - band + 4 * mm, 14 * mm)
        canvas.setFillColor(colors.white)
        canvas.setFont('Helvetica-Bold', 15)
        canvas.drawString(MARGIN + 17 * mm, PAGE_H - 13 * mm, brand)
        canvas.setFillColor(C['faint'])
        canvas.setFont('Helvetica', 7.5)
        canvas.drawRightString(PAGE_W - MARGIN, PAGE_H - 12.5 * mm, 'WEEKLY WEBSITE REPORT')
        canvas.setStrokeColor(C['blue'])
        canvas.setLineWidth(1)
        canvas.line(0, PAGE_H - band, PAGE_W, PAGE_H - band)
        canvas.setStrokeColor(C['line'])
        canvas.setLineWidth(0.5)
        canvas.line(MARGIN, 14 * mm, PAGE_W - MARGIN, 14 * mm)
        canvas.setFillColor(C['muted'])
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
        Paragraph(f'<link href="{escape(view["url"])}">{escape(clean(view["site"]))}</link>', STYLES['site']),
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
                         [f"{c['title']}: {c['evidence']}" for c in view['new']], 'Everything checked passes.', 'fail')
    else:
        story += bullets(f"New this week ({len(view['new'])})", [f"{c['title']}: {c['evidence']}" for c in view['new']],
                         'No new issues this week.', 'fail')
        story += bullets(f"Fixed since last week ({len(view['fixed'])})", view['fixed'],
                         'Nothing was fixed since the last report.', 'pass')
        story += bullets(f"Still open ({len(view['open'])})", [c['title'] for c in view['open']],
                         'Nothing else is open.', 'warn')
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
        Table([[para(f"Reply to the email this report came with and {view['signoff']} will go through the findings "
                     f"with you. You can run your own audit any time at {view['site_url']}.", STYLES['body'])]],
              colWidths=[width], style=TableStyle([
                  ('BACKGROUND', (0, 0), (-1, -1), C['surface']), ('ROUNDEDCORNERS', [6, 6, 6, 6]),
                  ('LEFTPADDING', (0, 0), (-1, -1), 10), ('RIGHTPADDING', (0, 0), (-1, -1), 10),
                  ('TOPPADDING', (0, 0), (-1, -1), 9), ('BOTTOMPADDING', (0, 0), (-1, -1), 9)]))]))
    doc.build(story)
    return buffer.getvalue()
