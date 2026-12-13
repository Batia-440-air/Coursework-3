"""Представления: панель склада, товары и остатки, приёмка, карта склада, журнал, уведомления."""
import csv
from datetime import timedelta
import io
import json
from functools import wraps
from io import BytesIO

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.forms import IntegerField, formset_factory
from django.http import FileResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .models import (SKU, Category, Cell, Notification, PurchaseOrder, Receipt, ReceiptLine, Shipment, Stock,
                     StockMovement, Supplier, Zone)
from .line_editor import editor_config
from .listing import OPEN_DONE_CANCEL, filter_documents
from .operations_forms import DocumentForm, OperationLine, OperationLines
from .permissions import ALL, MANAGE, STOCK
from .services.numbering import lock_document_numbers, next_number
from .services.replenishment import order_progress
from .services.stock import StockError, find_by_code, post_receipt, register_scan, suggest_cell


def role_required(*roles):
    """Разграничение доступа по ролям (группам пользователей)."""
    def deco(view):
        @wraps(view)
        @login_required
        def wrapper(request, *a, **kw):
            u = request.user
            if u.is_superuser or u.groups.filter(name__in=roles).exists():
                return view(request, *a, **kw)
            raise PermissionDenied
        return wrapper
    return deco


@login_required
def dashboard(request):
    storage = Cell.objects.filter(zone__zone_type="STO")
    capacity = storage.aggregate(s=Sum("capacity"))["s"] or 0
    occupied = Stock.objects.filter(cell__zone__zone_type="STO").aggregate(s=Sum("qty"))["s"] or 0
    full_cells = []
    for cell in storage.select_related("zone"):
        occ = cell.occupied()
        if cell.capacity and occ / cell.capacity >= 0.85:
            full_cells.append({"cell": cell, "occ": occ, "pct": int(occ / cell.capacity * 100)})
    low = (SKU.objects.select_related("product").annotate(total=Sum("stocks__qty", default=0))
           .filter(total__lte=F_min()).order_by("total", "product__article")[:6])
    ctx = {
        "sku_count": SKU.objects.count(),
        "units": Stock.objects.aggregate(s=Sum("qty"))["s"] or 0,
        "fill_pct": int(occupied / capacity * 100) if capacity else 0,
        "open_docs": (Receipt.objects.filter(status__in=("draft", "progress"), deletion_mark=False).count()
                      + Shipment.objects.filter(status__in=("draft", "progress"), deletion_mark=False).count()),
        "open_receipts": Receipt.objects.filter(status__in=("draft", "progress"), deletion_mark=False)
                         .select_related("supplier")[:5],
        "open_shipments": Shipment.objects.filter(status__in=("draft", "progress"), deletion_mark=False)[:5],
        "open_orders": (PurchaseOrder.objects.filter(status__in=("draft", "progress", "partial"), deletion_mark=False)
                        .select_related("supplier").order_by("expected_date", "pk")[:5]),
        "movements": StockMovement.objects.select_related("sku__product", "user").order_by("-created_at", "-pk")[:7],
        "notifications": Notification.objects.filter(is_read=False)[:5],
        "full_cells": full_cells[:6],
        "low": low,
    }
    return render(request, "warehouse/dashboard.html", ctx)


def F_min():
    from django.db.models import F
    return F("min_stock")


@role_required(*ALL)
def sku_list(request):
    """Справочник товаров с остатками: поиск по артикулу, названию, штрихкоду и фильтр по категории."""
    qs = SKU.objects.select_related("product__category").annotate(
        total=Sum("stocks__qty", default=0),
        cells=Count("stocks", filter=Q(stocks__qty__gt=0)),
    ).order_by("product__article", "size", "color", "pk")
    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(product__name__icontains=q) | Q(product__article__icontains=q)
                       | Q(barcode__contains=q) | Q(box_barcode__contains=q))
    try:
        cat = IntegerField(required=False, min_value=1, max_value=2**63 - 1).clean(request.GET.get("cat"))
    except ValidationError:
        cat = None
    if cat is not None:
        qs = qs.filter(product__category_id=cat)
    supplier = request.GET.get("supplier", "")
    if supplier.isdigit():
        qs = qs.filter(product__supplier_id=int(supplier))
    else:
        supplier = ""
    state = request.GET.get("state", "")
    if state == "none":
        qs = qs.filter(total=0)
    elif state == "low":
        qs = qs.filter(total__lte=F_min())
    elif state == "ok":
        qs = qs.filter(total__gt=F_min())
    else:
        state = ""
    page = Paginator(qs, 40).get_page(request.GET.get("page"))
    return render(request, "warehouse/sku_list.html", {
        "page_obj": page, "q": q, "cats": Category.objects.all(), "cat": cat,
        "suppliers": Supplier.objects.order_by("name"), "supplier": supplier, "state": state,
        "active": bool(q or cat or supplier or state)})


