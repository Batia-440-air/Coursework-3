"""Отчёты склада: ABC-анализ выдачи в зал, оборачиваемость, остатки по категориям, поставщики, движение."""
from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, DecimalField, ExpressionWrapper, F, Sum
from django.utils import timezone

from warehouse.models import (Category, PurchaseOrder, ReceiptLine, Shipment, ShipmentLine, Stock, StockMovement,
                              Supplier)

PERIODS = (30, 90, 180)
MONEY = DecimalField(max_digits=14, decimal_places=2)


def period_start(days):
    return timezone.now() - timedelta(days=days)


def _money(expr):
    return ExpressionWrapper(expr, output_field=MONEY)


def abc_analysis(days=90):
    """ABC-анализ моделей по стоимости выдачи в торговый зал (розничные цены): A — 80 %, B — 15 %, C — 5 %."""
    issued = (ShipmentLine.objects.filter(shipment__kind="hall", shipment__status="done",
                                          shipment__created_at__gte=period_start(days))
              .values("sku__product__article", "sku__product__name", "sku__product__category__name")
              .annotate(value=Sum(_money(F("qty") * F("sku__product__retail_price"))), units=Sum("qty"))
              .order_by("-value", "sku__product__article"))
    total = sum((row["value"] for row in issued), Decimal("0")) or Decimal("1")
    rows, cumulative = [], Decimal("0")
    for row in issued:
        before = cumulative / total * 100   # модель, на которой накопленная доля переходит границу, остаётся в группе
        cumulative += row["value"]
        group = "A" if before < 80 else ("B" if before < 95 else "C")
        rows.append({"article": row["sku__product__article"], "name": row["sku__product__name"],
                     "category": row["sku__product__category__name"], "qty": row["units"], "value": row["value"],
                     "share": float(round(row["value"] / total * 100, 1)),
                     "cum": float(round(cumulative / total * 100, 1)),
                     "group": group})
    return rows


def abc_groups(rows):
    return {g: sum(1 for r in rows if r["group"] == g) for g in "ABC"}


def stock_value():
    value = Stock.objects.aggregate(s=Sum(_money(F("qty") * F("sku__product__purchase_price"))))["s"]
    return value or Decimal("0")


def turnover_days(days=30):
    """Оборачиваемость запаса в днях = стоимость запаса / среднедневная отгрузка (в закупочных ценах)."""
    shipped = (ShipmentLine.objects.filter(shipment__status="done", shipment__created_at__gte=period_start(days))
               .aggregate(s=Sum(_money(F("qty") * F("sku__product__purchase_price"))))["s"])
    if not shipped:
        return None
    return float(round(stock_value() / (shipped / days), 1))


def stock_by_category():
    """Остатки по категориям: моделей, позиций, штук и стоимость в закупочных и розничных ценах."""
    rows = []
    for cat in Category.objects.order_by("name"):
        stocks = Stock.objects.filter(sku__product__category=cat, qty__gt=0)
        agg = stocks.aggregate(
            units=Sum("qty"), purchase=Sum(_money(F("qty") * F("sku__product__purchase_price"))),
            retail=Sum(_money(F("qty") * F("sku__product__retail_price"))))
        rows.append({"category": cat.name,
                     "models": cat.product_set.count(),
                     "positions": stocks.values("sku").distinct().count(),
                     "units": agg["units"] or 0,
                     "purchase": agg["purchase"] or Decimal("0"),
                     "retail": agg["retail"] or Decimal("0")})
    total_units = sum(r["units"] for r in rows) or 1
    for r in rows:
        r["share"] = round(r["units"] / total_units * 100, 1)
    return rows


def supplier_report(days=90):
    """Заказы и поставки по поставщикам за период: принято, недостача, излишек, точность поставок."""
    since = period_start(days)
    rows = []
    for supplier in Supplier.objects.order_by("name"):
        lines = ReceiptLine.objects.filter(receipt__supplier=supplier, receipt__status="done",
                                           receipt__created_at__gte=since)
        orders = PurchaseOrder.objects.filter(supplier=supplier, created_at__gte=since, deletion_mark=False)
        line_count = lines.count()
        exact = lines.filter(expected_qty=F("scanned_qty")).count()
        agg = lines.aggregate(expected=Sum("expected_qty"), accepted=Sum("scanned_qty"))
        shortage = sum(max(l.expected_qty - l.scanned_qty, 0) for l in lines.only("expected_qty", "scanned_qty"))
        surplus = sum(max(l.scanned_qty - l.expected_qty, 0) for l in lines.only("expected_qty", "scanned_qty"))
        rows.append({
            "supplier": supplier.name,
            "orders": orders.exclude(status="cancel").count(),
            "orders_done": orders.filter(status="done").count(),
            "receipts": lines.values("receipt").distinct().count(),
            "expected": agg["expected"] or 0,
            "accepted": agg["accepted"] or 0,
            "shortage": shortage,
            "surplus": surplus,
            "accuracy": round(exact / line_count * 100, 1) if line_count else None,
        })
    return rows


