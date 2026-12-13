"""Отчёты склада: просмотр и выгрузка в Excel и PDF."""
from io import BytesIO

from django.http import FileResponse, Http404
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from .services import reports
from .services.export_files import table_pdf, table_xlsx
from .views import MANAGE, role_required

XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
FILE_NAMES = {"abc": "ABC-анализ", "stock": "Остатки_по_категориям", "suppliers": "Поставщики",
              "moves": "Движение_товаров"}


def _params(request):
    report = request.GET.get("report", "abc")
    if report not in reports.REPORTS:
        report = "abc"
    try:
        days = int(request.GET.get("days", 90))
    except ValueError:
        days = 90
    if days not in reports.PERIODS:
        days = 90
    return report, days


@role_required(*MANAGE)
def report_page(request):
    report, days = _params(request)
    data = reports.build(report, days)
    return render(request, "warehouse/reports.html", {
        "report": report, "days": days, "data": data, "reports": reports.REPORTS, "periods": reports.PERIODS,
        "stock_value": reports.stock_value(),
    })


def _pdf_cell(value):
    if isinstance(value, float):
        return f"{value:.1f}".replace(".", ",")
    if hasattr(value, "quantize"):
        return f"{value:,.2f}".replace(",", " ").replace(".", ",")
    return value


@require_GET
@role_required(*MANAGE)
def report_export(request, fmt):
    if fmt not in {"xlsx", "pdf"}:
        raise Http404
    report, days = _params(request)
    data = reports.build(report, days)
    title = reports.REPORTS[report]
    filename = f"{FILE_NAMES[report]}_{timezone.localdate():%Y-%m-%d}"
    if fmt == "xlsx":
        content = table_xlsx(title, data["headers"], data["rows"], details=data["details"],
                             money_columns=data["money"], sheet_title=title)
        return FileResponse(BytesIO(content), as_attachment=True, filename=f"{filename}.xlsx", content_type=XLSX_TYPE)
    rows = [tuple(_pdf_cell(v) for v in row) for row in data["rows"]] or [("Нет данных за период",)
                                                                         + ("",) * (len(data["headers"]) - 1)]
    content = table_pdf(title, data["headers"], rows, details=data["details"], column_widths=data["widths"],
                        right_aligned=data["right"], landscape_page=len(data["headers"]) > 5)
    return FileResponse(BytesIO(content), as_attachment=True, filename=f"{filename}.pdf",
                        content_type="application/pdf")