# ---------------------------------------------------------------- приёмка

class ReceiptForm(DocumentForm):
    statement = forms.FileField(
        label="Файл ведомости поставки (.xlsx или .csv)", required=False,
        help_text="Колонки «Штрихкод» и «Количество». Можно не загружать: тогда строки берутся из заказа "
                  "или добавляются кнопкой «Добавить».")

    class Meta:
        model = Receipt
        fields = ("supplier", "order", "invoice", "invoice_date", "comment")
        widgets = {"invoice_date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")}
        help_texts = {"order": "Выберите, если поставка пришла по заказу: позиции и количества заказа "
                               "подставятся в список ниже, а статус заказа обновится после проведения."}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        orders = (PurchaseOrder.objects.filter(status__in=("draft", "progress", "partial"), deletion_mark=False)
                  .select_related("supplier").order_by("-created_at"))
        if self.instance.pk and self.instance.order_id:
            orders = orders | PurchaseOrder.objects.filter(pk=self.instance.order_id)
        self.fields["order"].queryset = orders
        self.fields["order"].label = "Заказ поставщику (необязательно)"
        self.fields["order"].label_from_instance = lambda o: (
            f"{o.number} от {timezone.localtime(o.created_at):%d.%m.%Y}"
            + (f", ожидается {o.expected_date:%d.%m.%Y}" if o.expected_date else "") + f" · {o.supplier}")
        self.fields["order"].empty_label = "— без заказа —"
        self.fields["supplier"].queryset = Supplier.objects.order_by("name")

    def clean(self):
        cleaned = super().clean()
        order, supplier = cleaned.get("order"), cleaned.get("supplier")
        if order and supplier and order.supplier_id != supplier.pk:
            self.add_error("order", "Заказ оформлен другому поставщику.")
        return cleaned


class ReceiptLineForm(OperationLine):
    field_order = ("sku", "qty")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["qty"].label = "Количество по ведомости"


receipt_lines_formset = formset_factory(
    ReceiptLineForm, formset=OperationLines, extra=0, min_num=0, max_num=300, validate_max=True,
    absolute_max=300, can_delete=True,
)


def open_orders_for_editor():
    """Открытые заказы с непринятым остатком — чтобы при выборе заказа сразу заполнить строки приёмки."""
    from .services.catalog import items_by_id

    orders = (PurchaseOrder.objects.filter(status__in=("draft", "progress", "partial"), deletion_mark=False)
              .select_related("supplier"))
    data, sku_ids = {}, set()
    for order in orders:
        left = [(item["line"].sku_id, item["left"]) for item in order_progress(order) if item["left"]]
        sku_ids.update(sku for sku, _ in left)
        data[str(order.pk)] = {"number": order.number, "supplier": order.supplier_id, "lines": left}
    items = items_by_id(sku_ids)
    for order in data.values():
        order["lines"] = [{"item": items[sku], "qty": qty} for sku, qty in order["lines"] if sku in items]
    return data


