"""Настройки табличной части документа для редактора строк (кнопка «Добавить» и окно подбора)."""
from django.urls import reverse

from .models import SKU, Cell
from .services.catalog import categories, cell_options, items_by_id

FIELDS = {
    "order": ("sku", "qty"),
    "receipt": ("sku", "qty"),
    "shipment": ("sku", "qty"),
    "writeoff": ("sku", "cell", "qty"),
    "transfer": ("sku", "cell_from", "cell_to", "qty"),
}


def _pk(value):
    if isinstance(value, (SKU, Cell)):
        return value.pk
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def editor_config(formset, mode, *, supplier_field=None, strict_supplier=False, extra=None):
    fields = FIELDS[mode]
    rows = []
    for form in formset.forms:
        source = {name: form[name].value() for name in fields} if formset.is_bound else \
            {name: form.initial.get(name) for name in fields}
        sku = _pk(source.get("sku"))
        if sku is None:
            continue
        row = {"sku": sku, "qty": source.get("qty") or ""}
        for name in ("cell", "cell_from", "cell_to"):
            if name in fields:
                row[name] = _pk(source.get(name))
        if formset.is_bound:
            row["errors"] = {name: [str(e) for e in errors] for name, errors in form.errors.items()}
        rows.append(row)
    items = items_by_id([row["sku"] for row in rows])
    summary = []
    for number, row in enumerate(rows, start=1):
        messages_ = [m for errors in row.get("errors", {}).values() for m in errors]
        if messages_:
            item = items.get(row["sku"])
            name = f"{item['article']} {item['name']}, р.{item['size']}, {item['color']}" if item else "товар"
            summary.append(f"Строка {number} ({name}): " + " ".join(messages_))
    config = {
        "mode": mode,
        "prefix": formset.prefix,
        "api": reverse("api_skus"),
        "rows": [row | {"item": items[row["sku"]]} for row in rows if row["sku"] in items],
        "categories": categories(),
        "supplierField": supplier_field,
        "strictSupplier": strict_supplier,
        "cells": cell_options() if mode == "transfer" else [],
        "summary": summary,
    }
    config.update(extra or {})
    return config


def initial_from_query(request, mode):
    """Подстановка строки из ссылки, например «Переместить» или «Списать» на карточке ячейки."""
    sku = _pk(request.GET.get("sku"))
    if sku is None or not SKU.objects.filter(pk=sku).exists():
        return []
    row = {"sku": sku, "qty": 1}
    cell = _pk(request.GET.get("cell"))
    if cell is not None and Cell.objects.filter(pk=cell).exists():
        if mode == "transfer":
            row["cell_from"] = cell
        elif mode == "writeoff":
            row["cell"] = cell
    return [row]
