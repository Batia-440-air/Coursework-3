from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import (SKU, Category, Cell, Product, PurchaseOrder, PurchaseOrderLine, Receipt, Shipment, ShipmentLine,
                     Stock, Supplier, Zone)
from .permissions import KEEPER, MANAGER
from .services import replenishment
from .services.stock import post_receipt, register_scan


class OrderAndReportTests(TestCase):
    def setUp(self):
        self.manager = User.objects.create_user("manager", password="x")
        self.manager.groups.add(Group.objects.create(name=MANAGER))
        self.keeper = User.objects.create_user("keeper", password="x")
        self.keeper.groups.add(Group.objects.create(name=KEEPER))
        self.client.force_login(self.manager)
        self.supplier = Supplier.objects.create(name="ООО «Северный ветер»", inn="7810234567", lead_time_days=5)
        self.other = Supplier.objects.create(name="ООО «Текстиль-Кидс»", inn="3702114567")
        cat = Category.objects.create(name="Головные уборы")
        product = Product.objects.create(article="DM-121", name="Панама", category=cat, supplier=self.supplier,
                                         purchase_price=Decimal("300"), retail_price=Decimal("600"))
        other_product = Product.objects.create(article="DM-200", name="Футболка", category=cat, supplier=self.other,
                                               purchase_price=Decimal("200"), retail_price=Decimal("400"))
        self.sku = SKU.objects.create(product=product, size="48", color="белый", barcode="4600000000916",
                                      box_barcode="14600000000913", box_qty=12, min_stock=3, max_stock=27)
        self.other_sku = SKU.objects.create(product=other_product, size="110", color="синий", barcode="4600000000336")
        zone = Zone.objects.create(name="Зона А", zone_type="STO")
        zone.categories.add(cat)
        self.cell = Cell.objects.create(zone=zone, code="А-03-1", capacity=120)
        Stock.objects.create(sku=self.sku, cell=self.cell, qty=2)

    def order_data(self, sku, qty=12, supplier=None):
        return {"creation_key": str(uuid4()), "supplier": str((supplier or self.supplier).pk),
                "expected_date": (timezone.localdate() + timedelta(days=5)).isoformat(), "comment": "",
                "lines-TOTAL_FORMS": "1", "lines-INITIAL_FORMS": "0", "lines-0-sku": str(sku.pk),
                "lines-0-qty": str(qty)}

    def test_manager_creates_order_with_supplier_goods_only(self):
        response = self.client.post(reverse("order_create"), self.order_data(self.other_sku))
        self.assertContains(response, "Выберите товар выбранного поставщика.")
        response = self.client.post(reverse("order_create"), self.order_data(self.sku, qty=24))
        order = PurchaseOrder.objects.get()
        self.assertRedirects(response, reverse("order_detail", args=[order.pk]))
        self.assertEqual(order.number, "ЗП-00001")
        self.assertEqual(order.lines.get().price, Decimal("300"))
        self.assertEqual(order.total(), Decimal("7200"))

    def test_keeper_sees_orders_but_cannot_create_them(self):
        self.client.force_login(self.keeper)
        self.assertEqual(self.client.get(reverse("orders")).status_code, 200)
        self.assertEqual(self.client.get(reverse("order_create")).status_code, 403)
        self.assertEqual(self.client.get(reverse("reports")).status_code, 403)

    def make_order(self, qty=12):
        order = PurchaseOrder.objects.create(number="ЗП-00001", supplier=self.supplier, author=self.manager,
                                             status="progress")
        PurchaseOrderLine.objects.create(order=order, sku=self.sku, qty=qty, price=Decimal("300"))
        return order

    def test_receipt_from_order_takes_remaining_quantity_and_closes_order(self):
        order = self.make_order(qty=12)
        self.client.force_login(self.keeper)
        page = self.client.get(reverse("receipt_create") + f"?order={order.pk}")
        self.assertContains(page, order.number)
        response = self.client.post(reverse("receipt_create"), {
            "creation_key": str(uuid4()), "order": str(order.pk), "supplier": str(self.supplier.pk),
            "invoice": "УПД-5102", "invoice_date": "2026-11-28", "comment": "",
            "lines-TOTAL_FORMS": "0", "lines-INITIAL_FORMS": "0"})
        receipt = Receipt.objects.get()
        self.assertRedirects(response, reverse("receipt_detail", args=[receipt.pk]))
        self.assertEqual(receipt.order, order)
        self.assertEqual(receipt.lines.get().expected_qty, 12)

        for _ in range(11):
            register_scan(receipt, "4600000000916")
        post_receipt(receipt, self.keeper)
        order.refresh_from_db()
        self.assertEqual(order.status, "partial")
        self.assertEqual(replenishment.order_progress(order)[0]["left"], 1)
        self.assertEqual(replenishment.in_transit(self.sku), 1)

        # вторая приёмка по тому же заказу ждёт только недопоставленную штуку
        self.client.post(reverse("receipt_create"), {
            "creation_key": str(uuid4()), "order": str(order.pk), "supplier": str(self.supplier.pk),
            "invoice": "УПД-5110", "lines-TOTAL_FORMS": "0", "lines-INITIAL_FORMS": "0"})
        second = Receipt.objects.exclude(pk=receipt.pk).get()
        self.assertEqual(second.lines.get().expected_qty, 1)
        register_scan(second, "4600000000916")
        post_receipt(second, self.keeper)
        order.refresh_from_db()
        self.assertEqual(order.status, "done")

    def test_order_of_other_supplier_is_rejected_on_receipt(self):
        order = self.make_order()
        response = self.client.post(reverse("receipt_create"), {
            "creation_key": str(uuid4()), "order": str(order.pk), "supplier": str(self.other.pk),
            "invoice": "УПД-1", "lines-TOTAL_FORMS": "0", "lines-INITIAL_FORMS": "0"})
        self.assertContains(response, "Заказ оформлен другому поставщику.")
        self.assertFalse(Receipt.objects.exists())

    def test_close_partial_order_and_cancel_draft(self):
        order = self.make_order()
        order.status = "partial"
        order.save()
        self.client.post(reverse("order_close", args=[order.pk]))
        order.refresh_from_db()
        self.assertEqual(order.status, "done")
        draft = PurchaseOrder.objects.create(number="ЗП-00002", supplier=self.supplier, author=self.manager)
        self.client.post(reverse("order_mark_sent", args=[draft.pk]))
        draft.refresh_from_db()
        self.assertEqual(draft.status, "progress")
        self.client.post(reverse("order_close", args=[draft.pk]))
        draft.refresh_from_db()
        self.assertEqual(draft.status, "cancel")

    def test_auto_order_rounds_to_boxes_and_respects_transit(self):
        deficits = replenishment.check_min_stock()
        item = next(d for d in deficits if d["sku"] == self.sku)
        self.assertEqual(item["order_qty"], 36)   # до 27 шт. не хватает 25 — это три короба по 12
        self.client.post(reverse("auto_orders"))
        order = PurchaseOrder.objects.get(supplier=self.supplier)
        self.assertTrue(order.auto_created)
        self.assertEqual(order.status, "draft")
        self.assertEqual(order.expected_date, timezone.localdate() + timedelta(days=5))
        # повторный автозаказ не дублирует позицию: она уже в пути
        self.assertFalse(any(d["sku"] == self.sku for d in replenishment.check_min_stock()))

    def test_order_pdf_and_email_draft(self):
        order = self.make_order()
        pdf = self.client.get(reverse("order_print", args=[order.pk]))
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        self.assertTrue(b"".join(pdf.streaming_content).startswith(b"%PDF"))
        eml = self.client.post(reverse("order_send", args=[order.pk]))
        self.assertEqual(eml["Content-Type"], "message/rfc822")
        self.assertIn(b"X-Unsent: 1", b"".join(eml.streaming_content))

    def test_reports_pages_and_exports(self):
        shipment = Shipment.objects.create(number="ОТ-00001", kind="hall", recipient="Зал", basis="Заявка 1",
                                           author=self.manager, status="done")
        ShipmentLine.objects.create(shipment=shipment, sku=self.sku, cell=self.cell, qty=4)
        for report in ("abc", "stock", "suppliers", "moves"):
            page = self.client.get(reverse("reports"), {"report": report, "days": 30})
            self.assertEqual(page.status_code, 200, report)
            for fmt, magic in (("xlsx", b"PK"), ("pdf", b"%PDF")):
                response = self.client.get(reverse("report_export", args=[fmt]), {"report": report, "days": 30})
                self.assertTrue(b"".join(response.streaming_content).startswith(magic), (report, fmt))
        page = self.client.get(reverse("reports"), {"report": "abc", "days": 30})
        self.assertContains(page, "DM-121")
        self.assertEqual(page.context["data"]["data"][0]["value"], Decimal("2400"))
        self.assertEqual(page.context["data"]["data"][0]["group"], "A")
