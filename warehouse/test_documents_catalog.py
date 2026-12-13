"""Редактирование и пометка на удаление документов, карта и ячейки, карточка товара, новые товары, поиск."""
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import (SKU, Category, Cell, Product, PurchaseOrder, PurchaseOrderLine, Receipt, ReceiptLine, Shipment,
                     Stock, StockMovement, Supplier, Transfer, WriteOff, Zone)
from .permissions import ADMIN, KEEPER, MANAGER
from .services.stock import post_receipt, register_scan


class DocumentsAndCatalogTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("admin1", password="x")
        self.admin.groups.add(Group.objects.create(name=ADMIN))
        self.manager = User.objects.create_user("manager", password="x")
        self.manager.groups.add(Group.objects.create(name=MANAGER))
        self.keeper = User.objects.create_user("keeper", password="x")
        self.keeper.groups.add(Group.objects.create(name=KEEPER))
        self.client.force_login(self.manager)
        self.supplier = Supplier.objects.create(name="ООО «Северный ветер»", inn="7810234567", lead_time_days=5)
        self.cat = Category.objects.create(name="Головные уборы")
        self.product = Product.objects.create(article="DM-121", name="Панама хлопковая", category=self.cat,
                                              supplier=self.supplier, purchase_price=Decimal("300"),
                                              retail_price=Decimal("600"))
        self.sku = SKU.objects.create(product=self.product, size="48", color="белый", barcode="4600000000916",
                                      box_barcode="14600000000913", box_qty=12)
        self.sku2 = SKU.objects.create(product=self.product, size="50", color="белый", barcode="4600000000923")
        zone = Zone.objects.create(name="Зона А", zone_type="STO")
        zone.categories.add(self.cat)
        self.cell = Cell.objects.create(zone=zone, code="А-03-1", capacity=120)
        self.cell2 = Cell.objects.create(zone=zone, code="А-03-2", capacity=120)
        Stock.objects.create(sku=self.sku, cell=self.cell, qty=10)

    def order(self, status="draft"):
        order = PurchaseOrder.objects.create(number="ЗП-00001", supplier=self.supplier, author=self.manager,
                                             status=status)
        PurchaseOrderLine.objects.create(order=order, sku=self.sku, qty=12, price=Decimal("300"))
        return order

    def lines(self, *rows, **extra):
        data = {"lines-TOTAL_FORMS": str(len(rows)), "lines-INITIAL_FORMS": "0"}
        for i, row in enumerate(rows):
            data.update({f"lines-{i}-{k}": str(v) for k, v in row.items()})
        return data | extra

    # ---------------- редактирование

    def test_order_edit_replaces_lines_and_keeps_price(self):
        order = self.order()
        PurchaseOrderLine.objects.filter(order=order).update(price=Decimal("280"))
        date = (timezone.localdate() + timedelta(days=4)).isoformat()
        response = self.client.post(reverse("order_edit", args=[order.pk]), self.lines(
            {"sku": self.sku.pk, "qty": 24}, {"sku": self.sku2.pk, "qty": 6},
            supplier=self.supplier.pk, expected_date=date, comment="исправлено"))
        self.assertRedirects(response, reverse("order_detail", args=[order.pk]))
        prices = dict(order.lines.values_list("sku_id", "price"))
        self.assertEqual(prices, {self.sku.pk: Decimal("280"), self.sku2.pk: Decimal("300")})
        self.assertEqual(order.lines.get(sku=self.sku).qty, 24)
        order.refresh_from_db()
        self.assertEqual(order.comment, "исправлено")

    def test_order_with_receipt_cannot_be_edited_and_past_date_rejected(self):
        order = self.order(status="progress")
        Receipt.objects.create(number="ПР-00001", supplier=self.supplier, invoice="1", author=self.keeper, order=order)
        response = self.client.get(reverse("order_edit", args=[order.pk]), follow=True)
        self.assertContains(response, "пока по нему не начата приёмка")
        response = self.client.post(reverse("order_create"), self.lines(
            {"sku": self.sku.pk, "qty": 12}, creation_key=uuid4(), supplier=self.supplier.pk,
            expected_date=(timezone.localdate() - timedelta(days=1)).isoformat()))
        self.assertContains(response, "не может быть раньше даты заказа")

    def test_receipt_edit_keeps_scanned_lines(self):
        receipt = Receipt.objects.create(number="ПР-00001", supplier=self.supplier, invoice="1", author=self.keeper)
        ReceiptLine.objects.create(receipt=receipt, sku=self.sku, expected_qty=5)
        register_scan(receipt, self.sku.barcode)
        self.client.force_login(self.keeper)
        response = self.client.post(reverse("receipt_edit", args=[receipt.pk]), self.lines(
            {"sku": self.sku2.pk, "qty": 3}, supplier=self.supplier.pk, invoice="УПД-2", order=""))
        self.assertRedirects(response, reverse("receipt_detail", args=[receipt.pk]))
        lines = {l.sku_id: (l.expected_qty, l.scanned_qty) for l in receipt.lines.all()}
        self.assertEqual(lines, {self.sku.pk: (0, 1), self.sku2.pk: (3, 0)})
        receipt.refresh_from_db()
        self.assertEqual(receipt.invoice, "УПД-2")

    def test_transfer_edit_and_posted_document_is_locked(self):
        self.client.force_login(self.keeper)
        transfer = Transfer.objects.create(number="ПМ-00001", author=self.keeper)
        transfer.lines.create(sku=self.sku, cell_from=self.cell, cell_to=self.cell2, qty=2)
        response = self.client.post(reverse("transfer_edit", args=[transfer.pk]), self.lines(
            {"sku": self.sku.pk, "cell_from": self.cell.pk, "cell_to": self.cell2.pk, "qty": 5}, reason="move"))
        self.assertRedirects(response, reverse("transfer_detail", args=[transfer.pk]))
        self.assertEqual(transfer.lines.get().qty, 5)
        self.client.post(reverse("transfer_post", args=[transfer.pk]))
        response = self.client.get(reverse("transfer_edit", args=[transfer.pk]), follow=True)
        self.assertContains(response, "Проведённый или отменённый документ изменить нельзя")

    def test_shipment_edit_reallocates_pick_list(self):
        Stock.objects.create(sku=self.sku, cell=self.cell2, qty=3)
        self.client.force_login(self.keeper)
        shipment = Shipment.objects.create(number="ОТ-00001", author=self.keeper, recipient="Зал", basis="заявка")
        shipment.lines.create(sku=self.sku, cell=self.cell, qty=1)
        response = self.client.post(reverse("shipment_edit", args=[shipment.pk]), self.lines(
            {"sku": self.sku.pk, "qty": 5}, kind="hall", recipient="Зал", basis="заявка 2"))
        self.assertRedirects(response, reverse("shipment_detail", args=[shipment.pk]))
        self.assertEqual(sorted(shipment.lines.values_list("cell__code", "qty")), [("А-03-1", 2), ("А-03-2", 3)])

    def test_writeoff_lists_only_cells_with_goods(self):
        response = self.client.get(reverse("writeoff_create") + f"?sku={self.sku.pk}&cell={self.cell.pk}")
        cfg = response.context["editor"]
        self.assertEqual(cfg["rows"][0]["cell"], self.cell.pk)
        self.assertEqual([c["code"] for c in cfg["rows"][0]["item"]["cells"]], ["А-03-1"])
        response = self.client.post(reverse("writeoff_create"), self.lines(
            {"sku": self.sku.pk, "cell": self.cell2.pk, "qty": 1}, creation_key=uuid4(), reason="defect"))
        self.assertContains(response, "доступно 0 шт.")
        self.assertFalse(WriteOff.objects.exists())

    # ---------------- пометка на удаление

    def test_mark_blocks_posting_and_admin_deletes(self):
        self.client.force_login(self.keeper)
        transfer = Transfer.objects.create(number="ПМ-00001", author=self.keeper)
        transfer.lines.create(sku=self.sku, cell_from=self.cell, cell_to=self.cell2, qty=2)
        self.client.post(reverse("document_mark", args=["transfer", transfer.pk]))
        transfer.refresh_from_db()
        self.assertTrue(transfer.deletion_mark)
        response = self.client.post(reverse("transfer_post", args=[transfer.pk]), follow=True)
        self.assertContains(response, "помечен на удаление")
        self.assertEqual(Stock.objects.get(sku=self.sku, cell=self.cell).qty, 10)
        self.assertEqual(self.client.get(reverse("marked_documents")).status_code, 403)
        self.assertContains(self.client.get(reverse("transfers") + "?mark=only"), "ПМ-00001")
        self.assertNotContains(self.client.get(reverse("transfers") + "?mark=hide"), "ПМ-00001")
        self.client.force_login(self.admin)
        self.client.post(reverse("marked_documents"), {"doc": [f"transfer:{transfer.pk}"]})
        self.assertFalse(Transfer.objects.exists())

    def test_posted_document_cannot_be_marked_and_order_with_receipt_is_protected(self):
        receipt = Receipt.objects.create(number="ПР-00001", supplier=self.supplier, invoice="1", author=self.keeper)
        ReceiptLine.objects.create(receipt=receipt, sku=self.sku, expected_qty=1)
        register_scan(receipt, self.sku.barcode)
        post_receipt(receipt, self.keeper)
        response = self.client.post(reverse("document_mark", args=["receipt", receipt.pk]), follow=True)
        self.assertContains(response, "Проведённый документ нельзя пометить")
        order = self.order()
        Receipt.objects.create(number="ПР-00002", supplier=self.supplier, invoice="2", author=self.keeper, order=order,
                               deletion_mark=True)
        PurchaseOrder.objects.filter(pk=order.pk).update(deletion_mark=True)
        self.client.force_login(self.admin)
        response = self.client.post(reverse("marked_documents"), {"doc": [f"order:{order.pk}"]}, follow=True)
        self.assertContains(response, "На заказ ссылаются приёмки")
        self.assertTrue(PurchaseOrder.objects.filter(pk=order.pk).exists())

    def test_keeper_cannot_mark_order(self):
        order = self.order()
        self.client.force_login(self.keeper)
        self.assertEqual(self.client.post(reverse("document_mark", args=["order", order.pk])).status_code, 403)

    # ---------------- карта, ячейка, карточка товара, журнал

    def test_map_search_cell_page_and_journal_links(self):
        receipt = Receipt.objects.create(number="ПР-00001", supplier=self.supplier, invoice="1", author=self.keeper)
        ReceiptLine.objects.create(receipt=receipt, sku=self.sku2, expected_qty=1, cell=self.cell2)
        register_scan(receipt, self.sku2.barcode)
        post_receipt(receipt, self.keeper)
        response = self.client.get(reverse("map") + "?q=панама 50")
        self.assertEqual(response.context["hit_cells"], 1)
        self.assertContains(response, reverse("cell_detail", args=[self.cell2.pk]))
        response = self.client.get(reverse("cell_detail", args=[self.cell.pk]))
        self.assertContains(response, "Панама хлопковая, р.48, белый")
        self.assertContains(response, "10")
        response = self.client.get(reverse("journal"))
        self.assertContains(response, reverse("receipt_detail", args=[receipt.pk]))

    def test_sku_card_shows_document_chain_and_balance(self):
        order = self.order()
        receipt = Receipt.objects.create(number="ПР-00001", supplier=self.supplier, invoice="1", author=self.keeper,
                                         order=order)
        ReceiptLine.objects.create(receipt=receipt, sku=self.sku, expected_qty=12)
        for _ in range(3):
            register_scan(receipt, self.sku.barcode)
        post_receipt(receipt, self.keeper)
        response = self.client.get(reverse("sku_card", args=[self.sku.pk]))
        self.assertContains(response, "ЗП-00001")
        self.assertContains(response, "ПР-00001")
        self.assertEqual(response.context["total"], 13)
        self.assertEqual(response.context["movements"][0].balance, 13)

    # ---------------- новые товары и поиск

    def test_manager_creates_product_with_generated_barcodes(self):
        response = self.client.post(reverse("product_create"), {
            "article": "DM-300", "name": "Худи с капюшоном", "category": "", "new_category": "Толстовки",
            "supplier": self.supplier.pk, "gender": "U", "season": "ALL", "purchase_price": "900",
            "retail_price": "1800", "sizes": "98, 104", "colors": "серый, синий", "box_qty": "6", "min_stock": "2",
            "max_stock": "14", "barcodes": ""})
        skus = SKU.objects.filter(product__article="DM-300")
        self.assertEqual(skus.count(), 4)
        self.assertRedirects(response, reverse("sku_card", args=[skus.order_by("pk").first().pk]))
        self.assertTrue(Category.objects.filter(name="Толстовки").exists())
        codes = sorted(skus.values_list("barcode", flat=True))
        self.assertEqual(codes[0], "4600000000930")  # следующий номер после 4600000000923, с контрольной цифрой
        self.client.force_login(self.keeper)
        self.assertEqual(self.client.get(reverse("product_create")).status_code, 403)

    def test_api_search_by_words_barcode_and_stock(self):
        data = self.client.get(reverse("api_skus") + "?q=панама 48").json()
        self.assertEqual([i["id"] for i in data["items"]], [self.sku.pk])
        data = self.client.get(reverse("api_skus") + "?q=14600000000913").json()
        self.assertEqual(data["items"][0]["exact"], "box")
        data = self.client.get(reverse("api_skus") + "?q=панама&instock=sto").json()
        self.assertEqual([i["id"] for i in data["items"]], [self.sku.pk])

    def test_document_filters(self):
        Transfer.objects.create(number="ПМ-00001", author=self.keeper, comment="уплотнение")
        Transfer.objects.create(number="ПМ-00002", author=self.keeper, status="done")
        response = self.client.get(reverse("transfers") + "?status=open")
        self.assertContains(response, "ПМ-00001")
        self.assertNotContains(response, "ПМ-00002")
        response = self.client.get(reverse("transfers") + "?q=уплотн")
        self.assertEqual([t.number for t in response.context["transfers"]], ["ПМ-00001"])

    def test_unchanged_lines_are_saved_on_edit(self):
        """Строки, совпадающие с исходными (ничего не меняли), не должны считаться пустыми."""
        order = self.order()
        date = (timezone.localdate() + timedelta(days=4)).isoformat()
        response = self.client.post(reverse("order_edit", args=[order.pk]), self.lines(
            {"sku": self.sku.pk, "qty": 12}, supplier=self.supplier.pk, expected_date=date, comment="только дата"))
        self.assertRedirects(response, reverse("order_detail", args=[order.pk]))
        self.assertEqual(order.lines.get().qty, 12)
        response = self.client.post(reverse("writeoff_create") + f"?sku={self.sku.pk}&cell={self.cell.pk}",
                                    self.lines({"sku": self.sku.pk, "cell": self.cell.pk, "qty": 1},
                                               creation_key=uuid4(), reason="defect"))
        self.assertEqual(WriteOff.objects.get().lines.get().qty, 1)
