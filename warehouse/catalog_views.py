"""Карта склада и карточка ячейки, карточка товара с полной историей, новые товары, API подбора, справка."""
from collections import defaultdict

from django import forms
from django.contrib import messages
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods

from .models import (SKU, Category, Cell, InventoryLine, Product, PurchaseOrderLine, ReceiptLine, ShipmentLine,
                     Stock, StockMovement, Supplier, TransferLine, WriteOffLine, Zone)
from .operations_forms import RussianEmptyLabel
from .permissions import MANAGE, STOCK
from .services.catalog import PAGE, search_skus, sku_items
from .services.documents import resolve_numbers
from .services.replenishment import in_transit, reorder_point
from .views import role_required


# ---------------------------------------------------------------- API для окна подбора

@require_GET
@role_required(*STOCK)
def api_skus(request):
    q = request.GET.get("q", "").strip()[:100]
    supplier = request.GET.get("supplier", "")
    category = request.GET.get("cat", "")
    qs = search_skus(q, supplier=int(supplier) if supplier.isdigit() else None,
                     category=int(category) if category.isdigit() else None,
                     in_stock=request.GET.get("instock", ""))
    found = list(qs[:PAGE + 1])
    exact = q if q.isdigit() else ""
    return JsonResponse({"items": sku_items(found[:PAGE], exact_code=exact), "more": len(found) > PAGE})


# ---------------------------------------------------------------- карта склада

@role_required(*STOCK)
def warehouse_map(request):
    q = request.GET.get("q", "").strip()
    occupied = dict(Stock.objects.values_list("cell_id").annotate(s=Sum("qty")))
    positions = dict(Stock.objects.filter(qty__gt=0).values_list("cell_id").annotate(n=Count("pk")))
    hits, found = defaultdict(int), []
    if q:
        skus = list(search_skus(q).filter(stocks__qty__gt=0).distinct()[:200])
        stocks = (Stock.objects.filter(sku__in=skus, qty__gt=0).select_related("cell", "sku__product")
                  .order_by("sku__product__article", "sku__size", "cell__code"))
        by_sku = defaultdict(list)
        for st in stocks:
            hits[st.cell_id] += st.qty
            by_sku[st.sku].append(st)
        found = [{"sku": sku, "stocks": rows, "total": sum(r.qty for r in rows)} for sku, rows in by_sku.items()]
        for cell in Cell.objects.filter(code__icontains=q):
            hits.setdefault(cell.pk, 0)
    zones = []
    for z in Zone.objects.prefetch_related("cells", "categories").order_by("pk"):
        cells = []
        for c in z.cells.all():
            occ = occupied.get(c.pk) or 0
            cells.append({"c": c, "occ": occ, "pct": min(100, int(occ / c.capacity * 100)) if c.capacity else 0,
                          "positions": positions.get(c.pk, 0), "hit": c.pk in hits, "hit_qty": hits.get(c.pk, 0)})
        zones.append({"z": z, "cells": cells})
    return render(request, "warehouse/map.html", {"zones": zones, "q": q, "found": found,
                                                  "hit_cells": len(hits)})


def _movement_rows(movements):
    movements = list(movements)
    urls = resolve_numbers(m.document for m in movements)
    for m in movements:
        m.doc_url = urls.get(m.document)
    return movements


@role_required(*STOCK)
def cell_detail(request, pk):
    cell = get_object_or_404(Cell.objects.select_related("zone"), pk=pk)
    stocks = list(Stock.objects.filter(cell=cell, qty__gt=0).select_related("sku__product__category")
                  .order_by("sku__product__article", "sku__size", "sku__color"))
    occ = sum(s.qty for s in stocks)
    movements = _movement_rows(
        StockMovement.objects.filter(Q(cell_from=cell) | Q(cell_to=cell))
        .select_related("sku__product", "cell_from", "cell_to", "user").order_by("-created_at", "-pk")[:30])
    neighbours = list(Cell.objects.filter(zone=cell.zone).order_by("code").values_list("pk", "code"))
    return render(request, "warehouse/cell_detail.html", {
        "cell": cell, "stocks": stocks, "occ": occ, "free": cell.capacity - occ,
        "pct": min(100, int(occ / cell.capacity * 100)) if cell.capacity else 0,
        "movements": movements, "neighbours": neighbours,
    })


