"""Демонстрационные данные склада отдела детской одежды (история складских операций за 60 дней)."""
from os import environ
import random
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from warehouse.models import (SKU, Category, Cell, Inventory, InventoryLine, Notification, Product, PurchaseOrder,
                              PurchaseOrderLine, Receipt, ReceiptLine, Shipment, ShipmentLine, Stock, StockMovement,
                              Supplier, Transfer, TransferLine, WriteOff, WriteOffLine, Zone)
from warehouse.permissions import ADMIN, KEEPER, MANAGER, ensure_admin_directory_access
from warehouse.services.replenishment import create_auto_orders, refresh_order_status
from warehouse.services.stock import StockError, allocate_shipment, change_stock, suggest_cell

LEAD_TIME = (2, 4, 5)   # срок поставки, дн.: РЦ сети, «Текстиль-Кидс», «Северный ветер»
SUPPLIERS = [
    ("Распределительный центр сети", ""),
    ("ООО «Текстиль-Кидс»", "3702114567"),
    ("ООО «Северный ветер»", "7810234567"),
]
# категория: (поставщик, [модели], [размеры], цена мин., цена макс., изделий в коробе)
CATS = {
    "Боди и ползунки": (0, ["Боди с длинным рукавом BabyGo", "Ползунки на кнопках BabyGo", "Песочник хлопковый BabyGo"], ["56", "62", "68", "74"], 390, 790, 12),
    "Комбинезоны": (0, ["Комбинезон-трансформер BabyGo", "Комбинезон флисовый BabyGo"], ["68", "74", "80", "86"], 1490, 3290, 4),
    "Футболки и лонгсливы": (0, ["Футболка с принтом Futurino", "Лонгслив в полоску Futurino", "Футболка базовая Futurino"], ["98", "104", "110", "116", "122"], 290, 790, 12),
    "Брюки и джинсы": (0, ["Джинсы с подворотом Futurino", "Брюки спортивные Futurino", "Леггинсы для девочек Futurino"], ["98", "104", "110", "116", "122"], 590, 1490, 10),
    "Платья и юбки": (0, ["Платье трикотажное Futurino", "Юбка-пачка Futurino"], ["104", "110", "116", "122"], 690, 1690, 6),
    "Школьная одежда": (0, ["Брюки школьные Futurino School", "Сарафан школьный Futurino School"], ["128", "134", "140", "146"], 990, 1990, 6),
    "Пижамы": (1, ["Пижама «Мишки»", "Пижама с начёсом"], ["92", "98", "104", "110"], 590, 1190, 10),
    "Верхняя одежда": (0, ["Куртка демисезонная Futurino", "Пуховик зимний Futurino", "Жилет утеплённый Futurino"], ["98", "104", "110", "116", "122"], 1990, 5490, 4),
    "Головные уборы": (2, ["Панама хлопковая", "Шапка вязаная с помпоном", "Шлем-капор зимний"], ["46", "48", "50", "52"], 290, 790, 12),
    "Носки и колготки": (1, ["Колготки хлопковые", "Носки (3 пары)"], ["12", "14", "16", "18"], 190, 499, 20),
}
COLORS = ["белый", "голубой", "розовый", "серый меланж", "бежевый", "тёмно-синий", "мятный", "жёлтый"]
HANGING = {"Верхняя одежда", "Комбинезоны", "Платья и юбки", "Школьная одежда"}
SECOND_COLOR = {"Футболка базовая Futurino": "голубой", "Пижама «Мишки»": "голубой",
                "Шапка вязаная с помпоном": "розовый", "Платье трикотажное Futurino": "тёмно-синий"}


def check_digit(digits):
    total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(digits)))
    return str((10 - total % 10) % 10)


def ean13(n):
    base = f"46{n:010d}"
    return base + check_digit(base)


def itf14(ean):
    """Код короба GTIN-14: индикатор упаковки 1 + первые 12 цифр EAN-13 + новая контрольная цифра."""
    base = "1" + ean[:12]
    return base + check_digit(base)


