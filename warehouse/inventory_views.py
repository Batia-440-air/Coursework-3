"""Работа с описями и фактическими остатками."""
from io import BytesIO

from django import forms
from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.http import FileResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from .operations_forms import RussianEmptyLabel
from .models import Inventory, InventoryLine, Stock, Zone
from .services.numbering import lock_document_numbers, next_number
from .services.stock import StockError, post_inventory
from .views import MANAGE, STOCK, role_required


EDITABLE_STATUSES = {"draft", "progress"}


class InventoryCreateForm(RussianEmptyLabel, forms.Form):
    zone = forms.ModelChoiceField(label="Зона", queryset=Zone.objects.order_by("name"))
    comment = forms.CharField(label="Комментарий", max_length=255, required=False)


class InventoryCountsForm(forms.Form):
    def __init__(self, lines, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for line in lines:
            self.fields[str(line.pk)] = forms.IntegerField(
                min_value=0,
                max_value=2147483647,
                required=False,
                initial=line.actual_qty,
                label=f"Фактическое количество: {line.sku}, ячейка {line.cell}",
                widget=forms.NumberInput(attrs={"style": "width:95px;text-align:right"}),
            )


def _inventory_lines(inventory):
    return inventory.lines.select_related("sku__product", "cell").order_by(
        "cell__code", "sku__product__article", "sku__size", "pk"
    )


def _detail_response(request, inventory, lines, form=None):
    from .document_views import document_state

    editable = inventory.status in EDITABLE_STATUSES and not inventory.deletion_mark
    if editable and form is None:
        form = InventoryCountsForm(lines)
    differences = [line.diff() or 0 for line in lines]
    return render(request, "warehouse/inventory.html", {
        "inv": inventory,
        "rows": [(line, form[str(line.pk)] if form is not None else None) for line in lines],
        "editable": editable,
        "unrecorded": sum(line.actual_qty is None for line in lines),
        "shortage": sum(diff < 0 for diff in differences),
        "surplus": sum(diff > 0 for diff in differences),
        "doc_state": document_state(request, inventory),
    })


@role_required(*STOCK)
@require_GET
def inventory_list(request):
    from django.core.paginator import Paginator

    from .listing import OPEN_DONE_CANCEL, filter_documents

    inventories = Inventory.objects.select_related("zone", "author").order_by("-created_at", "-pk")
    inventories, filters = filter_documents(
        request, inventories, statuses=OPEN_DONE_CANCEL, search=("number", "comment"),
        selects=[("zone", "Зона", Zone.objects.order_by("name").values_list("pk", "name"), "zone_id")])
    page = Paginator(inventories, 25).get_page(request.GET.get("page"))
    return render(request, "warehouse/inventory_list.html", {"inventories": page.object_list, "page_obj": page,
                                                             "filters": filters})


@role_required(*MANAGE)
@require_http_methods(["GET", "POST"])
def inventory_create(request):
    form = InventoryCreateForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        zone = form.cleaned_data["zone"]
        with transaction.atomic():
            stocks = list(Stock.objects.filter(cell__zone=zone, qty__gt=0).order_by("cell_id", "sku_id"))
            if stocks:
                lock_document_numbers(Inventory)
                inventory = Inventory.objects.create(
                    number=next_number(Inventory, "ИНВ"),
                    zone=zone,
                    author=request.user,
                    comment=form.cleaned_data["comment"],
                )
                InventoryLine.objects.bulk_create([
                    InventoryLine(inventory=inventory, sku_id=stock.sku_id, cell_id=stock.cell_id, book_qty=stock.qty)
                    for stock in stocks
                ])
                messages.success(request, f"Создана опись {inventory.number}. Введите результаты пересчёта.")
                return redirect("inventory_detail", pk=inventory.pk)
        form.add_error("zone", "В этой зоне нет товаров с положительным учётным остатком.")
    return render(request, "warehouse/inventory_create.html", {"form": form})


def _save_counts(form, inventory, lines):
    changed = []
    for line in lines:
        key = str(line.pk)
        if key in form.data and line.actual_qty != form.cleaned_data[key]:
            line.actual_qty = form.cleaned_data[key]
            changed.append(line)
    InventoryLine.objects.bulk_update(changed, ["actual_qty"])
    if changed and inventory.status == "draft":
        inventory.status = "progress"
        inventory.save(update_fields=["status"])


@role_required(*STOCK)
@require_http_methods(["GET", "POST"])
def inventory_detail(request, pk):
    if request.method == "GET":
        inventory = get_object_or_404(Inventory.objects.select_related("zone", "author"), pk=pk)
        return _detail_response(request, inventory, list(_inventory_lines(inventory)))

    with transaction.atomic():
        inventory = get_object_or_404(Inventory.objects.select_for_update(), pk=pk)
        if inventory.status not in EDITABLE_STATUSES or inventory.deletion_mark:
            messages.error(request, "Результаты этой описи закрыты для редактирования.")
            return redirect("inventory_detail", pk=pk)
        lines = list(_inventory_lines(inventory))
        form = InventoryCountsForm(lines, request.POST)
        if not form.is_valid():
            return _detail_response(request, inventory, lines, form)
        _save_counts(form, inventory, lines)
    messages.success(request, "Фактические количества сохранены.")
    return redirect("inventory_detail", pk=pk)


@role_required(*MANAGE)
@require_POST
def inventory_post(request, pk):
    form = None
    try:
        with transaction.atomic():
            inventory = get_object_or_404(Inventory.objects.select_for_update(), pk=pk)
            if inventory.status not in EDITABLE_STATUSES:
                raise StockError("Эта опись уже проведена или отменена.")
            if "inventory_counts" in request.POST:
                lines = list(_inventory_lines(inventory))
                form = InventoryCountsForm(lines, request.POST)
                if not form.is_valid():
                    return _detail_response(request, inventory, lines, form)
                _save_counts(form, inventory, lines)
            post_inventory(inventory, request.user)
    except StockError as exc:
        messages.error(request, str(exc))
        if form is not None:
            inventory.refresh_from_db()
            if inventory.status in EDITABLE_STATUSES:
                return _detail_response(request, inventory, list(_inventory_lines(inventory)), form)
    else:
        messages.success(request, f"{inventory.number}: опись проведена, остатки сверены.")
    return redirect("inventory_detail", pk=pk)


@role_required(*STOCK)
@require_GET
def inventory_inv3(request, pk):
    from .services.export_files import table_pdf

    inventory = get_object_or_404(Inventory.objects.select_related("zone", "author"), pk=pk)
    local_date = timezone.localtime(inventory.created_at).strftime("%d.%m.%Y")
    headers = (
        "№", "Ячейка", "Товар", "Артикул / штрихкод", "Ед.", "Цена, руб.",
        "Факт, шт.", "Факт, руб.", "Учёт, шт.", "Учёт, руб.",
    )
    actual_qty = actual_value = book_qty = book_value = 0
    rows = []
    for index, line in enumerate(_inventory_lines(inventory), start=1):
        product = line.sku.product
        price = product.purchase_price
        actual_amount = None if line.actual_qty is None else line.actual_qty * price
        book_amount = line.book_qty * price
        rows.append((
            index, line.cell.code, str(line.sku), f"{product.article} / {line.sku.barcode}",
            "шт.", f"{price:.2f}", line.actual_qty, None if actual_amount is None else f"{actual_amount:.2f}",
            line.book_qty, f"{book_amount:.2f}",
        ))
        actual_qty += line.actual_qty or 0
        actual_value += actual_amount or 0
        book_qty += line.book_qty
        book_value += book_amount
    count = len(rows)
    if count:
        label = "Итого (факт по заполненным строкам)" if any(row[6] is None for row in rows) else "Итого"
        rows.append(("", "", label, "", "", "", actual_qty, f"{actual_value:.2f}", book_qty, f"{book_value:.2f}"))
    data = table_pdf(
        "ИНВ-3 · Инвентаризационная опись товарно-материальных ценностей",
        headers,
        rows,
        details=(
            f"Организация: {settings.STORE_NAME}     ОКПО: ____________________",
            f"Документ № {inventory.number} от {local_date}     ОКУД 0317004",
            f"Подразделение: {inventory.zone}     Статус: {inventory.get_status_display()}",
            f"Ответственный: {inventory.author.get_full_name() or inventory.author.username}",
            "Основание (приказ / распоряжение) № ____________ от ______________",
            "Дата начала ________________________ Дата окончания ________________________",
            "Приходные и расходные документы переданы в бухгалтерию. Подпись ответственного: ____________________",
        ),
        column_widths=(0.045, 0.075, 0.22, 0.15, 0.04, 0.09, 0.08, 0.10, 0.08, 0.12),
        right_aligned=(0, 5, 6, 7, 8, 9),
        landscape_page=True,
        footer=(
            f"Всего позиций: {count}",
            "Председатель комиссии: _______________________ / _______________________",
            "Члены комиссии: ______________________________ / _______________________",
            "Материально ответственное лицо: ______________ / _______________________",
            "Расчёты проверил: ____________________________ / _______________________",
        ),
    )
    return FileResponse(BytesIO(data), as_attachment=True, filename=f"ИНВ-3_{inventory.number}.pdf")