# ---------------------------------------------------------------- карточка товара

def _effect(m):
    if m.move_type == "IN":
        return m.qty
    if m.move_type in ("SHIP", "OUT"):
        return -m.qty
    if m.move_type == "ADJ":
        return m.qty if m.cell_to_id else -m.qty
    return 0


def _document_chain(sku):
    """Все документы, в которых встречается позиция: от заказа поставщику до отгрузки и списания."""
    from django.urls import reverse

    rows = []
    for l in PurchaseOrderLine.objects.filter(sku=sku).select_related("order__supplier"):
        o = l.order
        rows.append({"date": o.created_at, "title": "Заказ поставщику", "doc": o, "url": reverse("order_detail", args=[o.pk]),
                     "qty": l.qty, "info": f"{o.supplier}" + (f", ожидается {o.expected_date:%d.%m.%Y}" if o.expected_date else "")})
    for l in ReceiptLine.objects.filter(sku=sku).select_related("receipt__supplier", "receipt__order", "cell"):
        r = l.receipt
        info = f"ожидалось {l.expected_qty}, принято {l.scanned_qty}" + (f" → ячейка {l.cell}" if l.cell else "")
        if r.order:
            info += f" · по заказу {r.order.number}"
        rows.append({"date": r.created_at, "title": "Приёмка", "doc": r, "url": reverse("receipt_detail", args=[r.pk]),
                     "qty": l.scanned_qty, "info": info})
    for l in TransferLine.objects.filter(sku=sku).select_related("transfer", "cell_from", "cell_to"):
        t = l.transfer
        rows.append({"date": t.created_at, "title": "Перемещение", "doc": t, "url": reverse("transfer_detail", args=[t.pk]),
                     "qty": l.qty, "info": f"{l.cell_from} → {l.cell_to} · {t.get_reason_display().lower()}"})
    shipments = defaultdict(lambda: {"qty": 0, "cells": []})
    for l in ShipmentLine.objects.filter(sku=sku).select_related("shipment", "cell"):
        item = shipments[l.shipment]
        item["qty"] += l.qty
        item["cells"].append(f"{l.cell}: {l.qty}")
    for s, item in shipments.items():
        rows.append({"date": s.created_at, "title": "Отгрузка", "doc": s, "url": reverse("shipment_detail", args=[s.pk]),
                     "qty": item["qty"], "info": f"{s.get_kind_display()} · из ячеек {', '.join(item['cells'])}"})
    for l in WriteOffLine.objects.filter(sku=sku).select_related("writeoff", "cell"):
        w = l.writeoff
        rows.append({"date": w.created_at, "title": "Списание", "doc": w, "url": reverse("writeoff_detail", args=[w.pk]),
                     "qty": l.qty, "info": f"{w.get_reason_display()} · ячейка {l.cell}"})
    for l in InventoryLine.objects.filter(sku=sku).select_related("inventory", "cell"):
        i = l.inventory
        actual = "—" if l.actual_qty is None else l.actual_qty
        rows.append({"date": i.created_at, "title": "Инвентаризация", "doc": i, "url": reverse("inventory_detail", args=[i.pk]),
                     "qty": actual, "info": f"ячейка {l.cell}: учёт {l.book_qty}, факт {actual}"})
    rows.sort(key=lambda r: (r["date"], r["doc"].number), reverse=True)
    return rows


class SKUParamsForm(forms.ModelForm):
    class Meta:
        model = SKU
        fields = ("min_stock", "max_stock", "box_qty")

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("min_stock") is not None and cleaned.get("max_stock") is not None \
                and cleaned["max_stock"] < cleaned["min_stock"]:
            self.add_error("max_stock", "Максимальный остаток не может быть меньше минимального.")
        return cleaned


