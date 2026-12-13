"""Сервисный слой: бизнес-логика складских операций."""
from django.db import transaction
from django.db.models import F, Q, Sum
from django.utils import timezone

from warehouse.models import (SKU, Cell, Notification, PurchaseOrder, Receipt, ReceiptLine, Shipment,
                              ShipmentLine, Stock, StockMovement, Transfer)


class StockError(Exception):
    pass


MARKED_ERROR = "Документ помечен на удаление. Снимите пометку, чтобы продолжить работу с ним."


def ensure_not_marked(document):
    if document.deletion_mark:
        raise StockError(MARKED_ERROR)


def change_stock(sku, cell, delta, move_type, document, user, cell_from=None, cell_to=None, when=None):
    """Единая точка изменения остатка: обновляет таблицу остатков и пишет запись в журнал."""
    stock, _ = Stock.objects.select_for_update().get_or_create(sku=sku, cell=cell, defaults={"qty": 0})
    if stock.qty + delta < 0:
        raise StockError(f"Недостаточно товара «{sku}» в ячейке {cell.code}: есть {stock.qty}, нужно {-delta}")
    stock.qty = F("qty") + delta
    stock.save(update_fields=["qty"])
    StockMovement.objects.create(
        created_at=when or timezone.now(), move_type=move_type, sku=sku, qty=abs(delta), document=document, user=user,
        cell_from=cell_from if cell_from is not None else (cell if delta < 0 else None),
        cell_to=cell_to if cell_to is not None else (cell if delta > 0 else None),
    )


def suggest_cell(sku, qty):
    """Алгоритм автоматического выбора ячейки хранения.

    1) ячейка зоны хранения, где эта позиция уже лежит и хватает места;
    2) ячейка зоны, профилированной под категорию товара, с наибольшим свободным местом;
    3) любая ячейка зоны хранения с достаточным свободным местом.
    """
    storage = Cell.objects.filter(zone__zone_type="STO").order_by("code")
    for st in Stock.objects.filter(sku=sku, cell__in=storage, qty__gt=0).select_related("cell").order_by("cell__code"):
        if st.cell.free() >= qty:
            return st.cell
    by_profile = [c for c in storage.filter(zone__categories=sku.product.category) if c.free() >= qty]
    if by_profile:
        return max(by_profile, key=lambda c: c.free())
    rest = [c for c in storage if c.free() >= qty]
    if rest:
        return max(rest, key=lambda c: c.free())
    raise StockError("Нет свободных ячеек достаточной вместимости")


def find_by_code(code):
    """Поиск позиции по отсканированному коду.

    Возвращает (позиция, количество): штрихкод изделия EAN-13 даёт 1 шт.,
    штрихкод короба ITF-14 — количество изделий в коробе.
    """
    sku = SKU.objects.select_related("product").filter(barcode=code).first()
    if sku:
        return sku, 1
    sku = SKU.objects.select_related("product").filter(box_barcode=code).first()
    if sku:
        return sku, sku.box_qty
    return None, 0


@transaction.atomic
def register_scan(receipt, code):
    """Учесть одно сканирование в документе приёмки. Возвращает строку и добавленное количество."""
    locked = Receipt.objects.select_for_update().get(pk=receipt.pk)
    if locked.status not in {"draft", "progress"}:
        raise StockError("Приёмка уже проведена или отменена")
    ensure_not_marked(locked)
    sku, qty = find_by_code(code)
    if sku is None:
        raise LookupError(f"Штрихкод {code} не найден в справочнике товаров")
    line, _ = ReceiptLine.objects.select_for_update().get_or_create(
        receipt=locked, sku=sku, defaults={"expected_qty": 0})
    line.scanned_qty = F("scanned_qty") + qty
    line.save(update_fields=["scanned_qty"])
    line.refresh_from_db()
    if locked.status == "draft":
        locked.status = "progress"
        locked.save(update_fields=["status"])
    return line, qty


