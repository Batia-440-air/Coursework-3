"""Модели данных ИС «Детские товары. Склад» — складская логистика отдела детской одежды."""
from decimal import Decimal
from django.conf import settings
from django.db import models
from django.db.models import Sum
from django.utils import timezone


class Category(models.Model):
    name = models.CharField("Наименование", max_length=100, unique=True)

    class Meta:
        verbose_name = "Категория"
        verbose_name_plural = "Категории"
        ordering = ["name"]

    def __str__(self):
        return self.name


class Supplier(models.Model):
    name = models.CharField("Поставщик", max_length=150)
    inn = models.CharField("ИНН", max_length=12)
    phone = models.CharField("Телефон", max_length=20, blank=True)
    email = models.EmailField("E-mail", blank=True)
    lead_time_days = models.PositiveSmallIntegerField("Срок поставки, дн.", default=3)

    class Meta:
        verbose_name = "Поставщик"
        verbose_name_plural = "Поставщики"
        ordering = ["name"]

    def __str__(self):
        return self.name


class Product(models.Model):
    GENDER = [("M", "Мальчики"), ("F", "Девочки"), ("U", "Унисекс")]
    SEASON = [("SS", "Весна-лето"), ("AW", "Осень-зима"), ("ALL", "Всесезон")]

    article = models.CharField("Артикул", max_length=30, unique=True)
    name = models.CharField("Наименование", max_length=200)
    category = models.ForeignKey(Category, on_delete=models.PROTECT, verbose_name="Категория")
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, verbose_name="Поставщик")
    gender = models.CharField("Пол", max_length=1, choices=GENDER, default="U")
    season = models.CharField("Сезон", max_length=3, choices=SEASON, default="ALL")
    purchase_price = models.DecimalField("Закупочная цена", max_digits=10, decimal_places=2)
    retail_price = models.DecimalField("Розничная цена", max_digits=10, decimal_places=2)

    class Meta:
        verbose_name = "Модель товара"
        verbose_name_plural = "Модели товаров"
        ordering = ["article"]

    def __str__(self):
        return f"{self.article} {self.name}"


class SKU(models.Model):
    """Товарная позиция: модель, размер, цвет и штрихкод изделия EAN-13.

    box_barcode — штрихкод короба ITF-14, в котором поставщик упаковывает box_qty одинаковых изделий.
    """
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="skus", verbose_name="Модель")
    size = models.CharField("Размер (рост, см)", max_length=10)
    color = models.CharField("Цвет", max_length=40)
    barcode = models.CharField("Штрихкод изделия EAN-13", max_length=13, unique=True)
    box_barcode = models.CharField("Штрихкод короба ITF-14", max_length=14, unique=True, null=True, blank=True)
    box_qty = models.PositiveSmallIntegerField("Изделий в коробе", default=1)
    min_stock = models.PositiveIntegerField("Мин. остаток на складе", default=3)
    max_stock = models.PositiveIntegerField("Макс. остаток на складе", default=24)

    class Meta:
        verbose_name = "Товарная позиция (SKU)"
        verbose_name_plural = "Товарные позиции (SKU)"
        ordering = ["product__article", "size"]

    def __str__(self):
        return f"{self.product.name}, р.{self.size}, {self.color}"

    def total_qty(self):
        return self.stocks.aggregate(s=Sum("qty"))["s"] or 0


class Zone(models.Model):
    TYPES = [("RCV", "Зона приёмки"), ("STO", "Зона хранения"), ("DEF", "Зона брака и возвратов")]
    name = models.CharField("Зона", max_length=60)
    zone_type = models.CharField("Тип", max_length=4, choices=TYPES)
    categories = models.ManyToManyField(Category, blank=True, verbose_name="Профиль категорий")

    class Meta:
        verbose_name = "Зона склада"
        verbose_name_plural = "Зоны склада"

    def __str__(self):
        return self.name


class Cell(models.Model):
    zone = models.ForeignKey(Zone, on_delete=models.PROTECT, related_name="cells", verbose_name="Зона")
    STORAGE = [("shelf", "Полка (сложенный товар)"), ("rail", "Вешало (товар на плечиках)")]
    code = models.CharField("Адрес ячейки", max_length=12, unique=True)
    storage = models.CharField("Способ хранения", max_length=5, choices=STORAGE, default="shelf")
    capacity = models.PositiveIntegerField("Вместимость, шт.", default=60)

    class Meta:
        verbose_name = "Ячейка"
        verbose_name_plural = "Ячейки"
        ordering = ["code"]

    def __str__(self):
        return self.code

    def occupied(self):
        return self.stocks.aggregate(s=Sum("qty"))["s"] or 0

    def free(self):
        return self.capacity - self.occupied()


