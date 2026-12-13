"""Оформление и просмотр внутренних складских перемещений."""
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Prefetch, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST

from .models import Transfer, TransferLine
from .operations_forms import TransferForm, transfer_lines_formset
from .line_editor import editor_config, initial_from_query
from .listing import OPEN_DONE_CANCEL, filter_documents
from .services.documents import edit_block_reason
from .services.numbering import lock_document_numbers, next_number
from .services.stock import StockError, post_transfer
from .views import STOCK, role_required


def _new_document(form, user, prefix):
    model = form._meta.model
    lock_document_numbers(model)
    creation_key = form.cleaned_data["creation_key"]
    existing = model.objects.filter(creation_key=creation_key).first()
    if existing is not None:
        if existing.author_id != user.pk:
            raise PermissionDenied
        return existing, False

    document = form.save(commit=False)
    document.creation_key = creation_key
    document.number = next_number(model, prefix)
    document.author = user
    document.save()
    return document, True


def _active_lines(formset):
    return [line for line in formset.cleaned_data if line and not line.get("DELETE")]


@role_required(*STOCK)
def transfers(request):
    queryset = Transfer.objects.select_related("author").annotate(units=Sum("lines__qty")).order_by("-created_at", "-pk")
    queryset, filters = filter_documents(
        request, queryset, statuses=OPEN_DONE_CANCEL,
        search=("number", "comment", "lines__sku__product__name", "lines__sku__product__article",
                "lines__sku__barcode", "lines__cell_from__code", "lines__cell_to__code"),
        placeholder="Номер, товар, штрихкод или ячейка",
        selects=[("reason", "Основание", Transfer.REASONS, "reason")])
    page = Paginator(queryset, 25).get_page(request.GET.get("page"))
    return render(request, "warehouse/transfers.html", {"transfers": page.object_list, "page_obj": page,
                                                        "filters": filters})


def _transfer_form(request, transfer=None):
    data = request.POST if request.method == "POST" else None
    form = TransferForm(data, instance=transfer)
    if transfer is not None:
        form.fields["creation_key"].required = False
        initial = [{"sku": l.sku_id, "cell_from": l.cell_from_id, "cell_to": l.cell_to_id, "qty": l.qty}
                   for l in transfer.lines.order_by("pk")]
    else:
        initial = initial_from_query(request, "transfer")
    lines = transfer_lines_formset(data, prefix="lines", initial=None if data is not None else initial)
    header_valid = form.is_valid()
    lines_valid = lines.is_valid()
    if header_valid and lines_valid:
        with transaction.atomic():
            if transfer is None:
                transfer, created = _new_document(form, request.user, "ПМ")
            else:
                locked = Transfer.objects.select_for_update().get(pk=transfer.pk)
                if edit_block_reason(locked):
                    messages.error(request, edit_block_reason(locked))
                    return redirect("transfer_detail", pk=transfer.pk)
                form.save()
                transfer.lines.all().delete()
                created = None
            if created is not False:
                TransferLine.objects.bulk_create([
                    TransferLine(transfer=transfer, sku=line["sku"], cell_from=line["cell_from"],
                                 cell_to=line["cell_to"], qty=line["qty"])
                    for line in _active_lines(lines)
                ])
        if created:
            messages.success(request, f"Создано перемещение {transfer.number}")
        elif created is None:
            messages.success(request, f"Перемещение {transfer.number} изменено.")
        return redirect("transfer_detail", pk=transfer.pk)

    return render(request, "warehouse/operation_form.html", {
        "form": form, "lines": lines, "kind": "transfer", "back_route": "transfers", "editing": transfer is not None,
        "title": f"Изменение перемещения {transfer.number}" if transfer else "Новое перемещение",
        "back_url": reverse("transfer_detail", args=[transfer.pk]) if transfer else "",
        "editor": editor_config(lines, "transfer"),
    })


@role_required(*STOCK)
@require_http_methods(["GET", "POST"])
def transfer_create(request):
    return _transfer_form(request)


@role_required(*STOCK)
@require_http_methods(["GET", "POST"])
def transfer_edit(request, pk):
    transfer = get_object_or_404(Transfer, pk=pk)
    reason = edit_block_reason(transfer)
    if reason:
        messages.error(request, reason)
        return redirect("transfer_detail", pk=pk)
    return _transfer_form(request, transfer)


@role_required(*STOCK)
def transfer_detail(request, pk):
    transfer = get_object_or_404(
        Transfer.objects.select_related("author").prefetch_related(Prefetch(
            "lines", queryset=TransferLine.objects.select_related("sku__product", "cell_from", "cell_to").order_by("pk"),
        )),
        pk=pk,
    )
    from .document_views import document_state

    return render(request, "warehouse/transfer_detail.html", {"transfer": transfer,
                                                               "doc_state": document_state(request, transfer)})


@require_POST
@role_required(*STOCK)
def transfer_post(request, pk):
    transfer = get_object_or_404(Transfer, pk=pk)
    try:
        post_transfer(transfer, request.user)
        messages.success(request, f"Перемещение {transfer.number} проведено. Остатки обновлены.")
    except StockError as error:
        messages.error(request, str(error))
    return redirect("transfer_detail", pk=transfer.pk)