@transaction.atomic
def post_receipt(receipt, user):
    """Проведение приёмки: оприходование отсканированного количества по ячейкам и контроль расхождений."""
    locked = Receipt.objects.select_for_update().get(pk=receipt.pk)
    if locked.status not in {"draft", "progress"}:
        raise StockError("Приёмка уже проведена или отменена")
    ensure_not_marked(locked)
    lines = list(locked.lines.select_related("sku__product", "cell").order_by("pk"))
    if not any(line.scanned_qty for line in lines):
        raise StockError("Отсканируйте хотя бы одну единицу товара перед проведением")

    # Блокируем возможные ячейки размещения в том же порядке, что и при перемещении.
    selected = [line.cell_id for line in lines if line.cell_id and line.scanned_qty]
    list(Cell.objects.filter(Q(zone__zone_type="STO") | Q(pk__in=selected)).order_by("pk")
         .select_for_update(of=("self",), no_key=True).values_list("pk", flat=True))

    for line in lines:
        if line.scanned_qty:
            if line.cell is None:
                line.cell = suggest_cell(line.sku, line.scanned_qty)
            if line.cell.free() < line.scanned_qty:
                raise StockError(f"В ячейке {line.cell.code} недостаточно свободного места")
            line.save(update_fields=["cell"])
            change_stock(line.sku, line.cell, line.scanned_qty, "IN", locked.number, user)
        if line.discrepancy() != 0:
            Notification.objects.create(
                level="warn", sku=line.sku,
                text=f"{locked.number}: расхождение {line.discrepancy():+d} шт. по «{line.sku}»"[:255])
    locked.status = "done"
    locked.save(update_fields=["status"])
    receipt.status = locked.status
    if locked.order_id:
        from warehouse.services.replenishment import refresh_order_status

        order = PurchaseOrder.objects.select_for_update().get(pk=locked.order_id)
        refresh_order_status(order)


@transaction.atomic
def post_transfer(transfer, user):
    """Обновляет оба остатка и записывает движение ровно один раз."""
    from collections import defaultdict

    transfer = Transfer.objects.select_for_update().get(pk=transfer.pk)
    if transfer.status == "done":
        raise StockError("Перемещение уже проведено")
    if transfer.status not in {"draft", "progress"}:
        raise StockError("Этот документ нельзя провести")
    ensure_not_marked(transfer)

    lines = list(transfer.lines.select_related("sku__product", "cell_from", "cell_to").order_by("pk"))
    if not lines:
        raise StockError("Добавьте хотя бы одну строку перемещения")

    cell_ids = {line.cell_from_id for line in lines} | {line.cell_to_id for line in lines}
    cells = {
        cell.pk: cell for cell in Cell.objects.filter(pk__in=cell_ids).order_by("pk")
        .select_for_update(no_key=True)
    }
    initial_stock = {}
    occupied = defaultdict(int)
    for row in Stock.objects.filter(cell_id__in=cell_ids).order_by("cell_id", "sku_id").select_for_update():
        initial_stock[row.cell_id, row.sku_id] = row.qty
        occupied[row.cell_id] += row.qty

    outgoing = defaultdict(int)
    net = defaultdict(int)
    for line in lines:
        if line.qty <= 0 or line.cell_from_id == line.cell_to_id:
            raise StockError("Проверьте количество и адреса ячеек в строках перемещения")
        source = line.cell_from_id, line.sku_id
        outgoing[source] += line.qty
        available = initial_stock.get(source, 0)
        if outgoing[source] > available:
            raise StockError(
                f"Недостаточно товара «{line.sku}» в ячейке {line.cell_from.code}: "
                f"есть {available}, нужно {outgoing[source]}"
            )
        net[line.cell_from_id] -= line.qty
        net[line.cell_to_id] += line.qty

    for cell_id, delta in net.items():
        cell = cells[cell_id]
        if delta > 0 and occupied[cell_id] + delta > cell.capacity:
            raise StockError(f"В ячейке {cell.code} недостаточно свободного места")

    for line in lines:
        change_stock(line.sku, line.cell_from, -line.qty, "MOVE", transfer.number, user,
                     cell_from=line.cell_from, cell_to=line.cell_to)
    for line in lines:
        destination, _ = Stock.objects.get_or_create(sku=line.sku, cell=line.cell_to)
        Stock.objects.filter(pk=destination.pk).update(qty=F("qty") + line.qty)
    transfer.status = "done"
    transfer.save(update_fields=["status"])