class Stock(models.Model):
    sku = models.ForeignKey(SKU, on_delete=models.CASCADE, related_name="stocks")
    cell = models.ForeignKey(Cell, on_delete=models.PROTECT, related_name="stocks")
    qty = models.IntegerField("Количество", default=0)

    class Meta:
        verbose_name = "Остаток"
        verbose_name_plural = "Остатки"
        unique_together = ("sku", "cell")


class Document(models.Model):
    """Абстрактный складской документ."""
    STATUS = [("draft", "Черновик"), ("progress", "В работе"), ("done", "Проведён"), ("cancel", "Отменён")]
    number = models.CharField("Номер", max_length=20, unique=True)
    created_at = models.DateTimeField("Дата", default=timezone.now)
    status = models.CharField("Статус", max_length=10, choices=STATUS, default="draft")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name="Ответственный")
    comment = models.CharField("Комментарий", max_length=255, blank=True)
    deletion_mark = models.BooleanField("Пометка на удаление", default=False)

    class Meta:
        abstract = True
        ordering = ["-created_at"]

    def __str__(self):
        return self.number


class PurchaseOrder(Document):
    """Заказ поставщику: что и сколько склад ждёт в ближайшей поставке."""
    STATUS = [("draft", "Черновик"), ("progress", "Отправлен поставщику"), ("partial", "Получен частично"),
              ("done", "Выполнен"), ("cancel", "Отменён")]
    status = models.CharField("Статус", max_length=10, choices=STATUS, default="draft")
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, verbose_name="Поставщик")
    expected_date = models.DateField("Ожидаемая дата поставки", null=True, blank=True)
    auto_created = models.BooleanField("Сформирован автоматически", default=False)
    supplier_sent_at = models.DateTimeField("Отправлен поставщику", null=True, blank=True)
    creation_key = models.UUIDField(null=True, blank=True, unique=True, editable=False)

    class Meta(Document.Meta):
        verbose_name = "Заказ поставщику"
        verbose_name_plural = "Заказы поставщикам"

    def total(self):
        return sum((l.qty * l.price for l in self.lines.all()), Decimal("0"))

    def is_open(self):
        return self.status in {"draft", "progress", "partial"}


class PurchaseOrderLine(models.Model):
    order = models.ForeignKey(PurchaseOrder, on_delete=models.CASCADE, related_name="lines")
    sku = models.ForeignKey(SKU, on_delete=models.PROTECT, verbose_name="Позиция")
    qty = models.PositiveIntegerField("Количество")
    price = models.DecimalField("Цена", max_digits=10, decimal_places=2)

    @property
    def line_total(self):
        return self.qty * self.price


class Receipt(Document):
    """Приёмка поставки по ведомости (УПД) поставщика или распределительного центра."""
    order = models.ForeignKey(PurchaseOrder, on_delete=models.PROTECT, null=True, blank=True,
                              related_name="receipts", verbose_name="Заказ поставщику")
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, verbose_name="Поставщик")
    invoice = models.CharField("Номер УПД / ведомости", max_length=40)
    invoice_date = models.DateField("Дата УПД", null=True, blank=True)
    creation_key = models.UUIDField(null=True, blank=True, unique=True, editable=False)

    class Meta(Document.Meta):
        verbose_name = "Приёмка"
        verbose_name_plural = "Приёмки"

    def has_discrepancy(self):
        return any(l.discrepancy() != 0 for l in self.lines.all())


class ReceiptLine(models.Model):
    receipt = models.ForeignKey(Receipt, on_delete=models.CASCADE, related_name="lines")
    sku = models.ForeignKey(SKU, on_delete=models.PROTECT, verbose_name="Позиция")
    expected_qty = models.PositiveIntegerField("По документу", default=0)
    scanned_qty = models.PositiveIntegerField("Отсканировано", default=0)
    cell = models.ForeignKey(Cell, on_delete=models.PROTECT, null=True, blank=True, verbose_name="Ячейка размещения")

    def discrepancy(self):
        return self.scanned_qty - self.expected_qty


class Transfer(Document):
    REASONS = [("move", "Внутреннее перемещение"), ("place", "Размещение из зоны приёмки")]
    reason = models.CharField("Основание", max_length=10, choices=REASONS, default="move")
    creation_key = models.UUIDField(null=True, blank=True, unique=True, editable=False)

    class Meta(Document.Meta):
        verbose_name = "Перемещение"
        verbose_name_plural = "Перемещения"


class TransferLine(models.Model):
    transfer = models.ForeignKey(Transfer, on_delete=models.CASCADE, related_name="lines")
    sku = models.ForeignKey(SKU, on_delete=models.PROTECT)
    cell_from = models.ForeignKey(Cell, on_delete=models.PROTECT, related_name="+")
    cell_to = models.ForeignKey(Cell, on_delete=models.PROTECT, related_name="+")
    qty = models.PositiveIntegerField()