def read_statement(uploaded):
    """Чтение электронной ведомости поставки: строки (штрихкод, количество) → {позиция: количество}."""
    name = uploaded.name.lower()
    if name.endswith(".xlsx"):
        from openpyxl import load_workbook
        sheet = load_workbook(uploaded, read_only=True, data_only=True).active
        rows = [[("" if v is None else str(v)).strip() for v in row] for row in sheet.iter_rows(values_only=True)]
    elif name.endswith(".csv"):
        text = uploaded.read().decode("utf-8-sig")
        dialect = csv.Sniffer().sniff(text.splitlines()[0], delimiters=";,\t")
        rows = [[c.strip() for c in row] for row in csv.reader(io.StringIO(text), dialect)]
    else:
        raise ValidationError("Поддерживаются файлы .xlsx и .csv")
    # Строка заголовка ищется среди первых 15 строк: над таблицей может стоять шапка документа.
    for head_index, row in enumerate(rows[:15]):
        header = [h.lower() for h in row]
        code_col = next((i for i, h in enumerate(header) if "штрих" in h or "gtin" in h), None)
        qty_col = next((i for i, h in enumerate(header) if "кол" in h), None)
        if code_col is not None and qty_col is not None:
            break
    else:
        raise ValidationError("В ведомости нужны колонки «Штрихкод» и «Количество»")
    result, errors = {}, []
    for number, row in enumerate(rows[head_index + 1:], start=head_index + 2):
        if len(row) <= max(code_col, qty_col) or not row[code_col]:
            continue
        code = row[code_col].split(".")[0]
        if not code.isdigit():
            continue  # строки «Итого», подписи и прочий текст под таблицей
        sku, per_code = find_by_code(code)
        try:
            qty = int(float(row[qty_col].replace(",", ".")))
        except ValueError:
            qty = 0
        if sku is None or qty <= 0:
            errors.append(f"строка {number}: {code}")
            continue
        result[sku] = result.get(sku, 0) + qty * per_code
    if errors:
        raise ValidationError("Не распознаны строки ведомости: " + ", ".join(errors[:5]))
    if not result:
        raise ValidationError("В ведомости нет товарных строк")
    return result


@role_required(*STOCK)
def receipt_list(request):
    receipts = Receipt.objects.select_related("supplier", "author", "order").order_by("-created_at", "-pk")
    receipts, filters = filter_documents(
        request, receipts, statuses=OPEN_DONE_CANCEL,
        search=("number", "invoice", "comment", "order__number", "supplier__name", "lines__sku__product__name",
                "lines__sku__product__article", "lines__sku__barcode"),
        placeholder="Номер, УПД, заказ, товар или штрихкод",
        selects=[("supplier", "Поставщик", Supplier.objects.order_by("name").values_list("pk", "name"), "supplier_id"),
                 ("by_order", "Основание", [("1", "По заказу"), ("0", "Без заказа")],
                  lambda qs, value: qs.filter(order__isnull=value == "0"))])
    page = Paginator(receipts, 20).get_page(request.GET.get("page"))
    return render(request, "warehouse/receipt_list.html", {"receipts": page, "page_obj": page, "filters": filters})


def _expected_from_form(form, lines):
    """Ожидаемые количества: строки списка + ведомость поставщика (файл)."""
    expected = {}
    for line in lines.cleaned_data:
        if line and not line.get("DELETE"):
            expected[line["sku"]] = expected.get(line["sku"], 0) + line["qty"]
    if form.cleaned_data.get("statement"):
        try:
            for sku, qty in read_statement(form.cleaned_data["statement"]).items():
                expected[sku] = expected.get(sku, 0) + qty
        except ValidationError as error:
            form.add_error("statement", error)
    return expected


def _receipt_page(request, form, lines, receipt=None, origin=None):
    return render(request, "warehouse/receipt_create.html", {
        "form": form, "lines": lines, "receipt": receipt,
        "editor": editor_config(lines, "receipt", supplier_field="supplier",
                                extra={"requireLines": False, "orders": open_orders_for_editor(),
                                       "initialOrigin": origin}),
    })


