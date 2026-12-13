"""Формирование табличных документов для печати и скачивания."""

import os
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape


@lru_cache
def _register_fonts():
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    windows_fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    candidates = (
        (windows_fonts / "arial.ttf", windows_fonts / "arialbd.ttf"),
        (windows_fonts / "segoeui.ttf", windows_fonts / "segoeuib.ttf"),
        # шрифт в составе проекта — для сервера Render, где нет шрифтов Windows
        (Path(__file__).resolve().parent.parent / "fonts" / "DejaVuSans.ttf",
         Path(__file__).resolve().parent.parent / "fonts" / "DejaVuSans-Bold.ttf"),
        (Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
         Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")),
        (Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf"),
         Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf")),
        (Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
         Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf")),
    )
    for regular, bold in candidates:
        if regular.is_file() and bold.is_file():
            pdfmetrics.registerFont(TTFont("WarehouseRegular", str(regular)))
            pdfmetrics.registerFont(TTFont("WarehouseBold", str(bold)))
            return
    raise RuntimeError("Для PDF необходим шрифт Arial, Segoe UI, DejaVu Sans или Liberation Sans.")


def table_pdf(title, headers, rows, *, details=(), column_widths=None, right_aligned=(),
              landscape_page=False, footer=()):
    """Вернуть PDF с повторяющейся на каждой странице шапкой таблицы."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, Spacer, TableStyle

    _register_fonts()
    result = BytesIO()
    document = SimpleDocTemplate(
        result, pagesize=landscape(A4) if landscape_page else A4, title=title,
        leftMargin=34, rightMargin=34, topMargin=34, bottomMargin=37,
    )
    normal = ParagraphStyle("WarehouseText", fontName="WarehouseRegular", fontSize=9, leading=12)
    numeric = ParagraphStyle("WarehouseNumber", parent=normal, alignment=TA_RIGHT)
    header = ParagraphStyle(
        "WarehouseHeader", parent=normal, fontName="WarehouseBold", textColor=colors.white,
    )
    heading = ParagraphStyle(
        "WarehouseTitle", parent=normal, fontName="WarehouseBold", fontSize=17, leading=22, spaceAfter=9,
    )

    def paragraph(value, style=normal):
        value = "" if value is None else str(value)
        return Paragraph(escape(value).replace("\n", "<br/>"), style)

    table_rows = [[paragraph(label, header) for label in headers]]
    table_rows.extend(
        [paragraph(value, numeric if index in right_aligned else normal) for index, value in enumerate(row)]
        for row in rows
    )
    fractions = column_widths or [1 / len(headers)] * len(headers)
    frame_width = document.width - 12
    table = LongTable(table_rows, colWidths=[frame_width * fraction for fraction in fractions], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#262B3D")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F5F6FA")]),
        ("LINEBELOW", (0, 0), (-1, 0), 0.8, colors.HexColor("#E8576B")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))

    def page_number(canvas, doc):
        canvas.setFont("WarehouseRegular", 8)
        canvas.setFillColor(colors.HexColor("#535B6E"))
        from django.conf import settings

        canvas.drawString(doc.leftMargin + 6, 22, f"{settings.STORE_NAME} · Складская логистика")
        canvas.drawRightString(doc.pagesize[0] - doc.rightMargin - 6, 22, f"Страница {doc.page}")

    story = [paragraph(title, heading)]
    story.extend(paragraph(line) for line in details)
    story.extend([Spacer(1, 12), table])
    if footer:
        story.append(Spacer(1, 12))
        story.extend(paragraph(line) for line in footer)
    document.build(story, onFirstPage=page_number, onLaterPages=page_number)
    return result.getvalue()


def table_xlsx(title, headers, rows, *, details=(), money_columns=(), sheet_title="Отчёт"):
    """Вернуть книгу Excel: заголовок, пояснения, таблица с закреплённой шапкой и автофильтром."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = sheet_title[:31]
    last = get_column_letter(len(headers))
    sheet.merge_cells(f"A1:{last}1")
    sheet["A1"] = title
    sheet["A1"].font = Font(size=15, bold=True, color="262B3D")
    for i, text in enumerate(details, start=2):
        sheet.merge_cells(f"A{i}:{last}{i}")
        sheet[f"A{i}"] = text
    sheet.append([])
    sheet.append(list(headers))
    header_row = sheet.max_row
    for cell in sheet[header_row]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="262B3D")
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    for row in rows:
        sheet.append(list(row))
        for col in money_columns:
            sheet.cell(row=sheet.max_row, column=col + 1).number_format = "#,##0.00"
    sheet.freeze_panes = sheet.cell(row=header_row + 1, column=1)
    sheet.auto_filter.ref = f"A{header_row}:{last}{sheet.max_row}"
    for index, header in enumerate(headers, start=1):
        values = [str(header)] + [str(r[index - 1]) for r in rows]
        sheet.column_dimensions[get_column_letter(index)].width = min(max(len(v) for v in values) + 3, 48)
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