@transaction.atomic
def post_writeoff(writeoff, user):
    """Проведение акта списания: уменьшает остатки ячеек и пишет движения «Списание» в журнал."""
    locked = type(writeoff).objects.select_for_update().get(pk=writeoff.pk)
    if locked.status not in {"draft", "progress"}:
        raise StockError("Акт уже проведён или отменён")
    ensure_not_marked(locked)
    lines = list(locked.lines.select_related("sku__product", "cell").order_by("pk"))
    if not lines:
        raise StockError("Добавьте хотя бы одну строку списания")
    for line in lines:
        change_stock(line.sku, line.cell, -line.qty, "OUT", locked.number, user)
    locked.status = "done"
    locked.save(update_fields=["status"])
    writeoff.status = locked.status


@transaction.atomic
def post_inventory(inventory, user):
    """Сверить фактические количества и записать корректировки в журнал."""
    locked = type(inventory).objects.select_for_update().get(pk=inventory.pk)
    if locked.status not in {"draft", "progress"}:
        raise StockError("Эта опись уже проведена или отменена.")
    ensure_not_marked(locked)

    lines = list(locked.lines.select_related("sku__product", "cell").order_by("cell_id", "sku_id"))
    if not lines:
        raise StockError("В описи нет позиций для сверки.")
    if any(line.actual_qty is None or line.actual_qty < 0 for line in lines):
        raise StockError("Укажите фактическое количество во всех строках описи.")

    seen = set()
    for line in lines:
        key = (line.sku_id, line.cell_id)
        if line.cell.zone_id != locked.zone_id or key in seen:
            raise StockError("Проверьте ячейки и повторяющиеся позиции в описи.")
        seen.add(key)

        stock, _ = Stock.objects.select_for_update().get_or_create(
            sku=line.sku, cell=line.cell, defaults={"qty": 0}
        )
        if stock.qty != line.book_qty:
            raise StockError(
                f"Остаток товара «{line.sku}» в ячейке {line.cell} изменился. "
                "Создайте новую опись по актуальным остаткам."
            )
        delta = line.diff()
        if delta:
            change_stock(line.sku, line.cell, delta, "ADJ", locked.number, user)
    locked.status = "done"
    locked.save(update_fields=["status"])
    inventory.status = locked.status


def allocate_shipment(sku, qty):
    """Подбор ячеек для отгрузки: сначала ячейки с наименьшим остатком позиции,
    чтобы быстрее освобождать место. Возвращает список (ячейка, количество)."""
    picks, need = [], qty
    stocks = (Stock.objects.filter(sku=sku, qty__gt=0, cell__zone__zone_type="STO")
              .select_related("cell").order_by("qty", "cell__code"))
    for st in stocks:
        take = min(need, st.qty)
        picks.append((st.cell, take))
        need -= take
        if not need:
            return picks
    available = qty - need
    raise StockError(f"Недостаточно товара «{sku}» на складе: доступно {available}, нужно {qty}")


@transaction.atomic
def post_shipment(shipment, user):
    """Проведение отгрузки: списывает количество с ячеек листа подбора и пишет движения «Отгрузка»."""
    locked = Shipment.objects.select_for_update().get(pk=shipment.pk)
    if locked.status not in {"draft", "progress"}:
        raise StockError("Отгрузка уже проведена или отменена")
    ensure_not_marked(locked)
    lines = list(locked.lines.select_related("sku__product", "cell").order_by("pk"))
    if not lines:
        raise StockError("В отгрузке нет строк")
    for line in lines:
        change_stock(line.sku, line.cell, -line.qty, "SHIP", locked.number, user)
    locked.status = "done"
    locked.save(update_fields=["status"])
    shipment.status = locked.status
