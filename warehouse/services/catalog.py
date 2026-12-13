"""Каталог товаров для окна подбора «Добавить»: поиск, остатки по ячейкам, данные для строк документа."""
from collections import defaultdict

from django.db.models import Q, Sum

from warehouse.models import SKU, Cell, Category, Stock

PAGE = 60


def search_skus(q="", supplier=None, category=None, in_stock=""):
    """Поиск позиций: каждое слово запроса ищется в артикуле, названии, размере, цвете или штрихкодах."""
    qs = SKU.objects.select_related("product__supplier", "product__category").order_by(
        "product__article", "size", "color", "pk")
    for word in q.split():
        qs = qs.filter(Q(product__article__icontains=word) | Q(product__name__icontains=word)
                       | Q(size__iexact=word) | Q(color__icontains=word)
                       | Q(barcode__startswith=word) | Q(box_barcode__startswith=word))
    if supplier:
        qs = qs.filter(product__supplier_id=supplier)
    if category:
        qs = qs.filter(product__category_id=category)
    if in_stock == "sto":
        qs = qs.filter(stocks__qty__gt=0, stocks__cell__zone__zone_type="STO").distinct()
    elif in_stock == "any":
        qs = qs.filter(stocks__qty__gt=0).distinct()
    return qs


def sku_items(skus, exact_code=""):
    """Позиции → словари для JavaScript: описание, остаток в зоне хранения и раскладка по ячейкам."""
    skus = list(skus)
    cells = defaultdict(list)
    for st in (Stock.objects.filter(sku__in=skus, qty__gt=0).select_related("cell__zone")
               .order_by("cell__code")):
        cells[st.sku_id].append({"id": st.cell_id, "code": st.cell.code, "qty": st.qty,
                                 "zone_type": st.cell.zone.zone_type})
    items = []
    for sku in skus:
        product = sku.product
        exact = ""
        if exact_code and sku.barcode == exact_code:
            exact = "item"
        elif exact_code and sku.box_barcode == exact_code:
            exact = "box"
        items.append({
            "id": sku.pk, "article": product.article, "name": product.name, "size": sku.size, "color": sku.color,
            "barcode": sku.barcode, "box": sku.box_qty, "supplier_id": product.supplier_id,
            "supplier": product.supplier.name, "category": product.category.name,
            "price": str(product.purchase_price),
            "stock": sum(c["qty"] for c in cells[sku.pk] if c["zone_type"] == "STO"),
            "cells": cells[sku.pk], "exact": exact,
        })
    return items


def items_by_id(ids):
    skus = SKU.objects.select_related("product__supplier", "product__category").filter(pk__in=ids)
    return {item["id"]: item for item in sku_items(skus)}


def cell_options():
    """Все ячейки со свободным местом — для выбора ячейки назначения при перемещении."""
    occupied = dict(Stock.objects.values_list("cell_id").annotate(s=Sum("qty")))
    return [{"id": c.pk, "code": c.code, "zone": c.zone.name, "zone_type": c.zone.zone_type,
             "free": c.capacity - (occupied.get(c.pk) or 0)}
            for c in Cell.objects.select_related("zone").order_by("code")]


def categories():
    return [{"id": c.pk, "name": c.name} for c in Category.objects.order_by("name")]
