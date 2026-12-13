"""Списание бракованного и повреждённого товара (акт по форме ТОРГ-16)."""
from io import BytesIO

from django import forms
from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F, Prefetch, Sum
from django.forms import BaseFormSet, formset_factory
from django.http import FileResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .models import Cell, Stock, WriteOff, WriteOffLine
from .operations_forms import DocumentForm, OperationLine
from .line_editor import editor_config, initial_from_query
from .listing import OPEN_DONE_CANCEL, filter_documents
from .operations_views import _active_lines, _new_document
from .services.documents import edit_block_reason
from .services.stock import StockError, post_writeoff
from .views import MANAGE, role_required


class WriteOffForm(DocumentForm):
    class Meta:
        model = WriteOff
        fields = ("reason", "comment")


class WriteOffLineForm(OperationLine):
    cell = forms.ModelChoiceField(label="Ячейка", queryset=Cell.objects.exclude(zone__zone_type="RCV"))
    field_order = ("sku", "cell", "qty")


class WriteOffLines(BaseFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        need = {}
        for form in self.forms:
            line = form.cleaned_data
            if not line or line.get("DELETE"):
                continue
            key = (line["sku"].pk, line["cell"].pk)
            need[key] = need.get(key, 0) + line["qty"]
            available = Stock.objects.filter(sku=line["sku"], cell=line["cell"]).values_list("qty", flat=True).first() or 0
            if need[key] > available:
                form.add_error("qty", f"В ячейке {line['cell']} доступно {available} шт.")


writeoff_lines_formset = formset_factory(
    WriteOffLineForm, formset=WriteOffLines, extra=0, min_num=1, validate_min=True,
    max_num=200, validate_max=True, absolute_max=200, can_delete=True,
)


@role_required(*MANAGE)
def writeoffs(request):
    queryset = (WriteOff.objects.select_related("author")
                .annotate(units=Sum("lines__qty"),
                          amount=Sum(F("lines__qty") * F("lines__sku__product__purchase_price")))
                .order_by("-created_at", "-pk"))
    queryset, filters = filter_documents(
        request, queryset, statuses=OPEN_DONE_CANCEL,
        search=("number", "comment", "lines__sku__product__name", "lines__sku__product__article",
                "lines__sku__barcode", "lines__cell__code"),
        placeholder="Номер, товар, штрихкод или ячейка",
        selects=[("reason", "Причина", WriteOff.REASONS, "reason")])
    page = Paginator(queryset, 25).get_page(request.GET.get("page"))
    return render(request, "warehouse/writeoffs.html", {"writeoffs": page.object_list, "page_obj": page,
                                                        "filters": filters})


def _writeoff_form(request, writeoff=None):
    data = request.POST if request.method == "POST" else None
    form = WriteOffForm(data, instance=writeoff)
    if writeoff is not None:
        form.fields["creation_key"].required = False
        initial = [{"sku": l.sku_id, "cell": l.cell_id, "qty": l.qty} for l in writeoff.lines.order_by("pk")]
    else:
        initial = initial_from_query(request, "writeoff")
    lines = writeoff_lines_formset(data, prefix="lines", initial=None if data is not None else initial)
    header_valid = form.is_valid()
    lines_valid = lines.is_valid()
    if header_valid and lines_valid:
        with transaction.atomic():
            if writeoff is None:
                writeoff, created = _new_document(form, request.user, "СП")
            else:
                locked = WriteOff.objects.select_for_update().get(pk=writeoff.pk)
                if edit_block_reason(locked):
                    messages.error(request, edit_block_reason(locked))
                    return redirect("writeoff_detail", pk=writeoff.pk)
                form.save()
                writeoff.lines.all().delete()
                created = None
            if created is not False:
                WriteOffLine.objects.bulk_create([
                    WriteOffLine(writeoff=writeoff, sku=line["sku"], cell=line["cell"], qty=line["qty"])
                    for line in _active_lines(lines)
                ])
        if created:
            messages.success(request, f"Создан акт списания {writeoff.number}")
        elif created is None:
            messages.success(request, f"Акт списания {writeoff.number} изменён.")
        return redirect("writeoff_detail", pk=writeoff.pk)
    return render(request, "warehouse/operation_form.html", {
        "form": form, "lines": lines, "kind": "writeoff", "back_route": "writeoffs", "editing": writeoff is not None,
        "title": f"Изменение акта списания {writeoff.number}" if writeoff else "Новый акт списания",
        "back_url": reverse("writeoff_detail", args=[writeoff.pk]) if writeoff else "",
        "editor": editor_config(lines, "writeoff"),
    })


@role_required(*MANAGE)
@require_http_methods(["GET", "POST"])
def writeoff_create(request):
    return _writeoff_form(request)


@role_required(*MANAGE)
@require_http_methods(["GET", "POST"])
def writeoff_edit(request, pk):
    writeoff = get_object_or_404(WriteOff, pk=pk)
    reason = edit_block_reason(writeoff)
    if reason:
        messages.error(request, reason)
        return redirect("writeoff_detail", pk=pk)
    return _writeoff_form(request, writeoff)


@role_required(*MANAGE)
def writeoff_detail(request, pk):
    writeoff = get_object_or_404(
        WriteOff.objects.select_related("author").prefetch_related(Prefetch(
            "lines", queryset=WriteOffLine.objects.select_related("sku__product", "cell").order_by("pk"),
        )),
        pk=pk,
    )
    lines = list(writeoff.lines.all())
    for line in lines:
        line.amount = line.qty * line.sku.product.purchase_price
    total = sum(line.amount for line in lines)
    from .document_views import document_state

    return render(request, "warehouse/writeoff_detail.html", {"w": writeoff, "lines": lines, "total": total,
                                                              "doc_state": document_state(request, writeoff)})


@require_POST
@role_required(*MANAGE)
def writeoff_post(request, pk):
    writeoff = get_object_or_404(WriteOff, pk=pk)
    try:
        post_writeoff(writeoff, request.user)
        messages.success(request, f"Акт {writeoff.number} проведён. Товар списан с остатков.")
    except StockError as error:
        messages.error(request, str(error))
    return redirect("writeoff_detail", pk=pk)


@require_GET
@role_required(*MANAGE)
def writeoff_act(request, pk):
    """Печатная форма акта о списании товаров (по образцу унифицированной формы ТОРГ-16)."""
    from .services.export_files import table_pdf

    writeoff = get_object_or_404(WriteOff.objects.select_related("author"), pk=pk)
    lines = writeoff.lines.select_related("sku__product", "cell").order_by("pk")
    rows, total_qty, total_sum = [], 0, 0
    for index, line in enumerate(lines, start=1):
        price = line.sku.product.purchase_price
        rows.append((index, str(line.sku), f"{line.sku.product.article} / {line.sku.barcode}", line.cell.code,
                     "шт.", line.qty, f"{price:.2f}", f"{line.qty * price:.2f}"))
        total_qty += line.qty
        total_sum += line.qty * price
    rows.append(("", "Итого", "", "", "", total_qty, "", f"{total_sum:.2f}"))
    local_date = timezone.localtime(writeoff.created_at).strftime("%d.%m.%Y")
    data = table_pdf(
        f"Акт о списании товаров № {writeoff.number} (ТОРГ-16)",
        ("№", "Товар", "Артикул / штрихкод", "Ячейка", "Ед.", "Кол-во", "Цена, руб.", "Сумма, руб."),
        rows,
        details=(
            f"Организация: {settings.STORE_NAME}     ОКУД 0330216",
            f"Дата составления: {local_date}     Статус: {writeoff.get_status_display()}",
            f"Причина списания: {writeoff.get_reason_display()}",
            f"Составил: {writeoff.author.get_full_name() or writeoff.author.username}",
        ),
        column_widths=(.05, .31, .21, .09, .05, .08, .10, .11),
        right_aligned=(0, 5, 6, 7),
        landscape_page=True,
        footer=(
            "Председатель комиссии: _______________________ / _______________________",
            "Члены комиссии: ______________________________ / _______________________",
            "Материально ответственное лицо: ______________ / _______________________",
        ),
    )
    return FileResponse(BytesIO(data), as_attachment=True, filename=f"ТОРГ-16_{writeoff.number}.pdf")
