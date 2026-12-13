"""Реестр складских документов: ссылки по номеру, правила редактирования и пометки на удаление."""
from dataclasses import dataclass

from django.urls import reverse

from warehouse.models import Inventory, PurchaseOrder, Receipt, Shipment, Transfer, WriteOff
from warehouse.permissions import MANAGE, STOCK

OPEN = {"draft", "progress"}


@dataclass(frozen=True)
class DocType:
    kind: str
    model: type
    prefix: str
    title: str
    detail_route: str
    edit_route: str | None
    roles: tuple


DOC_TYPES = {
    "order": DocType("order", PurchaseOrder, "ЗП", "Заказ поставщику", "order_detail", "order_edit", MANAGE),
    "receipt": DocType("receipt", Receipt, "ПР", "Приёмка", "receipt_detail", "receipt_edit", STOCK),
    "transfer": DocType("transfer", Transfer, "ПМ", "Перемещение", "transfer_detail", "transfer_edit", STOCK),
    "shipment": DocType("shipment", Shipment, "ОТ", "Отгрузка", "shipment_detail", "shipment_edit", STOCK),
    "writeoff": DocType("writeoff", WriteOff, "СП", "Акт списания", "writeoff_detail", "writeoff_edit", MANAGE),
    "inventory": DocType("inventory", Inventory, "ИНВ", "Инвентаризация", "inventory_detail", None, MANAGE),
}
BY_MODEL = {t.model: t for t in DOC_TYPES.values()}


def doc_type(document):
    return BY_MODEL[type(document)]


def type_by_number(number):
    prefix = (number or "").split("-", 1)[0]
    return next((t for t in DOC_TYPES.values() if t.prefix == prefix), None)


def detail_url(document):
    return reverse(doc_type(document).detail_route, args=[document.pk])


def resolve_numbers(numbers):
    """Номера документов → ссылки на их карточки (одним запросом на каждый вид документа)."""
    grouped = {}
    for number in set(numbers):
        t = type_by_number(number)
        if t:
            grouped.setdefault(t, []).append(number)
    urls = {}
    for t, items in grouped.items():
        for pk, number in t.model.objects.filter(number__in=items).values_list("pk", "number"):
            urls[number] = reverse(t.detail_route, args=[pk])
    return urls


def edit_block_reason(document):
    """Почему документ нельзя изменить; None — можно."""
    if document.deletion_mark:
        return "Документ помечен на удаление."
    if isinstance(document, PurchaseOrder):
        if document.status == "draft":
            return None
        if document.status == "progress" and not document.receipts.exists():
            return None
        return "Заказ можно изменить, пока по нему не начата приёмка."
    if isinstance(document, Inventory):
        return "Опись формируется по учётным остаткам зоны: вносите только фактические количества."
    if document.status not in OPEN:
        return "Проведённый или отменённый документ изменить нельзя."
    return None


def can_edit(document):
    return edit_block_reason(document) is None


def mark_block_reason(document):
    """Почему документ нельзя пометить на удаление; None — можно."""
    if document.deletion_mark:
        return None  # снять пометку можно всегда
    if isinstance(document, PurchaseOrder):
        if document.receipts.filter(deletion_mark=False).exists():
            return "По заказу есть приёмки. Сначала пометьте на удаление их."
        if document.status in {"partial", "done"}:
            return "Заказ уже получен: его поставки отражены в остатках."
        return None
    if document.status == "done":
        return ("Проведённый документ нельзя пометить: его движения уже записаны в журнал и остатки. "
                "Исправьте ошибку новым документом — перемещением, списанием или инвентаризацией.")
    return None


def delete_block_reason(document):
    """Проверка ссылок перед окончательным удалением (как «Удаление помеченных объектов» в 1С)."""
    if not document.deletion_mark:
        return "Документ не помечен на удаление."
    if document.status == "done":
        return "Документ проведён."
    if isinstance(document, PurchaseOrder):
        receipts = list(document.receipts.values_list("number", flat=True))
        if receipts:
            return "На заказ ссылаются приёмки: " + ", ".join(receipts)
    return None


def marked_documents():
    rows = []
    for t in DOC_TYPES.values():
        qs = t.model.objects.filter(deletion_mark=True).select_related("author").order_by("created_at", "pk")
        for document in qs:
            rows.append({"type": t, "doc": document, "url": reverse(t.detail_route, args=[document.pk]),
                         "blocked": delete_block_reason(document)})
    rows.sort(key=lambda r: r["doc"].created_at)
    return rows
