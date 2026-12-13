from django.contrib import admin

from . import models

admin.site.site_header = "Детские товары · справочники склада"
admin.site.site_title = "Справочники склада"

for m in [models.Category, models.Supplier, models.Zone]:
    admin.site.register(m)


class SKUInline(admin.TabularInline):
    model = models.SKU
    extra = 0
    fields = ("size", "color", "barcode", "box_barcode", "box_qty", "min_stock", "max_stock")


@admin.register(models.Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ("article", "name", "category", "supplier", "gender", "season")
    list_filter = ("category", "season", "gender")
    search_fields = ("article", "name")
    inlines = [SKUInline]


@admin.register(models.Cell)
class CellAdmin(admin.ModelAdmin):
    list_display = ("code", "zone", "storage", "capacity")
    list_filter = ("zone", "storage")


@admin.register(models.StockMovement)
class MovementAdmin(admin.ModelAdmin):
    list_display = ("created_at", "move_type", "sku", "qty", "cell_from", "cell_to", "document", "user")
    list_filter = ("move_type",)
