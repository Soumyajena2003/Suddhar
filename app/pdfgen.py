"""Monthly 'Mistake Notebook' PDF. Plain Latin text only (AI is told to avoid symbols)."""
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (HRFlowable, KeepTogether, ListFlowable, ListItem, Paragraph,
                                SimpleDocTemplate, Spacer, Table, TableStyle)

GREEN = colors.HexColor("#0f6b4f")
INK = colors.HexColor("#1b2420")
MUTED = colors.HexColor("#5b6b63")
STATUS_LABEL = {"mastered": "Mastered", "learning": "In progress", "shaky": "Still shaky"}


def _t(s: str) -> str:
    """Latin-1 safe + XML-escaped for reportlab Paragraphs."""
    return escape((s or "").encode("latin-1", "replace").decode("latin-1"))


def build_notebook_pdf(student: str, month_label: str, stats: dict, topics: list[dict], app_name: str) -> bytes:
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm,
                            topMargin=16 * mm, bottomMargin=16 * mm, title=f"{app_name} Mistake Notebook {month_label}")
    ss = getSampleStyleSheet()
    h1 = ParagraphStyle("h1", parent=ss["Title"], textColor=GREEN, fontSize=22, alignment=0, spaceAfter=2)
    sub = ParagraphStyle("sub", parent=ss["Normal"], textColor=MUTED, fontSize=10, spaceAfter=10)
    h2 = ParagraphStyle("h2", parent=ss["Heading2"], textColor=INK, fontSize=14, spaceBefore=12, spaceAfter=4)
    h3 = ParagraphStyle("h3", parent=ss["Heading3"], textColor=GREEN, fontSize=11.5, spaceBefore=8, spaceAfter=1)
    body = ParagraphStyle("body", parent=ss["Normal"], fontSize=9.5, leading=13, textColor=INK)
    small = ParagraphStyle("small", parent=body, fontSize=8.5, leading=11, textColor=MUTED)
    mono = ParagraphStyle("mono", parent=body, fontName="Courier", fontSize=9, leading=12)

    story = [
        Paragraph(_t("My Mistake Notebook"), h1),
        Paragraph(_t(f"{student} - {month_label}"), sub),
    ]

    cells = [
        [str(stats["tests"]), str(stats["mistakes"]), str(stats["repeat_topics"]), str(stats["mastered"])],
        ["tests uploaded", "mistakes studied", "concepts slipped on again", "concepts mastered"],
    ]
    t = Table(cells, colWidths=[43 * mm] * 4)
    t.setStyle(TableStyle([
        ("FONTSIZE", (0, 0), (-1, 0), 18), ("TEXTCOLOR", (0, 0), (-1, 0), GREEN),
        ("FONTSIZE", (0, 1), (-1, 1), 8), ("TEXTCOLOR", (0, 1), (-1, 1), MUTED),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"), ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#cfd9d3")),
        ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#e1e8e4")),
        ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story += [t, Spacer(1, 6)]

    repeat = [x for x in topics if x["repeat_count"] > 0]
    if repeat:
        story.append(Paragraph("Repeat offenders", h2))
        story.append(Paragraph(_t("These concepts cost you marks more than once. Revise them first."), small))
        story.append(ListFlowable(
            [ListItem(Paragraph(_t(f"{x['concept']} ({x['chapter']})"), body)) for x in repeat[:8]],
            bulletType="bullet", leftIndent=12))

    for subject in ("Physics", "Chemistry", "Biology"):
        subject_topics = [x for x in topics if x["subject"] == subject]
        if not subject_topics:
            continue
        story.append(Paragraph(_t(subject), h2))
        story.append(HRFlowable(width="100%", thickness=0.6, color=GREEN, spaceAfter=2))
        current = None
        for x in subject_topics:
            if x["chapter"] != current:
                current = x["chapter"]
                story.append(Paragraph(_t(current), ParagraphStyle("ch", parent=body, fontName="Helvetica-Bold",
                                                                     fontSize=10.5, spaceBefore=8, textColor=INK)))
            block = [Paragraph(_t(f"{x['concept']}  [{STATUS_LABEL.get(x['status'], x['status'])}]"), h3)]
            if x["causes"]:
                block.append(Paragraph(_t("Why you lost marks: " + ", ".join(x["causes"])), small))
            if x["key_points"]:
                block.append(ListFlowable([ListItem(Paragraph(_t(p), body)) for p in x["key_points"]],
                                          bulletType="bullet", leftIndent=12))
            for f in x["formulas"]:
                block.append(Paragraph(_t(f), mono))
            if x["tip"]:
                block.append(Paragraph(_t("Tip: " + x["tip"]), ParagraphStyle("tip", parent=body, textColor=GREEN)))
            for ms in x["mistake_lines"][:3]:
                block.append(Paragraph(_t(ms), small))
            story.append(KeepTogether(block))

    if not topics:
        story.append(Paragraph(_t("No mistakes recorded this month yet."), body))

    def footer(canvas, d):
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(MUTED)
        canvas.drawString(18 * mm, 9 * mm, _t(f"{app_name} - AI-generated notes. Check formulas against your NCERT/teacher."))
        canvas.drawRightString(A4[0] - 18 * mm, 9 * mm, f"Page {d.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()
