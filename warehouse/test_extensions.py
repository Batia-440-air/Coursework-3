"""Тесты списания, уведомлений, справочника поставщиков и инвентаризации."""
import json
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from .models import (SKU, Category, Cell, Notification, Product, Stock, StockMovement, Supplier, WriteOff,
                     Zone)


class ExtensionTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(username="boss")
        self.client.force_login(self.admin)
        self.supplier = Supplier.objects.create(name="РЦ сети", inn="")
        category = Category.objects.create(name="Футболки")
        product = Product.objects.create(article="DM-1", name="Футболка Futurino", category=category,
                                         supplier=self.supplier, purchase_price=Decimal("250"),
                                         retail_price=Decimal("499"))
        self.sku = SKU.objects.create(product=product, size="110", color="белый", barcode="4600000000015")
        storage = Zone.objects.create(name="Склад", zone_type="STO")
        self.cell = Cell.objects.create(zone=storage, code="A-01", capacity=50)
        Stock.objects.create(sku=self.sku, cell=self.cell, qty=5)

    def writeoff_data(self, qty):
        return {"creation_key": str(uuid4()), "reason": "defect", "comment": "",
                "lines-INITIAL_FORMS": "0", "lines-TOTAL_FORMS": "1",
                "lines-0-sku": str(self.sku.pk), "lines-0-cell": str(self.cell.pk), "lines-0-qty": str(qty)}

    def test_writeoff_created_posted_and_printed(self):
        response = self.client.post(reverse("writeoff_create"), self.writeoff_data(2))
        writeoff = WriteOff.objects.get()
        self.assertRedirects(response, reverse("writeoff_detail", args=[writeoff.pk]))
        self.client.post(reverse("writeoff_post", args=[writeoff.pk]))
        writeoff.refresh_from_db()
        self.assertEqual(writeoff.status, "done")
        self.assertEqual(Stock.objects.get(sku=self.sku, cell=self.cell).qty, 3)
        self.assertTrue(StockMovement.objects.filter(move_type="OUT", document=writeoff.number, qty=2).exists())
        act = self.client.get(reverse("writeoff_act", args=[writeoff.pk]))
        self.assertEqual(act["Content-Type"], "application/pdf")
        again = self.client.post(reverse("writeoff_post", args=[writeoff.pk]), follow=True)
        self.assertContains(again, "уже проведён")
        self.assertEqual(Stock.objects.get(sku=self.sku, cell=self.cell).qty, 3)

    def test_writeoff_cannot_exceed_cell_stock(self):
        response = self.client.post(reverse("writeoff_create"), self.writeoff_data(9))
        self.assertContains(response, "доступно 5 шт.")
        self.assertFalse(WriteOff.objects.exists())

    def test_notifications_mark_one_and_all_read(self):
        first = Notification.objects.create(text="Первое")
        Notification.objects.create(text="Второе")
        self.client.post(reverse("notifications_read"), {"id": first.pk})
        first.refresh_from_db()
        self.assertTrue(first.is_read)
        self.client.post(reverse("notifications_read"))
        self.assertFalse(Notification.objects.filter(is_read=False).exists())

    def test_supplier_directory_edit_and_access(self):
        response = self.client.post(reverse("supplier_edit", args=[self.supplier.pk]),
                                    {"name": "РЦ «Бекасово»", "inn": "", "phone": "", "email": "rc@example.com"})
        self.assertRedirects(response, reverse("suppliers"))
        self.supplier.refresh_from_db()
        self.assertEqual(self.supplier.email, "rc@example.com")
        bad = self.client.post(reverse("supplier_create"), {"name": "X", "inn": "12"})
        self.assertContains(bad, "10 или 12 цифр")
        seller = User.objects.create_user("seller", password="x")
        seller.groups.add(Group.objects.create(name="Кладовщик"))
        self.client.force_login(seller)
        self.assertEqual(self.client.get(reverse("suppliers")).status_code, 403)
        self.assertEqual(self.client.get(reverse("shipments")).status_code, 200)


class DocumentsTests(TestCase):
    """Инвентаризация, печатные формы и выгрузки."""

    def setUp(self):
        self.client.force_login(User.objects.create_superuser(username="boss"))
        self.supplier = Supplier.objects.create(name="РЦ сети", inn="", 
                                                email="zakaz0@supplier.ru")
        category = Category.objects.create(name="Пижамы")
        product = Product.objects.create(article="DM-2", name="Пижама", category=category, supplier=self.supplier,
                                         purchase_price=Decimal("400"), retail_price=Decimal("899"))
        self.sku = SKU.objects.create(product=product, size="104", color="голубой", barcode="4600000000022")
        self.zone = Zone.objects.create(name="Зона А", zone_type="STO")
        self.cell = Cell.objects.create(zone=self.zone, code="A-01-1", capacity=50)
        Stock.objects.create(sku=self.sku, cell=self.cell, qty=6)

    def test_inventory_counts_posting_and_inv3(self):
        from .models import Inventory
        self.client.post(reverse("inventory_create"), {"zone": self.zone.pk, "comment": ""})
        inventory = Inventory.objects.get()
        line = inventory.lines.get()
        refused = self.client.post(reverse("inventory_post", args=[inventory.pk]), follow=True)
        self.assertContains(refused, "Укажите фактическое количество")
        self.client.post(reverse("inventory_post", args=[inventory.pk]),
                         {"inventory_counts": "1", str(line.pk): "5"})
        inventory.refresh_from_db()
        self.assertEqual(inventory.status, "done")
        self.assertEqual(Stock.objects.get(sku=self.sku, cell=self.cell).qty, 5)
        self.assertTrue(StockMovement.objects.filter(move_type="ADJ", qty=1).exists())
        pdf = self.client.get(reverse("inventory_inv3", args=[inventory.pk]))
        self.assertEqual(pdf.status_code, 200)
        self.assertTrue(b"".join(pdf.streaming_content).startswith(b"%PDF"))