@role_required(*STOCK)
@require_http_methods(["GET", "POST"])
def receipt_create(request):
    """Создание приёмки: по ведомости поставки (файл), по заказу поставщику или вручную."""
    data = request.POST if request.method == "POST" else None
    initial, rows = {}, []
    order_id = request.GET.get("order", "")
    if order_id.isdigit():
        order = PurchaseOrder.objects.filter(pk=order_id, status__in=("draft", "progress", "partial"),
                                             deletion_mark=False).first()
        if order:
            initial = {"order": order, "supplier": order.supplier}
            rows = [{"sku": item["line"].sku_id, "qty": item["left"]} for item in order_progress(order) if item["left"]]
    form = ReceiptForm(data, request.FILES or None, initial=initial)
    lines = receipt_lines_formset(data, prefix="lines", initial=None if data is not None else rows)
    if request.method == "POST" and form.is_valid() and lines.is_valid():
        expected = _expected_from_form(form, lines)
        order = form.cleaned_data.get("order")
        if not expected and order and not form.errors:
            # без строк и ведомости ожидаемое количество — то, что по заказу ещё не принято
            for item in order_progress(order):
                if item["left"]:
                    sku = item["line"].sku
                    expected[sku] = expected.get(sku, 0) + item["left"]
        if not expected and not form.errors:
            form.add_error(None, "Загрузите ведомость, выберите заказ с непринятыми позициями "
                                 "или добавьте хотя бы одну строку")
        if not form.errors:
            with transaction.atomic():
                existing = Receipt.objects.filter(creation_key=form.cleaned_data["creation_key"]).first()
                if existing:
                    return redirect("receipt_detail", pk=existing.pk)
                lock_document_numbers(Receipt)
                receipt = form.save(commit=False)
                receipt.number = next_number(Receipt, "ПР")
                receipt.author = request.user
                receipt.creation_key = form.cleaned_data["creation_key"]
                receipt.save()
                ReceiptLine.objects.bulk_create([ReceiptLine(receipt=receipt, sku=sku, expected_qty=qty)
                                                 for sku, qty in expected.items()])
            source = f" по заказу {order.number}" if order else ""
            messages.success(request, f"Создана приёмка {receipt.number}{source}: {len(expected)} позиций")
            return redirect("receipt_detail", pk=receipt.pk)
    return _receipt_page(request, form, lines, origin="order" if rows and not lines.is_bound else None)


@role_required(*STOCK)
@require_http_methods(["GET", "POST"])
def receipt_edit(request, pk):
    """Изменение непроведённой приёмки: шапка и ожидаемые количества. Отсканированное сохраняется."""
    from .services.documents import edit_block_reason

    receipt = get_object_or_404(Receipt, pk=pk)
    reason = edit_block_reason(receipt)
    if reason:
        messages.error(request, reason)
        return redirect("receipt_detail", pk=pk)
    data = request.POST if request.method == "POST" else None
    rows = [{"sku": l.sku_id, "qty": l.expected_qty} for l in receipt.lines.filter(expected_qty__gt=0).order_by("pk")]
    form = ReceiptForm(data, request.FILES or None, instance=receipt)
    form.fields["creation_key"].required = False
    lines = receipt_lines_formset(data, prefix="lines", initial=None if data is not None else rows)
    if request.method == "POST" and form.is_valid() and lines.is_valid():
        expected = {sku.pk: qty for sku, qty in _expected_from_form(form, lines).items()}
        with transaction.atomic():
            locked = Receipt.objects.select_for_update().get(pk=pk)
            reason = edit_block_reason(locked)
            if reason:
                messages.error(request, reason)
                return redirect("receipt_detail", pk=pk)
            existing = {line.sku_id: line for line in locked.lines.all()}
            if not expected and not any(line.scanned_qty for line in existing.values()) and not form.errors:
                form.add_error(None, "Добавьте хотя бы одну строку или загрузите ведомость")
            if not form.errors:
                form.save()
                for sku_id, qty in expected.items():
                    line = existing.get(sku_id)
                    if line:
                        if line.expected_qty != qty:
                            line.expected_qty = qty
                            line.save(update_fields=["expected_qty"])
                    else:
                        ReceiptLine.objects.create(receipt=locked, sku_id=sku_id, expected_qty=qty)
                for sku_id, line in existing.items():
                    if sku_id in expected:
                        continue
                    if line.scanned_qty:
                        line.expected_qty = 0
                        line.save(update_fields=["expected_qty"])
                    else:
                        line.delete()
                messages.success(request, f"Приёмка {receipt.number} изменена.")
                return redirect("receipt_detail", pk=pk)
    return _receipt_page(request, form, lines, receipt)


