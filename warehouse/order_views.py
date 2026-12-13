"""Заказы поставщикам: журнал, создание, автозаказ, печать, письмо поставщику, закрытие."""
import logging
import re
from email.policy import SMTP
from io import BytesIO

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import F, Sum
from django.http import FileResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .models import PurchaseOrder, PurchaseOrderLine, Supplier
from .operations_forms import OrderForm, order_lines_formset
from .operations_views import _active_lines, _new_document
from .services import replenishment
from .services.export_files import table_pdf
from .document_views import document_state
from .line_editor import editor_config, initial_from_query
from .listing import filter_documents
from .services.documents import edit_block_reason
from .views import MANAGE, STOCK, role_required

logger = logging.getLogger(__name__)
ORDER_HEADERS = ("№", "Артикул", "Позиция", "Штрихкод", "Кол-во, шт.", "Цена, руб.", "Сумма, руб.")


def _amount(value):
    return f"{value:,.2f}".replace(",", " ").replace(".", ",")


def _date(value):
    return value.strftime("%d.%m.%Y") if value else "—"


ORDER_STATUSES = [
    ("open", "Открытые", ("draft", "progress", "partial")),
    ("draft", "Черновики", ("draft",)),
    ("progress", "Отправлены поставщику", ("progress",)),
    ("partial", "Получены частично", ("partial",)),
    ("done", "Выполненные", ("done",)),
    ("cancel", "Отменённые", ("cancel",)),
]


@role_required(*STOCK)
def orders(request):
    queryset = (PurchaseOrder.objects.select_related("supplier")
                .annotate(total_amount=Sum(F("lines__qty") * F("lines__price")), units=Sum("lines__qty"))
                .order_by("-created_at", "-pk"))
    queryset, filters = filter_documents(
        request, queryset, search=("number", "comment", "supplier__name", "lines__sku__product__name",
                                   "lines__sku__product__article", "lines__sku__barcode"),
        statuses=ORDER_STATUSES, placeholder="Номер, поставщик, товар или штрихкод",
        selects=[("supplier", "Поставщик", Supplier.objects.order_by("name").values_list("pk", "name"), "supplier_id"),
                 ("type", "Тип", [("1", "Автоматические"), ("0", "Ручные")], "auto_created")])
    page = Paginator(queryset, 25).get_page(request.GET.get("page"))
    deficits = replenishment.check_min_stock() if filters["status"] not in ("done", "cancel") else []
    return render(request, "warehouse/orders.html", {
        "orders": page.object_list, "page_obj": page, "filters": filters, "deficits": deficits,
    })


def _order_form(request, order=None):
    data = request.POST if request.method == "POST" else None
    form = OrderForm(data, instance=order)
    form.fields["supplier"].queryset = Supplier.objects.order_by("name")
    if order is not None:
        form.fields["creation_key"].required = False
    header_valid = form.is_valid()
    supplier = form.cleaned_data.get("supplier") if form.is_bound and header_valid else None
    if order is not None:
        initial = [{"sku": line.sku_id, "qty": line.qty} for line in order.lines.order_by("pk")]
    else:
        initial = initial_from_query(request, "order")
    lines = order_lines_formset(data, prefix="lines", supplier=supplier, initial=None if data is not None else initial)
    if header_valid and lines.is_valid():
        with transaction.atomic():
            if order is None:
                order, created = _new_document(form, request.user, "ЗП")
                old_prices = {}
            else:
                locked = PurchaseOrder.objects.select_for_update().get(pk=order.pk)
                reason = edit_block_reason(locked)
                if reason:
                    messages.error(request, reason)
                    return redirect("order_detail", pk=order.pk)
                form.save()
                old_prices = dict(order.lines.values_list("sku_id", "price"))
                order.lines.all().delete()
                created = True
            if created:
                PurchaseOrderLine.objects.bulk_create([
                    PurchaseOrderLine(order=order, sku=line["sku"], qty=line["qty"],
                                      price=old_prices.get(line["sku"].pk, line["sku"].product.purchase_price))
                    for line in _active_lines(lines)
                ])
        if created and not old_prices:
            messages.success(request, f"Создан заказ {order.number}")
        elif created:
            text = f"Заказ {order.number} изменён."
            if order.status == "progress":
                text += " Он уже был отправлен поставщику — отправьте исправленную версию ещё раз."
            messages.success(request, text)
        return redirect("order_detail", pk=order.pk)
    leads = {str(pk): days for pk, days in Supplier.objects.values_list("pk", "lead_time_days")}
    return render(request, "warehouse/operation_form.html", {
        "form": form, "lines": lines, "kind": "order", "back_route": "orders", "editing": order is not None,
        "title": f"Изменение заказа {order.number}" if order else "Новый заказ поставщику",
        "back_url": reverse("order_detail", args=[order.pk]) if order else "",
        "editor": editor_config(lines, "order", supplier_field="supplier", strict_supplier=True,
                                extra={"leadTimes": leads}),
    })


