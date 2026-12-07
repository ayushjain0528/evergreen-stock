"""Printable dispatch slip (A5 PDF)."""
import io
from reportlab.lib.pagesizes import A5
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib import colors
from reportlab.lib.units import mm


def _fmt(q):
    return ("%g" % round(q, 3))


def make_slip(load):
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A5, leftMargin=10 * mm, rightMargin=10 * mm, topMargin=10 * mm, bottomMargin=10 * mm)
    ss = getSampleStyleSheet()
    h = ParagraphStyle("h", parent=ss["Title"], fontSize=15, spaceAfter=2)
    sm = ParagraphStyle("s", parent=ss["Normal"], fontSize=9, leading=12)
    cell = ParagraphStyle("c", parent=ss["Normal"], fontSize=9, leading=11)
    story = [Paragraph("Evergreen Irrigation", h), Paragraph("<b>DISPATCH SLIP</b> &nbsp;&nbsp; No. %s" % load["ref"][:6].upper(), sm), Spacer(1, 3 * mm),
             Paragraph("<b>Date:</b> %s &nbsp;&nbsp;&nbsp; <b>Vehicle:</b> %s" % (load["date"], load["vehicle"]), sm)]
    drops = load.get("drops") or [(load.get("party", ""), load["lines"])]
    for n, (party, lines) in enumerate(drops, 1):
        story += [Spacer(1, 3 * mm), Paragraph("<b>%sCustomer / place:</b> %s" % (("Drop %d &nbsp; " % n) if len(drops) > 1 else "", (party or "-").replace("&", "&amp;")), sm), Spacer(1, 1.5 * mm)]
        data = [["#", "Item", "Qty", "Unit"]]; tot = 0.0
        for i, ln in enumerate(lines, 1):
            nm = (ln["brand"] + " | " if ln["brand"] and ln["brand"].lower() != "evergreen" else "") + ln["name"]
            data.append([str(i), Paragraph(nm.replace("&", "&amp;"), cell), _fmt(ln["qty"]), Paragraph(ln["unit"] + (("<br/><font size=7.5>(%s)</font>" % ln["bags"]) if ln.get("bags") else ""), cell)]); tot += ln["qty"]
        data.append(["", "Total quantity", _fmt(tot), ""])
        t = Table(data, colWidths=[8 * mm, 78 * mm, 18 * mm, 16 * mm], repeatRows=1)
        t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), .5, colors.black), ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#E8F5E9")), ("FONTSIZE", (0, 0), (-1, -1), 9),
                               ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTNAME", (1, -1), (2, -1), "Helvetica-Bold"), ("ALIGN", (2, 0), (2, -1), "RIGHT"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
        story += [t]
    if load.get("note"): story += [Spacer(1, 2 * mm), Paragraph("<b>Note:</b> %s" % load["note"], sm)]
    story += [Spacer(1, 14 * mm), Table([["Prepared by: %s" % load["user"], "Loaded by: _________", "Driver: _________", "Received by: _________"]],
                                        colWidths=[30 * mm, 32 * mm, 30 * mm, 32 * mm], style=[("FONTSIZE", (0, 0), (-1, -1), 7.5)])]
    doc.build(story)
    return buf.getvalue()


