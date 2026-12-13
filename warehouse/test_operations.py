from decimal import Decimal
from uuid import uuid4

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import Category, Cell, Product, SKU, Shipment, Stock, StockMovement, Supplier, Transfer, Zone


class OperationTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser(username="operations"))
        self.supplier = Supplier.objects.create(name="Поставщик", inn="1")
        category = Category.objects.create(name="Куртки")
        product = Product.objects.create(
            article="TEST-1", name="Куртка", category=category, supplier=self.supplier,
            purchase_price=Decimal("115.25"), retail_price=Decimal("200"),
        )
        self.sku = SKU.objects.create(product=product, size="104", color="Синий", barcode="4600000000015")
        zone = Zone.objects.create(name="Склад", zone_type="STO")
        self.source = Cell.objects.create(zone=zone, code="A-01")
        self.destination = Cell.objects.create(zone=zone, code="A-02")
        Stock.objects.create(cell=self.source, sku=self.sku, qty=10)

    def form_data(self, qty=4):
        return {
            "creation_key": str(uuid4()),
            "lines-INITIAL_FORMS": "0",
            "lines-TOTAL_FORMS": "1",
            "lines-0-sku": str(self.sku.pk),
            "lines-0-qty": str(qty),
        }

    def test_transfer_creation_and_posting_are_retry_safe(self):
        url = reverse("transfer_create")
        self.assertContains(self.client.get(url), "Новое перемещение")
        data = self.form_data() | {
            "reason": "move",
            "lines-0-cell_from": str(self.source.pk),
            "lines-0-cell_to": str(self.destination.pk),
        }
        first = self.client.post(url, data)
        self.assertEqual(first.status_code, 302)
        self.assertEqual(self.client.post(url, data).url, first.url)
        transfer = Transfer.objects.get()
        self.assertContains(self.client.get(first.url), transfer.number)
        self.assertEqual(self.client.get(reverse("transfer_post", args=[transfer.pk])).status_code, 405)
        for _ in range(2):
            response = self.client.post(reverse("transfer_post", args=[transfer.pk]))
            self.assertEqual(response.url, first.url)
        transfer.refresh_from_db()
        self.assertEqual(transfer.status, "done")
        self.assertEqual(Stock.objects.get(cell=self.source, sku=self.sku).qty, 6)
        self.assertEqual(Stock.objects.get(cell=self.destination, sku=self.sku).qty, 4)
        self.assertEqual(StockMovement.objects.filter(document=transfer.number, move_type="MOVE").count(), 1)
        self.assertContains(self.client.get(reverse("transfers")), transfer.number)

    def test_transfer_with_insufficient_stock_is_rejected_on_save(self):
        data = self.form_data() | {
            "reason": "move",
            "lines-TOTAL_FORMS": "2",
            "lines-0-cell_from": str(self.source.pk),
            "lines-0-cell_to": str(self.destination.pk),
            "lines-1-sku": str(self.sku.pk),
            "lines-1-qty": "7",
            "lines-1-cell_from": str(self.source.pk),
            "lines-1-cell_to": str(self.destination.pk),
        }
        response = self.client.post(reverse("transfer_create"), data)
        self.assertContains(response, "есть 10 шт.")
        self.assertFalse(Transfer.objects.exists())

    def test_transfer_with_stock_changed_after_save_leaves_entire_document_unposted(self):
        data = self.form_data() | {"reason": "move", "lines-0-cell_from": str(self.source.pk),
                                   "lines-0-cell_to": str(self.destination.pk)}
        self.client.post(reverse("transfer_create"), data)
        doc = Transfer.objects.get()
        Stock.objects.filter(cell=self.source, sku=self.sku).update(qty=3)
        response = self.client.post(reverse("transfer_post", args=[doc.pk]), follow=True)
        self.assertContains(response, "нужно 4")
        doc.refresh_from_db()
        self.assertEqual(doc.status, "draft")
        self.assertEqual(Stock.objects.get(cell=self.source, sku=self.sku).qty, 3)
        self.assertFalse(Stock.objects.filter(cell=self.destination).exists())
        self.assertFalse(StockMovement.objects.filter(document=doc.number).exists())

    def shipment_data(self, qty, kind="hall", **extra):
        return self.form_data(qty) | {"kind": kind, "recipient": "Торговый зал", "basis": "Заявка зала № 1",
                                      "supplier": "", "comment": ""} | extra

    def test_shipment_allocates_cells_posts_and_prints_waybill(self):
        Stock.objects.create(cell=self.destination, sku=self.sku, qty=3)
        response = self.client.post(reverse("shipment_create"), self.shipment_data(5))
        shipment = Shipment.objects.get()
        self.assertRedirects(response, reverse("shipment_detail", args=[shipment.pk]))
        # сначала ячейка с меньшим остатком (3 шт.), затем остальное из второй ячейки
        picks = list(shipment.lines.order_by("pk").values_list("cell__code", "qty"))
        self.assertEqual(picks, [("A-02", 3), ("A-01", 2)])
        self.client.post(reverse("shipment_post", args=[shipment.pk]))
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, "done")
        self.assertEqual(Stock.objects.get(cell=self.source, sku=self.sku).qty, 8)
        self.assertEqual(Stock.objects.get(cell=self.destination, sku=self.sku).qty, 0)
        self.assertEqual(StockMovement.objects.filter(move_type="SHIP", document=shipment.number).count(), 2)
        pdf = self.client.get(reverse("shipment_waybill", args=[shipment.pk]))
        self.assertTrue(b"".join(pdf.streaming_content).startswith(b"%PDF"))
        again = self.client.post(reverse("shipment_post", args=[shipment.pk]), follow=True)
        self.assertContains(again, "уже проведена")

    def test_shipment_rejects_quantity_above_stock_and_return_without_supplier(self):
        response = self.client.post(reverse("shipment_create"), self.shipment_data(11))
        self.assertContains(response, "На складе доступно 10 шт.")
        response = self.client.post(reverse("shipment_create"), self.shipment_data(1, kind="return"))
        self.assertContains(response, "Для возврата укажите поставщика.")
        self.assertFalse(Shipment.objects.exists())