@role_required(*MANAGE)
@require_http_methods(["GET", "POST"])
def order_create(request):
    return _order_form(request)


@role_required(*MANAGE)
@require_http_methods(["GET", "POST"])
def order_edit(request, pk):
    order = get_object_or_404(PurchaseOrder, pk=pk)
    reason = edit_block_reason(order)
    if reason:
        messages.error(request, reason)
        return redirect("order_detail", pk=pk)
    return _order_form(request, order)


@require_POST
@role_required(*MANAGE)
def auto_orders(request):
    created = replenishment.create_auto_orders(request.user)
    if created:
        messages.success(request, "Сформированы заказы: " + ", ".join(o.number for o in created))
    else:
        messages.info(request, "Позиций ниже точки заказа нет — заказывать нечего.")
    return redirect("orders")


@role_required(*STOCK)
def order_detail(request, pk):
    order = get_object_or_404(PurchaseOrder.objects.select_related("supplier", "author"), pk=pk)
    progress = replenishment.order_progress(order)
    totals = {"qty": sum(p["line"].qty for p in progress), "received": sum(p["received"] for p in progress),
              "left": sum(p["left"] for p in progress)}
    return render(request, "warehouse/order_detail.html", {
        "o": order, "progress": progress, "totals": totals,
        "receipts": order.receipts.select_related("author").order_by("created_at", "pk"),
        "supplier_smtp_enabled": getattr(settings, "SUPPLIER_SMTP_ENABLED", False),
        "doc_state": document_state(request, order),
    })


def _order_pdf(order):
    lines = list(order.lines.select_related("sku__product").order_by("pk"))
    rows = [(i, line.sku.product.article, str(line.sku), line.sku.barcode, line.qty, _amount(line.price),
             _amount(line.qty * line.price)) for i, line in enumerate(lines, 1)]
    details = [
        f"Поставщик: {order.supplier}" + (f", ИНН {order.supplier.inn}" if order.supplier.inn else ""),
        f"Заказчик: {settings.STORE_NAME}, склад отдела детской одежды",
        f"Дата заказа: {_date(timezone.localtime(order.created_at).date())}     "
        f"Ожидаемая поставка: {_date(order.expected_date)}",
    ]
    if order.comment:
        details.append(f"Комментарий: {order.comment}")
    total = sum((line.qty * line.price for line in lines), 0)
    return table_pdf(
        f"Заказ поставщику № {order.number}", ORDER_HEADERS, rows, details=details,
        column_widths=(.05, .11, .36, .17, .1, .1, .11), right_aligned=(0, 4, 5, 6),
        footer=(f"Итого: {sum(line.qty for line in lines)} шт. на сумму {_amount(total)} руб.",
                "Заказ составил: ____________ / ____________"),
    )


@require_GET
@role_required(*STOCK)
def order_print(request, pk):
    order = get_object_or_404(PurchaseOrder.objects.select_related("supplier"), pk=pk)
    return FileResponse(BytesIO(_order_pdf(order)), as_attachment=True, filename=f"Заказ_{order.number}.pdf",
                        content_type="application/pdf")