@role_required(*STOCK)
def receipt_detail(request, pk):
    r = get_object_or_404(Receipt.objects.select_related("supplier", "author", "order"), pk=pk)
    lines = list(r.lines.select_related("sku__product", "cell").order_by("pk"))
    for line in lines:
        line.suggested = None
        if line.cell is None and line.scanned_qty and r.status in {"draft", "progress"}:
            try:
                line.suggested = suggest_cell(line.sku, line.scanned_qty)
            except StockError:
                pass
    from .document_views import document_state

    totals = {"expected": sum(l.expected_qty for l in lines), "scanned": sum(l.scanned_qty for l in lines)}
    return render(request, "warehouse/receipt_detail.html", {"r": r, "lines": lines, "totals": totals,
                                                             "has_diff": any(l.discrepancy() for l in lines),
                                                             "doc_state": document_state(request, r)})


@require_POST
@role_required(*STOCK)
def api_scan(request, pk):
    """Сканирование при приёмке: POST {"barcode": "..."} → JSON.

    Код изделия EAN-13 добавляет 1 шт., код короба ITF-14 — количество изделий в коробе.
    """
    try:
        payload = json.loads(request.body)
    except ValueError:
        payload = None
    barcode = payload.get("barcode") if isinstance(payload, dict) else None
    if not isinstance(barcode, str) or not barcode.strip():
        return JsonResponse({"ok": False, "error": "Укажите штрихкод"}, status=400)
    receipt = get_object_or_404(Receipt, pk=pk)
    try:
        line, added = register_scan(receipt, barcode.strip())
    except LookupError as error:
        return JsonResponse({"ok": False, "error": str(error)}, status=404)
    except StockError as error:
        return JsonResponse({"ok": False, "error": str(error)}, status=400)
    return JsonResponse({"ok": True, "sku": str(line.sku), "added": added, "scanned": line.scanned_qty,
                         "expected": line.expected_qty, "extra": line.scanned_qty > line.expected_qty})


@require_POST
@role_required(*STOCK)
def receipt_post(request, pk):
    r = get_object_or_404(Receipt, pk=pk)
    try:
        post_receipt(r, request.user)
        messages.success(request, f"Приёмка {r.number} проведена, товар размещён по ячейкам")
    except StockError as e:
        messages.error(request, str(e))
    return redirect("receipt_detail", pk=pk)


@require_GET
@role_required(*STOCK)
def receipt_act(request, pk):
    """Акт о расхождении при приёмке (по образцу формы ТОРГ-2)."""
    from .services.export_files import table_pdf

    r = get_object_or_404(Receipt.objects.select_related("supplier", "author"), pk=pk)
    rows = []
    for i, line in enumerate(r.lines.select_related("sku__product").order_by("pk"), start=1):
        diff = line.discrepancy()
        rows.append((i, str(line.sku), line.sku.barcode, line.expected_qty, line.scanned_qty,
                     f"{diff:+d}" if diff else "0", "недостача" if diff < 0 else ("излишек" if diff > 0 else "—")))
    data = table_pdf(
        f"Акт о расхождении при приёмке № {r.number} (ТОРГ-2)",
        ("№", "Товар", "Штрихкод", "По УПД", "Принято", "Расхождение", "Вид"),
        rows,
        details=(
            f"Организация: {settings.STORE_NAME}, склад отдела детской одежды",
            f"Поставщик: {r.supplier}     Документ поставщика: {r.invoice}"
            + (f" от {r.invoice_date:%d.%m.%Y}" if r.invoice_date else ""),
            f"Дата приёмки: {timezone.localtime(r.created_at):%d.%m.%Y}     Статус: {r.get_status_display()}",
            f"Принял: {r.author.get_full_name() or r.author.username}",
        ),
        column_widths=(.05, .36, .17, .09, .09, .12, .12),
        right_aligned=(0, 3, 4, 5),
        footer=("Кладовщик: ____________ / ____________",
                "Представитель поставщика (экспедитор): ____________ / ____________"),
        landscape_page=True,
    )
    return FileResponse(BytesIO(data), as_attachment=True, filename=f"ТОРГ-2_{r.number}.pdf")


