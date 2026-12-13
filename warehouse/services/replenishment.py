"""Заказы поставщикам: потребность по минимальным остаткам, автозаказ и выполнение заказа приёмками."""
from collections import defaultdict
from datetime import timedelta
from math import ceil

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from warehouse.models import (SKU, Notification, PurchaseOrder, PurchaseOrderLine, ReceiptLine,
                              ShipmentLine, Stock)
from warehouse.services.numbering import lock_document_numbers, next_number

OPEN = ("draft", "progress", "partial")


def avg_daily_issue(sku, days=30):
    """Средняя выдача позиции в торговый зал за день по проведённым отгрузкам."""
    since = timezone.now() - timedelta(days=days)
    issued = (ShipmentLine.objects.filter(sku=sku, shipment__kind="hall", shipment__status="done",
                                          shipment__created_at__gte=since)
              .aggregate(s=Sum("qty"))["s"] or 0)
    return issued / days


def received_by_order(order):
    """Сколько каждой позиции заказа уже принято проведёнными приёмками: {sku_id: шт.}."""
    rows = (ReceiptLine.objects.filter(receipt__order=order, receipt__status="done")
            .values("sku_id").annotate(s=Sum("scanned_qty")))
    return {r["sku_id"]: r["s"] or 0 for r in rows}


def order_progress(order):
    """Строки заказа с заказанным, принятым и оставшимся количеством."""
    got = received_by_order(order)
    result = []
    for line in order.lines.select_related("sku__product").order_by("pk"):
        received = got.get(line.sku_id, 0)
        result.append({"line": line, "received": received, "left": max(line.qty - received, 0)})
    return result


def in_transit(sku):
    """Заказано у поставщика, но ещё не принято (по открытым заказам)."""
    total = 0
    for line in PurchaseOrderLine.objects.filter(sku=sku, order__status__in=OPEN, order__deletion_mark=False).select_related("order"):
        received = (ReceiptLine.objects.filter(receipt__order=line.order, receipt__status="done", sku=sku)
                    .aggregate(s=Sum("scanned_qty"))["s"] or 0)
        total += max(line.qty - received, 0)
    return total


def reorder_point(sku):
    """Точка заказа = минимальный остаток + ожидаемая выдача в зал за срок поставки."""
    return sku.min_stock + ceil(avg_daily_issue(sku) * sku.product.supplier.lead_time_days)


def order_quantity(sku, free):
    """Сколько заказать: до максимального остатка, целыми коробами поставщика."""
    need = max(sku.max_stock - free, 1)
    box = max(sku.box_qty, 1)
    return ceil(need / box) * box


def check_min_stock():
    """Позиции, у которых остаток вместе с заказанным не выше точки заказа."""
    stock = dict(Stock.objects.values("sku_id").annotate(s=Sum("qty")).values_list("sku_id", "s"))
    result = []
    for sku in SKU.objects.select_related("product__supplier").order_by("product__article", "size", "color"):
        on_hand = stock.get(sku.pk, 0) or 0
        transit = in_transit(sku)
        rop = reorder_point(sku)
        if on_hand + transit <= rop:
            result.append({"sku": sku, "stock": on_hand, "transit": transit, "rop": rop,
                           "order_qty": order_quantity(sku, on_hand + transit)})
    return result


@transaction.atomic
def create_auto_orders(user):
    """Группирует позиции ниже точки заказа по поставщикам и создаёт черновики заказов."""
    lock_document_numbers(PurchaseOrder)
    by_supplier = defaultdict(list)
    for item in check_min_stock():
        by_supplier[item["sku"].product.supplier].append(item)
    orders = []
    for supplier, items in sorted(by_supplier.items(), key=lambda pair: pair[0].name):
        order = PurchaseOrder.objects.create(
            number=next_number(PurchaseOrder, "ЗП"), supplier=supplier, author=user, auto_created=True,
            expected_date=timezone.localdate() + timedelta(days=supplier.lead_time_days),
            comment="Сформирован автоматически по точке заказа")
        PurchaseOrderLine.objects.bulk_create([
            PurchaseOrderLine(order=order, sku=item["sku"], qty=item["order_qty"],
                              price=item["sku"].product.purchase_price) for item in items])
        for item in items:
            if item["stock"] <= item["sku"].min_stock:
                Notification.objects.create(
                    level="crit" if item["stock"] == 0 else "warn", sku=item["sku"],
                    text=f"Мало товара: «{item['sku']}» — остаток {item['stock']} шт., включено в {order.number}"[:255])
        orders.append(order)
    return orders


def refresh_order_status(order):
    """Пересчитывает статус заказа после проведения приёмки по нему."""
    progress = order_progress(order)
    if not progress or order.status == "cancel":
        return order.status
    if all(p["left"] == 0 for p in progress):
        order.status = "done"
    elif any(p["received"] for p in progress):
        order.status = "partial"
    order.save(update_fields=["status"])
    return order.status