@require_POST
@role_required(*MANAGE)
@transaction.atomic
def order_send(request, pk):
    """Письмо поставщику с заказом в PDF: через SMTP, если он настроен, иначе черновик .eml для почтовой программы."""
    order = get_object_or_404(PurchaseOrder.objects.select_related("supplier").select_for_update(of=("self",)),
                              pk=pk)
    if not order.is_open() or order.deletion_mark:
        messages.error(request, "Письмо можно подготовить только для открытого заказа.")
        return redirect("order_detail", pk=pk)
    if not order.lines.exists():
        messages.error(request, "В заказе нет позиций для отправки.")
        return redirect("order_detail", pk=pk)
    smtp_enabled = getattr(settings, "SUPPLIER_SMTP_ENABLED", False)
    address = order.supplier.email.strip()
    try:
        validate_email(address)
    except ValidationError:
        address = ""
    if re.fullmatch(r".+@example\.(ru|com)", address, flags=re.IGNORECASE):
        address = ""  # учебные адреса из seed_demo
    if smtp_enabled and not address:
        messages.error(request, "Укажите действующий e-mail в карточке поставщика.")
        return redirect("order_detail", pk=pk)

    body = (f"Здравствуйте!\n\nВо вложении заказ {order.number} от {settings.STORE_NAME} "
            f"(склад отдела детской одежды). Ожидаемая дата поставки: {_date(order.expected_date)}.\n\n"
            "Просим подтвердить заказ и срок поставки. В ведомости поставки укажите штрихкоды изделий "
            "и количество по каждой позиции.\n")
    message = EmailMessage(subject=f"{settings.STORE_NAME}: заказ {order.number}", body=body,
                           to=[address] if address else [], headers={} if smtp_enabled else {"X-Unsent": "1"})
    message.attach(f"Заказ_{order.number}.pdf", _order_pdf(order), "application/pdf")
    if not smtp_enabled:
        return FileResponse(BytesIO(message.message(policy=SMTP).as_bytes()), as_attachment=True,
                            filename=f"Заказ_{order.number}.eml", content_type="message/rfc822")
    try:
        delivered = message.send()
    except (OSError, ValueError):
        logger.exception("Не удалось отправить заказ %s", order.pk)
        delivered = 0
    if delivered != 1:
        messages.error(request, "Почтовый сервер не подтвердил отправку. Проверьте настройки SMTP.")
        return redirect("order_detail", pk=pk)
    order.supplier_sent_at = timezone.now()
    if order.status == "draft":
        order.status = "progress"
    order.save(update_fields=["status", "supplier_sent_at"])
    messages.success(request, f"Заказ {order.number} отправлен поставщику на {address}.")
    return redirect("order_detail", pk=pk)


@require_POST
@role_required(*MANAGE)
def order_mark_sent(request, pk):
    """Отметить, что заказ передан поставщику (письмо отправлено вручную или по телефону)."""
    with transaction.atomic():
        order = get_object_or_404(PurchaseOrder.objects.select_for_update(), pk=pk)
        if order.status != "draft" or order.deletion_mark:
            messages.error(request, "Отметить отправку можно только у черновика.")
            return redirect("order_detail", pk=pk)
        order.status = "progress"
        order.supplier_sent_at = timezone.now()
        order.save(update_fields=["status", "supplier_sent_at"])
    messages.success(request, f"Заказ {order.number} отмечен как отправленный поставщику.")
    return redirect("order_detail", pk=pk)


@require_POST
@role_required(*MANAGE)
def order_close(request, pk):
    """Закрыть заказ: частично полученный — без ожидания остатка, неотгруженный — отменить."""
    with transaction.atomic():
        order = get_object_or_404(PurchaseOrder.objects.select_for_update(), pk=pk)
        if not order.is_open():
            messages.error(request, "Заказ уже закрыт.")
            return redirect("order_detail", pk=pk)
        if order.receipts.filter(status__in=("draft", "progress")).exists():
            messages.error(request, "По заказу есть непроведённая приёмка. Сначала проведите или удалите её.")
            return redirect("order_detail", pk=pk)
        if order.status == "partial":
            order.status = "done"
            note = "Закрыт с недопоставкой"
        else:
            order.status = "cancel"
            note = "Отменён"
        order.comment = f"{order.comment}; {note}".strip("; ")[:255]
        order.save(update_fields=["status", "comment"])
    messages.success(request, f"Заказ {order.number}: {note.lower()}.")
    return redirect("order_detail", pk=pk)