# ---------------------------------------------------------------- склад

@role_required(*STOCK)
def journal(request):
    from django.contrib.auth import get_user_model

    from .listing import _day_start, _parse_date
    from .services.documents import resolve_numbers

    qs = (StockMovement.objects.select_related("sku__product", "cell_from", "cell_to", "user")
          .order_by("-created_at", "-pk"))
    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(document__icontains=q) | Q(sku__product__article__icontains=q)
                       | Q(sku__product__name__icontains=q) | Q(sku__barcode__contains=q))
    cell = request.GET.get("cell", "").strip()
    if cell:
        qs = qs.filter(Q(cell_from__code__iexact=cell) | Q(cell_to__code__iexact=cell))
    user = request.GET.get("user", "")
    users = get_user_model().objects.filter(pk__in=StockMovement.objects.values("user")).order_by("last_name", "username")
    if user.isdigit():
        qs = qs.filter(user_id=int(user))
    else:
        user = ""
    date_from, date_to = _parse_date(request.GET.get("from")), _parse_date(request.GET.get("to"))
    if date_from:
        qs = qs.filter(created_at__gte=_day_start(date_from))
    if date_to:
        qs = qs.filter(created_at__lt=_day_start(date_to) + timedelta(days=1))
    counts = {row["move_type"]: row["total"] for row in qs.order_by().values("move_type").annotate(total=Count("pk"))}
    t = request.GET.get("type", "")
    if t in dict(StockMovement.TYPES):
        qs = qs.filter(move_type=t)
    else:
        t = ""
    page = Paginator(qs, 30).get_page(request.GET.get("page"))
    urls = resolve_numbers(m.document for m in page.object_list)
    for m in page.object_list:
        m.doc_url = urls.get(m.document)
    types = [(code, title, counts.get(code, 0)) for code, title in StockMovement.TYPES]
    return render(request, "warehouse/journal.html", {
        "page_obj": page, "types": types, "t": t, "q": q, "cell": cell, "user_id": user, "users": users,
        "date_from": date_from.isoformat() if date_from else "", "date_to": date_to.isoformat() if date_to else "",
        "all_count": sum(counts.values()), "active": bool(t or q or cell or user or date_from or date_to)})


@login_required
def notifications(request):
    items = Notification.objects.select_related("sku__product").order_by("-created_at", "-pk")
    only_unread = request.GET.get("filter") == "unread"
    if only_unread:
        items = items.filter(is_read=False)
    page = Paginator(items, 30).get_page(request.GET.get("page"))
    return render(request, "warehouse/notifications.html",
                  {"items": page.object_list, "page_obj": page, "only_unread": only_unread,
                   "unread_total": Notification.objects.filter(is_read=False).count()})


@require_POST
@login_required
def notifications_read(request):
    """Отметить прочитанными одно уведомление (поле id) или все уведомления."""
    items = Notification.objects.filter(is_read=False)
    pk = request.POST.get("id")
    if pk:
        items = items.filter(pk=pk) if pk.isdigit() else items.none()
    updated = items.update(is_read=True)
    if not pk:
        messages.success(request, f"Отмечено прочитанными: {updated}")
    target = request.POST.get("next", "")
    if not url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}):
        target = "notifications"
    return redirect(target or "notifications")


@login_required
def api_stock(request, barcode):
    """GET /api/stock/<штрихкод>/ — остатки позиции по ячейкам (для ТСД)."""
    sku = get_object_or_404(SKU, barcode=barcode)
    return JsonResponse({"sku": str(sku), "article": sku.product.article, "total": sku.total_qty(),
                         "cells": [{"cell": s.cell.code, "zone": s.cell.zone.name, "qty": s.qty}
                                   for s in sku.stocks.filter(qty__gt=0).select_related("cell__zone")]},
                        json_dumps_params={"ensure_ascii": False, "indent": 2})