@role_required(*STOCK)
@require_http_methods(["GET", "POST"])
def sku_card(request, pk):
    sku = get_object_or_404(SKU.objects.select_related("product__category", "product__supplier"), pk=pk)
    can_manage = request.user.is_superuser or request.user.groups.filter(name__in=MANAGE).exists()
    params = SKUParamsForm(request.POST if request.method == "POST" and can_manage else None, instance=sku)
    if request.method == "POST" and can_manage and params.is_valid():
        params.save()
        messages.success(request, "Параметры позиции сохранены.")
        return redirect("sku_card", pk=pk)
    stocks = list(Stock.objects.filter(sku=sku, qty__gt=0).select_related("cell__zone").order_by("cell__code"))
    total = sum(s.qty for s in stocks)
    movements = _movement_rows(StockMovement.objects.filter(sku=sku).select_related("cell_from", "cell_to", "user")
                               .order_by("-created_at", "-pk")[:200])
    balance = total
    for m in movements:  # остаток после операции считается от текущего назад
        m.balance = balance
        m.effect = _effect(m)
        balance -= m.effect
    return render(request, "warehouse/sku_card.html", {
        "sku": sku, "stocks": stocks, "total": total, "params": params, "can_edit_params": can_manage,
        "transit": in_transit(sku), "rop": reorder_point(sku),
        "chain": _document_chain(sku), "movements": movements,
        "siblings": sku.product.skus.order_by("size", "color"),
    })


# ---------------------------------------------------------------- новые товары

def check_digit(digits):
    total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(digits)))
    return str((10 - total % 10) % 10)


def next_barcodes(count):
    """Внутренние штрихкоды магазина: EAN-13 с префиксом 46 и короб ITF-14 на его основе."""
    codes = SKU.objects.filter(barcode__regex=r"^46\d{11}$").values_list("barcode", flat=True)
    n = max((int(c[2:12]) for c in codes), default=0)
    result = []
    for i in range(1, count + 1):
        base = f"46{n + i:010d}"
        ean = base + check_digit(base)
        box = "1" + ean[:12]
        result.append((ean, box + check_digit(box)))
    return result


def _split(text):
    return [part.strip() for part in text.replace(";", ",").split(",") if part.strip()]


class ProductForm(RussianEmptyLabel, forms.ModelForm):
    new_category = forms.CharField(label="или новая категория", max_length=100, required=False,
                                   help_text="Заполните, если нужной категории ещё нет.")

    field_order = ("article", "name", "category", "new_category", "supplier", "gender", "season",
                   "purchase_price", "retail_price")

    class Meta:
        model = Product
        fields = ("article", "name", "category", "supplier", "gender", "season", "purchase_price", "retail_price")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].required = False
        self.fields["supplier"].queryset = Supplier.objects.order_by("name")

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get("category") and not cleaned.get("new_category", "").strip():
            self.add_error("category", "Выберите категорию или впишите новую.")
        if cleaned.get("purchase_price") and cleaned.get("retail_price") and \
                cleaned["retail_price"] < cleaned["purchase_price"]:
            self.add_error("retail_price", "Розничная цена ниже закупочной.")
        return cleaned


