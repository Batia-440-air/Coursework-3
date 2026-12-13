"""Отгрузка (выдача) товара со склада: лист подбора, проведение, накладная."""
from io import BytesIO

from django import forms
from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Prefetch, Sum
from django.forms import BaseFormSet, formset_factory
from django.http import FileResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .models import Shipment, ShipmentLine, Stock, Supplier
from .operations_forms import DocumentForm, OperationLine
from .line_editor import editor_config, initial_from_query
from .listing import OPEN_DONE_CANCEL, filter_documents
from .operations_views import _active_lines, _new_document
from .services.documents import edit_block_reason
from .services.stock import StockError, allocate_shipment, post_shipment
from .views import STOCK, role_required


class ShipmentForm(DocumentForm):
    class Meta:
        model = Shipment
        fields = ("kind", "recipient", "basis", "supplier", "comment")
        widgets = {"recipient": forms.TextInput(attrs={"placeholder": "Например: торговый зал, отдел одежды"}),
                   "basis": forms.TextInput(attrs={"placeholder": "Например: заявка зала № 14 от 30.11"})}

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("kind") == "return" and not cleaned.get("supplier"):
            self.add_error("supplier", "Для возврата укажите поставщика.")
        return cleaned


class ShipmentLines(BaseFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        need = {}
        for form in self.forms:
            line = form.cleaned_data
            if not line or line.get("DELETE"):
                continue
            sku = line["sku"]
            need[sku.pk] = need.get(sku.pk, 0) + line["qty"]
            available = (Stock.objects.filter(sku=sku, cell__zone__zone_type="STO")
                         .aggregate(s=Sum("qty"))["s"] or 0)
            if need[sku.pk] > available:
                form.add_error("qty", f"На складе доступно {available} шт.")


shipment_lines_formset = formset_factory(
    OperationLine, formset=ShipmentLines, extra=0, min_num=1, validate_min=True,
    max_num=200, validate_max=True, absolute_max=200, can_delete=True,
)


@role_required(*STOCK)
def shipments(request):
    queryset = (Shipment.objects.select_related("author", "supplier").annotate(units=Sum("lines__qty"))
                .order_by("-created_at", "-pk"))
    queryset, filters = filter_documents(
        request, queryset, statuses=OPEN_DONE_CANCEL,
        search=("number", "recipient", "basis", "comment", "supplier__name", "lines__sku__product__name",
                "lines__sku__product__article", "lines__sku__barcode"),
        placeholder="Номер, получатель, основание, товар",
        selects=[("kind", "Вид", Shipment.KINDS, "kind")])
    page = Paginator(queryset, 25).get_page(request.GET.get("page"))
    return render(request, "warehouse/shipments.html", {"shipments": page.object_list, "page_obj": page,
                                                        "filters": filters})


def _shipment_form(request, shipment=None):
    """Отгрузка: кладовщик указывает получателя и товары, система подбирает ячейки (лист подбора)."""
    data = request.POST if request.method == "POST" else None
    if shipment is None:
        form = ShipmentForm(data, initial={"kind": request.GET.get("kind", "hall"),
                                           "recipient": "Торговый зал, отдел детской одежды"})
        initial = initial_from_query(request, "shipment")
    else:
        form = ShipmentForm(data, instance=shipment)
        form.fields["creation_key"].required = False
        totals = {}
        for line in shipment.lines.order_by("pk"):
            totals[line.sku_id] = totals.get(line.sku_id, 0) + line.qty
        initial = [{"sku": sku, "qty": qty} for sku, qty in totals.items()]
    lines = shipment_lines_formset(data, prefix="lines", initial=None if data is not None else initial)
    form.fields["supplier"].queryset = Supplier.objects.order_by("name")
    if form.is_valid() and lines.is_valid():
        try:
            with transaction.atomic():
                if shipment is None:
                    shipment, created = _new_document(form, request.user, "ОТ")
                else:
                    locked = Shipment.objects.select_for_update().get(pk=shipment.pk)
                    if edit_block_reason(locked):
                        raise StockError(edit_block_reason(locked))
                    form.save()
                    shipment.lines.all().delete()
                    created = None
                if created is not False:
                    for line in _active_lines(lines):
                        for cell, qty in allocate_shipment(line["sku"], line["qty"]):
                            ShipmentLine.objects.create(shipment=shipment, sku=line["sku"], cell=cell, qty=qty)
        except StockError as error:
            messages.error(request, str(error))
        else:
            if created:
                messages.success(request, f"Создана отгрузка {shipment.number}. Лист подбора сформирован.")
            elif created is None:
                messages.success(request, f"Отгрузка {shipment.number} изменена, лист подбора пересчитан.")
            return redirect("shipment_detail", pk=shipment.pk)
    return render(request, "warehouse/operation_form.html", {
        "form": form, "lines": lines, "kind": "shipment", "back_route": "shipments", "editing": shipment is not None,
        "title": f"Изменение отгрузки {shipment.number}" if shipment else "Новая отгрузка со склада",
        "back_url": reverse("shipment_detail", args=[shipment.pk]) if shipment else "",
        "editor": editor_config(lines, "shipment"),
    })


@role_required(*STOCK)
@require_http_methods(["GET", "POST"])
def shipment_create(request):
    return _shipment_form(request)


@role_required(*STOCK)
@require_http_methods(["GET", "POST"])
def shipment_edit(request, pk):
    shipment = get_object_or_404(Shipment, pk=pk)
    reason = edit_block_reason(shipment)
    if reason:
        messages.error(request, reason)
        return redirect("shipment_detail", pk=pk)
    return _shipment_form(request, shipment)


@role_required(*STOCK)
def shipment_detail(request, pk):
    shipment = get_object_or_404(
        Shipment.objects.select_related("author", "supplier").prefetch_related(Prefetch(
            "lines", queryset=ShipmentLine.objects.select_related("sku__product", "cell").order_by("cell__code", "pk"),
        )),
        pk=pk,
    )
    lines = list(shipment.lines.all())
    from .document_views import document_state

    return render(request, "warehouse/shipment_detail.html",
                  {"s": shipment, "lines": lines, "units": sum(l.qty for l in lines),
                   "doc_state": document_state(request, shipment)})


@require_POST
@role_required(*STOCK)
def shipment_post(request, pk):
    shipment = get_object_or_404(Shipment, pk=pk)
    try:
        post_shipment(shipment, request.user)
        messages.success(request, f"Отгрузка {shipment.number} проведена. Товар списан с ячеек склада.")
    except StockError as error:
        messages.error(request, str(error))
    return redirect("shipment_detail", pk=pk)


@require_GET
@role_required(*STOCK)
def shipment_waybill(request, pk):
    """Накладная на отпуск товара со склада (по образцу формы ТОРГ-13)."""
    from .services.export_files import table_pdf

    shipment = get_object_or_404(Shipment.objects.select_related("author", "supplier"), pk=pk)
    rows, total = [], 0
    for i, line in enumerate(shipment.lines.select_related("sku__product", "cell").order_by("cell__code", "pk"), 1):
        rows.append((i, str(line.sku), line.sku.product.article, line.sku.barcode, line.cell.code, "шт.", line.qty))
        total += line.qty
    rows.append(("", "Итого", "", "", "", "", total))
    title = "Накладная на возврат товара поставщику" if shipment.kind == "return" else \
        "Накладная на внутреннее перемещение, передачу товаров (ТОРГ-13)"
    data = table_pdf(
        f"{title} № {shipment.number}",
        ("№", "Товар", "Артикул", "Штрихкод", "Ячейка", "Ед.", "Кол-во"),
        rows,
        details=(
            f"Отправитель: {settings.STORE_NAME}, склад отдела детской одежды",
            f"Получатель: {shipment.supplier or shipment.recipient}     Вид: {shipment.get_kind_display()}",
            f"Основание: {shipment.basis}",
            f"Дата: {timezone.localtime(shipment.created_at):%d.%m.%Y}     Статус: {shipment.get_status_display()}",
        ),
        column_widths=(.05, .38, .12, .18, .1, .06, .11),
        right_aligned=(0, 6),
        footer=("Отпустил (кладовщик): ____________ / ____________",
                "Получил: ____________ / ____________"),
        landscape_page=True,
    )
    return FileResponse(BytesIO(data), as_attachment=True, filename=f"Накладная_{shipment.number}.pdf")
