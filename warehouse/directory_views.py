"""Справочник поставщиков и источников поставки (РЦ сети, прямые поставщики)."""
from django import forms
from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from .models import Supplier
from .views import MANAGE, role_required


class SupplierForm(forms.ModelForm):
    class Meta:
        model = Supplier
        fields = ("name", "inn", "phone", "email", "lead_time_days")
        help_texts = {"inn": "Для распределительного центра сети можно не заполнять.",
                      "lead_time_days": "Через сколько дней после заказа приходит поставка. "
                                        "Используется при расчёте точки заказа."}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["inn"].required = False
        self.fields["lead_time_days"].required = False

    def clean_lead_time_days(self):
        value = self.cleaned_data.get("lead_time_days")
        return 3 if value is None else value

    def clean_inn(self):
        inn = self.cleaned_data["inn"].strip()
        if inn and (not inn.isdigit() or len(inn) not in (10, 12)):
            raise forms.ValidationError("ИНН содержит 10 или 12 цифр.")
        return inn


@role_required(*MANAGE)
def suppliers(request):
    rows = Supplier.objects.annotate(models_count=Count("product", distinct=True)).order_by("name")
    page = Paginator(rows, 30).get_page(request.GET.get("page"))
    return render(request, "warehouse/suppliers.html", {"suppliers": page.object_list, "page_obj": page})


@role_required(*MANAGE)
@require_http_methods(["GET", "POST"])
def supplier_edit(request, pk=None):
    supplier = get_object_or_404(Supplier, pk=pk) if pk else None
    form = SupplierForm(request.POST if request.method == "POST" else None, instance=supplier)
    if request.method == "POST" and form.is_valid():
        saved = form.save()
        messages.success(request, f"Карточка «{saved.name}» сохранена.")
        return redirect("suppliers")
    return render(request, "warehouse/supplier_form.html", {"form": form, "supplier": supplier})