class Shipment(Document):
    """Отгрузка (выдача) товара со склада."""
    KINDS = [("hall", "Выдача в торговый зал"), ("store", "Передача в другой магазин"),
             ("return", "Возврат поставщику")]
    kind = models.CharField("Вид отгрузки", max_length=6, choices=KINDS, default="hall")
    recipient = models.CharField("Получатель", max_length=150)
    basis = models.CharField("Основание", max_length=150)
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, null=True, blank=True,
                                 verbose_name="Поставщик (для возврата)")
    creation_key = models.UUIDField(null=True, blank=True, unique=True, editable=False)

    class Meta(Document.Meta):
        verbose_name = "Отгрузка"
        verbose_name_plural = "Отгрузки"


class ShipmentLine(models.Model):
    """Строка листа подбора: позиция, ячейка, из которой её берут, и количество."""
    shipment = models.ForeignKey(Shipment, on_delete=models.CASCADE, related_name="lines")
    sku = models.ForeignKey(SKU, on_delete=models.PROTECT, verbose_name="Позиция")
    cell = models.ForeignKey(Cell, on_delete=models.PROTECT, verbose_name="Ячейка")
    qty = models.PositiveIntegerField("Количество")


class WriteOff(Document):
    REASONS = [("defect", "Производственный брак"), ("damage", "Повреждение"), ("loss", "Недостача"),
               ("regrade", "Пересортица")]
    reason = models.CharField("Причина", max_length=10, choices=REASONS, default="defect")
    creation_key = models.UUIDField(null=True, blank=True, unique=True, editable=False)

    class Meta(Document.Meta):
        verbose_name = "Списание"
        verbose_name_plural = "Списания"


class WriteOffLine(models.Model):
    writeoff = models.ForeignKey(WriteOff, on_delete=models.CASCADE, related_name="lines")
    sku = models.ForeignKey(SKU, on_delete=models.PROTECT)
    cell = models.ForeignKey(Cell, on_delete=models.PROTECT)
    qty = models.PositiveIntegerField()


class Inventory(Document):
    zone = models.ForeignKey(Zone, on_delete=models.PROTECT, verbose_name="Зона")

    class Meta(Document.Meta):
        verbose_name = "Инвентаризация"
        verbose_name_plural = "Инвентаризации"


class InventoryLine(models.Model):
    inventory = models.ForeignKey(Inventory, on_delete=models.CASCADE, related_name="lines")
    sku = models.ForeignKey(SKU, on_delete=models.PROTECT)
    cell = models.ForeignKey(Cell, on_delete=models.PROTECT)
    book_qty = models.IntegerField("Учётное")
    actual_qty = models.IntegerField("Фактическое", null=True, blank=True)

    def diff(self):
        return (self.actual_qty or 0) - self.book_qty if self.actual_qty is not None else None


class StockMovement(models.Model):
    """Электронный журнал движения товаров (заменяет бумажный журнал учёта)."""
    TYPES = [("IN", "Поступление"), ("MOVE", "Перемещение"), ("SHIP", "Отгрузка"),
             ("OUT", "Списание"), ("ADJ", "Корректировка по инвентаризации")]
    created_at = models.DateTimeField("Дата и время", default=timezone.now)
    move_type = models.CharField("Операция", max_length=4, choices=TYPES)
    sku = models.ForeignKey(SKU, on_delete=models.PROTECT, verbose_name="Позиция", related_name="movements")
    cell_from = models.ForeignKey(Cell, on_delete=models.PROTECT, null=True, blank=True, related_name="+",
                                  verbose_name="Откуда")
    cell_to = models.ForeignKey(Cell, on_delete=models.PROTECT, null=True, blank=True, related_name="+",
                                verbose_name="Куда")
    qty = models.IntegerField("Кол-во")
    document = models.CharField("Документ", max_length=40)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name="Пользователь")

    class Meta:
        verbose_name = "Движение товара"
        verbose_name_plural = "Журнал движения товаров"
        ordering = ["-created_at"]


class Notification(models.Model):
    LEVELS = [("info", "Информация"), ("warn", "Предупреждение"), ("crit", "Критично")]
    created_at = models.DateTimeField(default=timezone.now)
    level = models.CharField(max_length=4, choices=LEVELS, default="info")
    text = models.CharField(max_length=255)
    sku = models.ForeignKey(SKU, on_delete=models.CASCADE, null=True, blank=True)
    is_read = models.BooleanField(default=False)

    class Meta:
        verbose_name = "Уведомление"
        verbose_name_plural = "Уведомления"
        ordering = ["-created_at"]
