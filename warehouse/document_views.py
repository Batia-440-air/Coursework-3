"""Пометка документов на удаление и окончательное удаление помеченных (по образцу 1С:Предприятие)."""
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST

from .permissions import ADMIN
from .services.documents import (DOC_TYPES, can_edit, delete_block_reason, doc_type, mark_block_reason,
                                 marked_documents)
from .views import role_required


def user_has_roles(user, roles):
    return user.is_superuser or user.groups.filter(name__in=roles).exists()


def document_state(request, document):
    """Что пользователь может сделать с документом на его карточке."""
    t = doc_type(document)
    allowed = user_has_roles(request.user, t.roles)
    editable = allowed and t.edit_route and can_edit(document)
    mark_reason = mark_block_reason(document)
    return {
        "marked": document.deletion_mark,
        "can_change": allowed,
        "edit_url": reverse(t.edit_route, args=[document.pk]) if editable else "",
        "can_mark": allowed and mark_reason is None,
        "mark_reason": mark_reason,
        "mark_url": reverse("document_mark", args=[t.kind, document.pk]),
        "posted": document.status == "done",
    }


@require_POST
@role_required(*DOC_TYPES["receipt"].roles)
def document_mark(request, kind, pk):
    """Установить или снять пометку на удаление."""
    t = DOC_TYPES.get(kind)
    if t is None:
        raise Http404
    if not user_has_roles(request.user, t.roles):
        raise PermissionDenied
    with transaction.atomic():
        document = get_object_or_404(t.model.objects.select_for_update(), pk=pk)
        if document.deletion_mark:
            document.deletion_mark = False
            document.save(update_fields=["deletion_mark"])
            messages.success(request, f"{t.title} {document.number}: пометка на удаление снята.")
        else:
            reason = mark_block_reason(document)
            if reason:
                messages.error(request, reason)
            else:
                document.deletion_mark = True
                document.save(update_fields=["deletion_mark"])
                messages.success(request, f"{t.title} {document.number}: установлена пометка на удаление.")
    return redirect(t.detail_route, pk=pk)


@role_required(ADMIN)
@require_http_methods(["GET", "POST"])
def marked_documents_view(request):
    """Список помеченных документов; администратор удаляет выбранные окончательно после проверки ссылок."""
    if request.method == "POST":
        chosen = set(request.POST.getlist("doc"))
        deleted, skipped = [], []
        with transaction.atomic():
            for row in marked_documents():
                key = f"{row['type'].kind}:{row['doc'].pk}"
                if key not in chosen:
                    continue
                reason = delete_block_reason(row["doc"])
                if reason:
                    skipped.append(f"{row['doc'].number} ({reason})")
                    continue
                deleted.append(row["doc"].number)
                row["doc"].delete()
        if deleted:
            messages.success(request, "Удалены документы: " + ", ".join(deleted))
        if skipped:
            messages.error(request, "Не удалены: " + "; ".join(skipped))
        if not deleted and not skipped:
            messages.info(request, "Отметьте документы, которые нужно удалить.")
        return redirect("marked_documents")
    return render(request, "warehouse/marked_documents.html", {"rows": marked_documents()})