class VariantsForm(forms.Form):
    sizes = forms.CharField(label="Размеры (рост, см)", help_text="Через запятую, например: 92, 98, 104, 110")
    colors = forms.CharField(label="Цвета", help_text="Через запятую, например: белый, розовый")
    box_qty = forms.IntegerField(label="Изделий в коробе поставщика", min_value=1, max_value=500, initial=6)
    min_stock = forms.IntegerField(label="Мин. остаток", min_value=0, initial=3)
    max_stock = forms.IntegerField(label="Макс. остаток", min_value=1, initial=24)
    barcodes = forms.CharField(
        label="Штрихкоды изделий EAN-13 (необязательно)", required=False,
        widget=forms.Textarea(attrs={"rows": 3, "placeholder": "По одному на строку, в порядке «размер × цвет»"}),
        help_text="Если поставщик не прислал штрихкоды, система присвоит внутренние коды магазина.")

    def clean(self):
        cleaned = super().clean()
        sizes, colors = _split(cleaned.get("sizes", "")), _split(cleaned.get("colors", ""))
        if not sizes:
            self.add_error("sizes", "Укажите хотя бы один размер.")
        if not colors:
            self.add_error("colors", "Укажите хотя бы один цвет.")
        if cleaned.get("max_stock") is not None and cleaned.get("min_stock") is not None \
                and cleaned["max_stock"] < cleaned["min_stock"]:
            self.add_error("max_stock", "Максимальный остаток не может быть меньше минимального.")
        codes = [c.strip() for c in cleaned.get("barcodes", "").split() if c.strip()]
        if codes:
            if len(codes) != len(sizes) * len(colors):
                self.add_error("barcodes", f"Нужно {len(sizes) * len(colors)} штрихкодов: по одному на каждое сочетание.")
            for code in codes:
                if not (code.isdigit() and len(code) == 13 and check_digit(code[:12]) == code[12]):
                    self.add_error("barcodes", f"{code}: неверный EAN-13 (13 цифр с контрольной).")
            taken = set(SKU.objects.filter(barcode__in=codes).values_list("barcode", flat=True))
            if taken:
                self.add_error("barcodes", "Уже есть в справочнике: " + ", ".join(sorted(taken)))
        cleaned["size_list"], cleaned["color_list"], cleaned["code_list"] = sizes, colors, codes
        return cleaned


def _create_variants(product, data):
    existing = set(product.skus.values_list("size", "color"))
    combos = [(size, color) for size in data["size_list"] for color in data["color_list"]]
    fresh = [c for c in combos if c not in existing]
    if data["code_list"]:
        codes = [(code, None) for (size_color, code) in zip(combos, data["code_list"]) if size_color in fresh]
    else:
        codes = next_barcodes(len(fresh))
    created = []
    for (size, color), (ean, box) in zip(fresh, codes):
        if box is None:
            box = "1" + ean[:12]
            box += check_digit(box)
        created.append(SKU.objects.create(product=product, size=size, color=color, barcode=ean, box_barcode=box,
                                          box_qty=data["box_qty"], min_stock=data["min_stock"],
                                          max_stock=data["max_stock"]))
    return created, len(combos) - len(fresh)


@role_required(*MANAGE)
@require_http_methods(["GET", "POST"])
def product_create(request):
    data = request.POST if request.method == "POST" else None
    form, variants = ProductForm(data), VariantsForm(data)
    if data is not None and form.is_valid() and variants.is_valid():
        with transaction.atomic():
            product = form.save(commit=False)
            if form.cleaned_data["new_category"].strip():
                product.category, _ = Category.objects.get_or_create(name=form.cleaned_data["new_category"].strip())
            product.save()
            created, _ = _create_variants(product, variants.cleaned_data)
        messages.success(request, f"Модель {product.article} добавлена: позиций (размер × цвет) — {len(created)}. "
                                  "Закажите её у поставщика или примите поставку — товар появится на складе.")
        return redirect("sku_card", pk=created[0].pk)
    return render(request, "warehouse/product_form.html", {"form": form, "variants": variants, "product": None})


@role_required(*MANAGE)
@require_http_methods(["GET", "POST"])
def variant_add(request, pk):
    product = get_object_or_404(Product, pk=pk)
    variants = VariantsForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and variants.is_valid():
        with transaction.atomic():
            created, skipped = _create_variants(product, variants.cleaned_data)
        if created:
            messages.success(request, f"Добавлено позиций: {len(created)}" + (f", уже были: {skipped}" if skipped else ""))
            return redirect("sku_card", pk=created[0].pk)
        messages.info(request, "Все эти сочетания размера и цвета уже есть в справочнике.")
        return redirect("sku_card", pk=product.skus.first().pk)
    return render(request, "warehouse/product_form.html", {"form": None, "variants": variants, "product": product})
