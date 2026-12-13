"""Тесты приёмки: ведомость поставки, сканирование изделий и коробов, расхождения, размещение."""
import json
from decimal import Decimal
from io import BytesIO
from uuid import uuid4

from django.contrib.auth.models import Group, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from openpyxl import Workbook

from .models import (SKU, Category, Cell, Notification, Product, Receipt, ReceiptLine, Stock, StockMovement,
                     Supplier, Zone)
from .services.stock import StockError, change_stock, post_receipt, suggest_cell


class ReceiptTests(TestCase):
    def setUp(self):
        self.u = User.objects.create_user("kl", password="x")
        self.u.groups.add(Group.objects.create(name="Кладовщик"))
        self.client.force_login(self.u)
        self.cat = Category.objects.create(name="Головные уборы")
        self.other = Category.objects.create(name="Верхняя одежда")
        self.sup = Supplier.objects.create(name="Поставщик", inn="")
        p = Product.objects.create(article="DM-1", name="Панама хлопковая", category=self.cat, supplier=self.sup,
                                   purchase_price=Decimal("200"), retail_price=Decimal("400"))
        self.sku = SKU.objects.create(product=p, size="50", color="белый", barcode="4600000000015",
                                      box_barcode="14600000000012", box_qty=12)
        za = Zone.objects.create(name="А", zone_type="STO")
        za.categories.add(self.cat)
        zv = Zone.objects.create(name="В", zone_type="STO")
        zv.categories.add(self.other)
        self.a1 = Cell.objects.create(zone=za, code="А-01-1", capacity=20)
        self.a2 = Cell.objects.create(zone=za, code="А-03-1", capacity=50)
        self.v1 = Cell.objects.create(zone=zv, code="В-01", capacity=100, storage="rail")

    def receipt(self, expected=12):
        r = Receipt.objects.create(number="ПР-00001", supplier=self.sup, author=self.u, invoice="УПД-1")
        ReceiptLine.objects.create(receipt=r, sku=self.sku, expected_qty=expected)
        return r

    def scan(self, r, code):
        return self.client.post(reverse("api_scan", args=[r.pk]), json.dumps({"barcode": code}),
                                content_type="application/json")

    # --- подбор ячейки
    def test_suggest_cell_prefers_profile_zone_with_most_space(self):
        self.assertEqual(suggest_cell(self.sku, 10), self.a2)

    def test_suggest_cell_prefers_cell_with_same_item(self):
        Stock.objects.create(sku=self.sku, cell=self.a1, qty=5)
        self.assertEqual(suggest_cell(self.sku, 10), self.a1)

    def test_suggest_cell_uses_other_zone_when_profile_is_full(self):
        self.assertEqual(suggest_cell(self.sku, 80), self.v1)

    def test_negative_stock_is_forbidden(self):
        with self.assertRaises(StockError):
            change_stock(self.sku, self.a1, -1, "OUT", "T", self.u)

    # --- создание приёмки по ведомости
    def test_receipt_created_from_xlsx_statement(self):
        wb = Workbook()
        ws = wb.active
        ws.append(["Ведомость поставки к УПД № 5102"])
        ws.append([])
        ws.append(["Штрихкод", "Наименование", "Количество"])
        ws.append(["4600000000015", "Панама", 12])
        ws.append(["Итого:", "", 12])
        buf = BytesIO()
        wb.save(buf)
        upload = SimpleUploadedFile("ved.xlsx", buf.getvalue())
        response = self.client.post(reverse("receipt_create"), {
            "creation_key": str(uuid4()), "supplier": self.sup.pk, "invoice": "УПД-5102", "invoice_date": "2026-11-29",
            "comment": "", "statement": upload, "lines-TOTAL_FORMS": "0", "lines-INITIAL_FORMS": "0"})
        r = Receipt.objects.get()
        self.assertRedirects(response, reverse("receipt_detail", args=[r.pk]))
        self.assertEqual(list(r.lines.values_list("sku_id", "expected_qty")), [(self.sku.pk, 12)])

    def test_receipt_statement_with_unknown_code_is_rejected(self):
        upload = SimpleUploadedFile("ved.csv", "Штрихкод;Количество\n4600000000999;3\n".encode())
        response = self.client.post(reverse("receipt_create"), {
            "creation_key": str(uuid4()), "supplier": self.sup.pk, "invoice": "УПД-1", "comment": "",
            "statement": upload, "lines-TOTAL_FORMS": "0", "lines-INITIAL_FORMS": "0"})
        self.assertContains(response, "Не распознаны строки ведомости")
        self.assertFalse(Receipt.objects.exists())

    def test_receipt_from_manual_lines_and_retry_safe(self):
        data = {"creation_key": str(uuid4()), "supplier": self.sup.pk, "invoice": "УПД-2", "comment": "",
                "lines-TOTAL_FORMS": "1", "lines-INITIAL_FORMS": "0", "lines-0-sku": self.sku.pk, "lines-0-qty": "6"}
        first = self.client.post(reverse("receipt_create"), data)
        second = self.client.post(reverse("receipt_create"), data)
        self.assertEqual(first.url, second.url)
        self.assertEqual(Receipt.objects.get().lines.get().expected_qty, 6)

    # --- сканирование
    def test_scan_item_and_box_codes(self):
        r = self.receipt(expected=24)
        self.assertEqual(self.scan(r, "4600000000015").json()["scanned"], 1)
        data = self.scan(r, "14600000000012").json()
        self.assertEqual((data["added"], data["scanned"]), (12, 13))

    def test_scan_unknown_code_and_bad_request(self):
        r = self.receipt()
        response = self.scan(r, "4600000999999")
        self.assertEqual(response.status_code, 404)
        self.assertIn("не найден", response.json()["error"])
        bad = self.client.post(reverse("api_scan", args=[r.pk]), "{", content_type="application/json")
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(r.lines.get().scanned_qty, 0)

    # --- проведение
    def test_post_receipt_with_shortage_places_goods_and_records(self):
        r = self.receipt(expected=12)
        for _ in range(11):
            self.scan(r, "4600000000015")
        self.client.post(reverse("receipt_post", args=[r.pk]))
        r.refresh_from_db()
        line = r.lines.get()
        self.assertEqual(r.status, "done")
        self.assertEqual((line.discrepancy(), line.cell), (-1, self.a2))
        self.assertEqual(Stock.objects.get(sku=self.sku, cell=self.a2).qty, 11)
        self.assertTrue(StockMovement.objects.filter(move_type="IN", qty=11, document=r.number).exists())
        self.assertTrue(Notification.objects.filter(text__contains="-1").exists())
        act = self.client.get(reverse("receipt_act", args=[r.pk]))
        self.assertTrue(b"".join(act.streaming_content).startswith(b"%PDF"))
        again = self.client.post(reverse("receipt_post", args=[r.pk]), follow=True)
        self.assertContains(again, "уже проведена")
        self.assertEqual(Stock.objects.get(sku=self.sku, cell=self.a2).qty, 11)

    def test_empty_receipt_cannot_be_posted(self):
        r = self.receipt()
        with self.assertRaises(StockError):
            post_receipt(r, self.u)

    def test_keeper_cannot_post_inventory_or_open_writeoffs(self):
        self.assertEqual(self.client.get(reverse("writeoffs")).status_code, 403)
        self.assertEqual(self.client.get(reverse("inventory_create")).status_code, 403)
        self.assertEqual(self.client.get(reverse("shipments")).status_code, 200)