def movement_report(days=30):
    """Движение товаров за период по видам операций (по журналу движения)."""
    since = period_start(days)
    labels = dict(StockMovement.TYPES)
    rows = []
    data = (StockMovement.objects.filter(created_at__gte=since).values("move_type")
            .annotate(records=Count("pk"), units=Sum("qty")))
    by_type = {row["move_type"]: row for row in data}
    for code, label in StockMovement.TYPES:
        row = by_type.get(code, {"records": 0, "units": 0})
        rows.append({"operation": label, "records": row["records"], "units": row["units"] or 0})
    kinds = (ShipmentLine.objects.filter(shipment__status="done", shipment__created_at__gte=since)
             .values("shipment__kind").annotate(units=Sum("qty"), docs=Count("shipment", distinct=True)))
    kind_labels = dict(Shipment.KINDS)
    shipments = [{"operation": f"в т. ч. {kind_labels[k['shipment__kind']].lower()}", "records": k["docs"],
                  "units": k["units"]} for k in kinds]
    return rows, sorted(shipments, key=lambda r: r["operation"]), labels


REPORTS = {
    "abc": "ABC-анализ выдачи в торговый зал",
    "stock": "Остатки по категориям",
    "suppliers": "Заказы и поставки по поставщикам",
    "moves": "Движение товаров",
}


def build(report, days):
    """Данные отчёта в табличном виде: заголовок, шапка, строки, пояснения, правые колонки."""
    if report == "abc":
        rows = abc_analysis(days)
        groups = abc_groups(rows)
        turnover = turnover_days()
        details = (f"Период: последние {days} дн. Основа — проведённые выдачи в торговый зал в розничных ценах.",
                   "Групп, моделей: " + ", ".join(f"{g} — {n}" for g, n in groups.items())
                   + f". Оборачиваемость запаса: {str(turnover).replace('.', ',') if turnover is not None else '—'} дн.")
        headers = ("Артикул", "Модель", "Категория", "Выдано, шт.", "Стоимость, руб.", "Доля, %", "Накопл., %",
                   "Группа")
        table = [(r["article"], r["name"], r["category"], r["qty"], r["value"], r["share"], r["cum"], r["group"])
                 for r in rows]
        return {"headers": headers, "rows": table, "details": details, "money": (4,), "right": (3, 4, 5, 6),
                "widths": (.1, .27, .16, .1, .13, .08, .09, .07), "data": rows, "groups": groups,
                "turnover": turnover}
    if report == "stock":
        rows = stock_by_category()
        total = {"units": sum(r["units"] for r in rows), "purchase": sum(r["purchase"] for r in rows),
                 "retail": sum(r["retail"] for r in rows), "positions": sum(r["positions"] for r in rows),
                 "models": sum(r["models"] for r in rows)}
        headers = ("Категория", "Моделей", "Позиций в наличии", "Штук", "Доля, %", "В закупочных ценах, руб.",
                   "В розничных ценах, руб.")
        table = [(r["category"], r["models"], r["positions"], r["units"], r["share"], r["purchase"], r["retail"])
                 for r in rows]
        table.append(("Итого", total["models"], total["positions"], total["units"], 100.0, total["purchase"],
                      total["retail"]))
        return {"headers": headers, "rows": table, "details": (f"Остатки на {timezone.localtime():%d.%m.%Y %H:%M}",),
                "money": (5, 6), "right": (1, 2, 3, 4, 5, 6), "widths": (.26, .09, .13, .1, .09, .17, .16),
                "data": rows, "total": total}
    if report == "suppliers":
        rows = supplier_report(days)
        headers = ("Поставщик", "Заказов", "Выполнено", "Приёмок", "Ожидалось, шт.", "Принято, шт.",
                   "Недостача", "Излишек", "Точность, %")
        table = [(r["supplier"], r["orders"], r["orders_done"], r["receipts"], r["expected"], r["accepted"],
                  r["shortage"], r["surplus"], r["accuracy"] if r["accuracy"] is not None else "—") for r in rows]
        return {"headers": headers, "rows": table,
                "details": (f"Период: последние {days} дн. Точность — доля строк приёмки без расхождений.",),
                "money": (), "right": (1, 2, 3, 4, 5, 6, 7, 8), "widths": (.24, .08, .09, .08, .11, .1, .1, .09, .11),
                "data": rows}
    if report == "moves":
        rows, shipments, _ = movement_report(days)
        headers = ("Операция", "Записей / документов", "Штук")
        table = [(r["operation"], r["records"], r["units"]) for r in rows]
        for r in reversed(shipments):
            table.insert(3, (r["operation"], r["records"], r["units"]))
        return {"headers": headers, "rows": table, "details": (f"Период: последние {days} дн.",),
                "money": (), "right": (1, 2), "widths": (.5, .25, .25), "data": rows, "shipments": shipments}
    raise KeyError(report)
