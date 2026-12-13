"""Общие формы складских документов (строки товаров, перемещения)."""
from uuid import uuid4

from django import forms
from django.forms import BaseFormSet, formset_factory
from django.forms.models import ModelChoiceIteratorValue
from django.utils import timezone

from .models import SKU, Cell, PurchaseOrder, Transfer


EMPTY_LABEL = "— выберите —"


class RussianEmptyLabel:
    """Русская подпись пустого варианта во всех выпадающих списках формы."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            if isinstance(field, forms.ModelChoiceField) and field.empty_label is not None:
                field.empty_label = EMPTY_LABEL


class DocumentForm(RussianEmptyLabel, forms.ModelForm):
    creation_key = forms.UUIDField(initial=uuid4, widget=forms.HiddenInput)


class OrderForm(DocumentForm):
    class Meta:
        model = PurchaseOrder
        fields = ("supplier", "expected_date", "comment")
        widgets = {"expected_date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")}
        help_texts = {"expected_date": "Подставляется по сроку поставки поставщика."}

    def clean_expected_date(self):
        value = self.cleaned_data.get("expected_date")
        start = timezone.localdate(self.instance.created_at) if self.instance.pk else timezone.localdate()
        if value and value < start:
            raise forms.ValidationError(f"Дата поставки не может быть раньше даты заказа ({start:%d.%m.%Y}).")
        return value


class TransferForm(DocumentForm):
    class Meta:
        model = Transfer
        fields = ("reason", "comment")


class SKUChoice(forms.ModelChoiceField):
    def label_from_instance(self, sku):
        return f"{sku.product.article} · {sku} · {sku.barcode}"


class OperationLine(RussianEmptyLabel, forms.Form):
    sku = SKUChoice(
        label="Товар",
        queryset=SKU.objects.select_related("product").order_by("product__article", "size", "color", "pk"),
    )
    qty = forms.IntegerField(label="Количество", min_value=1, max_value=2_147_483_647)


class SupplierSKUSelect(forms.Select):
    """Список товаров с поставщиком в data-атрибуте: форма заказа показывает товары выбранного поставщика."""

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        if isinstance(value, ModelChoiceIteratorValue):
            option["attrs"]["data-supplier"] = value.instance.product.supplier_id
        return option


class OrderLineForm(OperationLine):
    sku = SKUChoice(
        label="Товар",
        queryset=SKU.objects.select_related("product").order_by("product__article", "size", "color", "pk"),
        widget=SupplierSKUSelect,
    )


class OrderLines(BaseFormSet):
    def __init__(self, *args, supplier=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.supplier = supplier

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        seen = set()
        for form in self.forms:
            line = form.cleaned_data
            if not line or line.get("DELETE"):
                continue
            sku = line["sku"]
            if self.supplier is not None and sku.product.supplier_id != self.supplier.pk:
                form.add_error("sku", "Выберите товар выбранного поставщика.")
            if sku.pk in seen:
                form.add_error("sku", "Укажите количество этого товара в одной строке.")
            seen.add(sku.pk)


class TransferLineForm(OperationLine):
    """Строка перемещения: товар берут из ячейки, где он лежит, и кладут в другую ячейку."""
    cell_from = forms.ModelChoiceField(label="Из ячейки", queryset=Cell.objects.all())
    cell_to = forms.ModelChoiceField(label="В ячейку", queryset=Cell.objects.all())
    field_order = ("sku", "cell_from", "cell_to", "qty")

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("cell_from") is not None and cleaned["cell_from"] == cleaned.get("cell_to"):
            self.add_error("cell_to", "Выберите другую ячейку назначения.")
        return cleaned


class OperationLines(BaseFormSet):
    """Набор строк документа."""


class TransferLines(BaseFormSet):
    """Проверка при сохранении: в исходной ячейке должно хватать товара (с учётом всех строк документа)."""

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        from .models import Stock
        need = {}
        for form in self.forms:
            line = form.cleaned_data
            if not line or line.get("DELETE"):
                continue
            key = (line["sku"].pk, line["cell_from"].pk)
            need[key] = need.get(key, 0) + line["qty"]
            available = Stock.objects.filter(sku=line["sku"], cell=line["cell_from"]).values_list("qty", flat=True).first() or 0
            if need[key] > available:
                form.add_error("qty" if available else "cell_from",
                               f"В ячейке {line['cell_from']} есть {available} шт. этого товара.")


order_lines_formset = formset_factory(
    OrderLineForm, formset=OrderLines, extra=0, min_num=1, validate_min=True,
    max_num=200, validate_max=True, absolute_max=200, can_delete=True,
)
transfer_lines_formset = formset_factory(
    TransferLineForm, formset=TransferLines, extra=0, min_num=1, validate_min=True,
    max_num=200, validate_max=True, absolute_max=200, can_delete=True,
)