class Command(BaseCommand):
    help = "Демонстрационные данные склада"

    @transaction.atomic
    def handle(self, *a, **kw):
        random.seed(7)
        for m in [StockMovement, Notification, InventoryLine, Inventory, WriteOffLine, WriteOff, ShipmentLine,
                  Shipment, TransferLine, Transfer, ReceiptLine, Receipt, PurchaseOrderLine, PurchaseOrder, Stock, SKU,
                  Product, Cell, Zone, Category, Supplier]:
            m.objects.all().delete()
        User.objects.exclude(is_superuser=True).delete()
        ensure_admin_directory_access()
        # На Render пароль задаётся переменной DETMIR_DEMO_PASSWORD, на своём компьютере — прежний учебный.
        demo_password = environ.get("DETMIR_DEMO_PASSWORD") or "detmir2026"
        users = {}
        for login, fio, role in [("ivanova", "Ольга Иванова", ADMIN), ("smirnova", "Елена Смирнова", MANAGER),
                                 ("petrov", "Андрей Петров", KEEPER), ("sokolov", "Дмитрий Соколов", KEEPER)]:
            g, _ = Group.objects.get_or_create(name=role)
            fn, ln = fio.split()
            u = User.objects.create_user(login, password=demo_password, first_name=fn, last_name=ln,
                                         is_staff=(role == ADMIN))
            u.groups.add(g)
            users[login] = u
        if not User.objects.filter(username="admin").exists():
            User.objects.create_superuser("admin", "", environ.get("DETMIR_DEMO_PASSWORD") or "admin")
        keeper, keeper2, manager = users["petrov"], users["sokolov"], users["smirnova"]

        sups = [Supplier.objects.create(name=n, inn=i, phone=f"+7 (495) 555-1{k}-2{k}",
                                        email=f"zakaz{k}@supplier.example.ru", lead_time_days=LEAD_TIME[k])
                for k, (n, i) in enumerate(SUPPLIERS)]
        cats, skus, n, art = {}, [], 1, 100
        for cname, (si, models_, sizes, pmin, pmax, box) in CATS.items():
            c = Category.objects.create(name=cname)
            cats[cname] = c
            for mname in models_:
                art += 1
                retail = Decimal(random.randrange(pmin, pmax, 10))
                p = Product.objects.create(
                    article=f"DM-{art}", name=mname, category=c, supplier=sups[si], gender=random.choice("MFU"),
                    season="AW" if cname in ("Верхняя одежда", "Комбинезоны") else random.choice(["SS", "ALL"]),
                    retail_price=retail, purchase_price=(retail * Decimal("0.52")).quantize(Decimal("1")))
                color = "белый" if mname == "Панама хлопковая" else random.choice(COLORS)
                for sz in sizes:
                    code = ean13(n)
                    sku = SKU.objects.create(product=p, size=sz, color=color, barcode=code,
                                             box_barcode=itf14(code), box_qty=box, min_stock=random.choice([2, 3, 4]))
                    sku.max_stock = sku.min_stock + 2 * box
                    sku.save(update_fields=["max_stock"])
                    skus.append(sku)
                    n += 1

        # второй цвет у части моделей: одна модель — несколько размеров и цветов, у каждого варианта свой штрихкод
        extra = random.Random(11)
        for mname, color2 in SECOND_COLOR.items():
            p = Product.objects.get(name=mname)
            for sz in CATS[p.category.name][2]:
                code = ean13(n)
                box = CATS[p.category.name][5]
                min_stock = extra.choice([2, 3])
                skus.append(SKU.objects.create(product=p, size=sz, color=color2, barcode=code,
                                               box_barcode=itf14(code), box_qty=box, min_stock=min_stock,
                                               max_stock=min_stock + 2 * box))
                n += 1

        rcv = Zone.objects.create(name="Зона приёмки", zone_type="RCV")
        Cell.objects.create(zone=rcv, code="П-01", capacity=400)
        za = Zone.objects.create(name="Зона А: стеллажи с полками (трикотаж, малыши, бельё)", zone_type="STO")
        za.categories.set([cats[x] for x in ["Боди и ползунки", "Футболки и лонгсливы", "Носки и колготки",
                                             "Головные уборы"]])
        zb = Zone.objects.create(name="Зона Б: стеллажи с полками (брюки, джинсы, пижамы)", zone_type="STO")
        zb.categories.set([cats["Брюки и джинсы"], cats["Пижамы"]])
        zv = Zone.objects.create(name="Зона В: вешала (верхняя одежда, комбинезоны, платья)", zone_type="STO")
        zv.categories.set([cats[x] for x in HANGING])
        for rack in range(1, 5):
            for shelf in range(1, 3):
                Cell.objects.create(zone=za, code=f"А-{rack:02d}-{shelf}", capacity=120, storage="shelf")
        for rack in range(1, 3):
            for shelf in range(1, 3):
                Cell.objects.create(zone=zb, code=f"Б-{rack:02d}-{shelf}", capacity=110, storage="shelf")
        for rail in range(1, 11):
            Cell.objects.create(zone=zv, code=f"В-{rail:02d}", capacity=60, storage="rail")
        dz = Zone.objects.create(name="Зона брака и возвратов", zone_type="DEF")
        Cell.objects.create(zone=dz, code="Д-01", capacity=60)

        # закреплённые адреса для учебного примера (панамы р.48 хранятся на полке А-03-1)
        pinned = {("Панама хлопковая", "48"): Cell.objects.get(code="А-03-1")}
        now = timezone.now()
        start = timezone.localtime(now - timedelta(days=61)).replace(hour=0, minute=0, second=0, microsecond=0)
        cnt = {"ПР": 0, "ОТ": 0, "ПМ": 0, "СП": 0, "ИНВ": 0, "ЗП": 0}

        def num(prefix):
            cnt[prefix] += 1
            return f"{prefix}-{cnt[prefix]:05d}"

        def order_for(items, when, supplier, auto):
            """Заказ поставщику, отправленный за срок поставки до приёмки."""
            ordered = when - timedelta(days=supplier.lead_time_days, hours=2)
            po = PurchaseOrder.objects.create(
                number=num("ЗП"), supplier=supplier, author=manager, created_at=ordered, status="progress",
                expected_date=when.date(), auto_created=auto, supplier_sent_at=ordered + timedelta(minutes=20),
                comment="Сформирован автоматически по точке заказа" if auto else "")
            PurchaseOrderLine.objects.bulk_create([PurchaseOrderLine(order=po, sku=sku, qty=q,
                                                                     price=sku.product.purchase_price)
                                                   for sku, q in items])
            return po

        def receive(items, when, supplier, short=None, order=None):
            rc = Receipt.objects.create(number=num("ПР"), supplier=supplier, author=random.choice([keeper, keeper2]),
                                        created_at=when, status="done", invoice=f"УПД-{random.randint(1000, 9999)}",
                                        invoice_date=(when - timedelta(days=1)).date(), order=order)
            for sku, q in items:
                got = q - 1 if short is sku else q
                cell = pinned.get((sku.product.name, sku.size))
                if cell is None or Stock.objects.filter(sku=sku, qty__gt=0).exists():
                    cell = suggest_cell(sku, got)
                ReceiptLine.objects.create(receipt=rc, sku=sku, expected_qty=q, scanned_qty=got, cell=cell)
                change_stock(sku, cell, got, "IN", rc.number, rc.author, when=when)
                if got != q:
                    Notification.objects.create(level="warn", sku=sku, created_at=when,
                                                text=f"{rc.number}: расхождение {got - q:+d} шт. по «{sku}»")
            if order is not None and refresh_order_status(order) == "partial":
                order.status, order.comment = "done", (order.comment + "; закрыт с недопоставкой").strip("; ")
                order.save(update_fields=["status", "comment"])

        def ship(kind, recipient, basis, items, when, user, supplier=None):
            sh = Shipment.objects.create(number=num("ОТ"), kind=kind, recipient=recipient, basis=basis,
                                         supplier=supplier, author=user, created_at=when, status="done")
            for sku, q in items:
                try:
                    picks = allocate_shipment(sku, q)
                except StockError:
                    continue
                for cell, take in picks:
                    ShipmentLine.objects.create(shipment=sh, sku=sku, cell=cell, qty=take)
                    change_stock(sku, cell, -take, "SHIP", sh.number, user, when=when)
            if not sh.lines.exists():
                sh.delete()
                cnt["ОТ"] -= 1

        # начальное наполнение склада
        by_sup = {}
        for s in skus:
            by_sup.setdefault(s.product.supplier, []).append((s, s.box_qty if s.box_qty <= 6 else s.box_qty))
        for sup, items in by_sup.items():
            receive(items, start + timedelta(hours=random.randint(1, 5)), sup)

        pop = {s.id: random.paretovariate(1.4) for s in skus}
        req = 0
        for day in range(1, 61):
            d = start + timedelta(days=day, hours=9)
            # выдача в торговый зал по заявке зала (каждый день)
            avail = [s for s in skus if s.total_qty() > 0]
            chosen = sorted(set(random.choices(avail, weights=[pop[s.id] for s in avail], k=random.randint(4, 9))),
                            key=lambda s: s.barcode)
            req += 1
            ship("hall", "Торговый зал, отдел детской одежды", f"Заявка зала № {req}",
                 [(s, random.randint(1, 3)) for s in chosen], d + timedelta(hours=random.randint(0, 2)),
                 random.choice([keeper, keeper2]))
            # передача в другой магазин и возврат поставщику — эпизодически
            if day in (18, 41):
                s = max(skus, key=lambda x: x.total_qty())
                ship("store", "Магазин сети, ТЦ «Радуга»", "Распоряжение о перемещении № " + str(day),
                     [(s, 4)], d + timedelta(hours=4), keeper)
            if day == 27:
                s = random.choice([x for x in skus if x.product.supplier == sups[1] and x.total_qty() > 2])
                ship("return", sups[1].name, "Претензия по качеству № 3", [(s, 2)], d + timedelta(hours=5),
                     keeper, supplier=sups[1])
            # поставки раз в неделю по ведомости
            if day % 7 == 0 and day < 59:
                for sup in sups:
                    items = [(s, s.box_qty * random.randint(1, 2)) for s in skus
                             if s.product.supplier == sup and s.total_qty() <= s.min_stock + 2]
                    if items:
                        short = random.choice(items)[0] if random.random() < 0.4 else None
                        po = order_for(items, d + timedelta(hours=1), sup, auto=(day // 7) % 2 == 0)
                        try:
                            receive(items, d + timedelta(hours=1), sup, short=short, order=po)
                        except StockError:
                            po.status = "cancel"
                            po.save(update_fields=["status"])
            if day in (22, 50):
                wo = WriteOff.objects.create(number=num("СП"), author=manager, status="done", reason="defect",
                                             created_at=d + timedelta(hours=6), comment="Брак швов")
                st = Stock.objects.filter(qty__gt=1, cell__zone__zone_type="STO").order_by("cell__code").first()
                WriteOffLine.objects.create(writeoff=wo, sku=st.sku, cell=st.cell, qty=1)
                change_stock(st.sku, st.cell, -1, "OUT", wo.number, manager, when=d + timedelta(hours=6))
            if day in (18, 32, 46):
                # плановая инвентаризация раз в две недели, по одной зоне хранения за раз
                zone = {18: zv, 32: za, 46: zb}[day]
                inv = Inventory.objects.create(number=num("ИНВ"), zone=zone, author=manager, status="done",
                                               created_at=d + timedelta(hours=8))
                for st in Stock.objects.filter(cell__zone=zone, qty__gt=0).select_related("sku", "cell"):
                    actual = st.qty - (1 if random.random() < 0.08 else 0)
                    InventoryLine.objects.create(inventory=inv, sku=st.sku, cell=st.cell, book_qty=st.qty,
                                                 actual_qty=actual)
                    if actual != st.qty:
                        change_stock(st.sku, st.cell, actual - st.qty, "ADJ", inv.number, manager,
                                     when=d + timedelta(hours=8))

        # открытые заказы на сегодня: поставка «Северного ветра» ожидается завтра, остальное — черновики автозаказа
        nord = sups[2]
        upcoming = [(SKU.objects.get(barcode="4600000000916"), 12), (SKU.objects.get(barcode="4600000000961"), 12),
                    (SKU.objects.get(barcode="4600000000992"), 6)]
        sent = now - timedelta(days=nord.lead_time_days - 1)
        po = PurchaseOrder.objects.create(number=num("ЗП"), supplier=nord, author=manager, created_at=sent,
                                          status="progress", supplier_sent_at=sent + timedelta(minutes=15),
                                          expected_date=(now + timedelta(days=1)).date(),
                                          comment="Сезонное пополнение головных уборов")
        PurchaseOrderLine.objects.bulk_create([PurchaseOrderLine(order=po, sku=sku, qty=q,
                                                                 price=sku.product.purchase_price)
                                               for sku, q in upcoming])
        PurchaseOrder.objects.filter(pk__in=[o.pk for o in create_auto_orders(manager)]).update(
            created_at=now - timedelta(hours=3))

        self.stdout.write(self.style.SUCCESS(
            f"SKU: {len(skus)}, заказов: {PurchaseOrder.objects.count()}, приёмок: {Receipt.objects.count()}, "
            f"отгрузок: {Shipment.objects.count()}, "
            f"движений: {StockMovement.objects.count()}"))