def make_history_pdf(item, unit, stock, rows, who, period, opening=None):
    """One item's movements as a clean A4 PDF to share in the group for confirmation.
    rows: list of dict(date, what, where, note, qty_in, qty_out, balance, void)."""
    from reportlab.lib.pagesizes import A4
    from datetime import datetime
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=10 * mm, rightMargin=10 * mm, topMargin=10 * mm, bottomMargin=12 * mm, title="Item history")
    ss = getSampleStyleSheet()
    h = ParagraphStyle("h", parent=ss["Title"], fontSize=15, spaceAfter=1, alignment=0)
    sm = ParagraphStyle("s", parent=ss["Normal"], fontSize=9, leading=12)
    cell = ParagraphStyle("c", parent=ss["Normal"], fontSize=8.5, leading=10.5)
    gray = ParagraphStyle("g", parent=cell, fontSize=7.5, leading=9, textColor=colors.HexColor("#666666"))
    esc = lambda s: str(s or "").replace("₹", "Rs ").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    tin = sum(r["qty_in"] or 0 for r in rows if not r["void"]); tout = sum(r["qty_out"] or 0 for r in rows if not r["void"])
    story = [Paragraph("Evergreen Irrigation", h), Paragraph("<b>ITEM HISTORY</b>", sm), Spacer(1, 2 * mm),
             Paragraph("<b>%s</b>" % esc(item), ParagraphStyle("i", parent=sm, fontSize=12, leading=15)),
             Paragraph("<b>In stock now: %s %s</b> &nbsp;&nbsp; Period: %s &nbsp;&nbsp; In: %s &nbsp; Out: %s" % (_fmt(stock), esc(unit), esc(period), _fmt(tin), _fmt(tout)), sm), Spacer(1, 3 * mm)]
    data = [["Date", "What", "Where / who", "In", "Out", "Balance"]]; style = []
    if opening is not None:
        data.append(["", Paragraph("<i>Balance before this period</i>", cell), "", "", "", _fmt(opening)])
    for r in rows:
        txt = esc(r["where"]) + (("<br/><font size=7.5 color='#666666'>%s</font>" % esc(r["note"])) if r.get("note") else "")
        if r["void"]: txt = "<strike>%s</strike> <b>CANCELLED</b>" % txt
        data.append([r["date"][5:] + "-" + r["date"][2:4] if False else r["date"][8:] + "/" + r["date"][5:7], Paragraph(esc(r["what"]), cell), Paragraph(txt, cell),
                     _fmt(r["qty_in"]) if r["qty_in"] else "", _fmt(r["qty_out"]) if r["qty_out"] else "", "" if r["void"] else _fmt(r["balance"])])
    for i, r in enumerate(rows, 2 if opening is not None else 1):
        if r["void"]: style.append(("TEXTCOLOR", (0, i), (-1, i), colors.HexColor("#999999")))
    t = Table(data, colWidths=[14 * mm, 28 * mm, 80 * mm, 20 * mm, 20 * mm, 24 * mm], repeatRows=1)
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), .4, colors.HexColor("#999999")), ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#E8F5E9")), ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                           ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("ALIGN", (3, 0), (-1, -1), "RIGHT"), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                           ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F7FAF8")])] + style))
    story += [t, Spacer(1, 4 * mm), Paragraph("Please check these lines and tell me what is wrong. Made by %s on %s." % (esc(who), datetime.now().strftime("%d/%m/%Y %H:%M")), gray)]

    def foot(canvas, d):
        canvas.saveState(); canvas.setFont("Helvetica", 7.5); canvas.setFillColor(colors.HexColor("#666666"))
        canvas.drawRightString(A4[0] - 10 * mm, 7 * mm, "Page %d" % d.page); canvas.restoreState()
    doc.build(story, onFirstPage=foot, onLaterPages=foot)
    return buf.getvalue()


def make_table_pdf(title, sub, headers, rows, num=(), widths=None, who=""):
    """Any list (To produce, pending orders ...) as a clean A4 PDF to download and share. Cells may hold 'line1\\nline2'."""
    from reportlab.lib.pagesizes import A4
    from datetime import datetime
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=10 * mm, rightMargin=10 * mm, topMargin=10 * mm, bottomMargin=12 * mm, title=title)
    ss = getSampleStyleSheet()
    h = ParagraphStyle("h", parent=ss["Title"], fontSize=15, spaceAfter=1, alignment=0)
    sm = ParagraphStyle("s", parent=ss["Normal"], fontSize=9, leading=12)
    cell = ParagraphStyle("c", parent=ss["Normal"], fontSize=8.5, leading=10.5)
    cellr = ParagraphStyle("cr", parent=cell, alignment=2)
    esc = lambda s: str(s or "").replace("₹", "Rs ").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    def mk(v, right):
        parts = str(v).split("\n"); t = esc(parts[0]) + "".join("<br/><font size=7.5 color='#666666'>%s</font>" % esc(p) for p in parts[1:])
        return Paragraph(t, cellr if right else cell)
    data = [[Paragraph("<b>%s</b>" % esc(x), cellr if i in num else cell) for i, x in enumerate(headers)]]
    for r in rows: data.append([mk(c, i in num) for i, c in enumerate(r)])
    tot = 182 * mm; n = len(headers)
    widths = widths or [tot * 0.36] + [tot * 0.64 / (n - 1)] * (n - 1)
    t = Table(data, colWidths=widths, repeatRows=1)
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), .4, colors.HexColor("#999999")), ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#E8F5E9")),
                           ("VALIGN", (0, 0), (-1, -1), "TOP"), ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F7FAF8")])]))
    gray = ParagraphStyle("g", parent=cell, fontSize=7.5, textColor=colors.HexColor("#666666"))
    story = [Paragraph("Evergreen Irrigation", h), Paragraph("<b>%s</b> &nbsp; %s" % (esc(title.upper()), esc(sub)), sm), Spacer(1, 3 * mm), t,
             Spacer(1, 4 * mm), Paragraph("Made by %s on %s." % (esc(who), datetime.now().strftime("%d/%m/%Y %H:%M")), gray)]
    def foot(canvas, d):
        canvas.saveState(); canvas.setFont("Helvetica", 7.5); canvas.setFillColor(colors.HexColor("#666666"))
        canvas.drawRightString(A4[0] - 10 * mm, 7 * mm, "Page %d" % d.page); canvas.restoreState()
    doc.build(story, onFirstPage=foot, onLaterPages=foot)
    return buf.getvalue()
