from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import SetPasswordForm, UserCreationForm, UsernameField
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods

from .permissions import ADMIN, ALL, ensure_admin_directory_access
from .views import role_required

User = get_user_model()
PROFILE_FIELDS = ("username", "first_name", "last_name", "email")
ROLE_CHOICES = tuple((role, role) for role in ALL)


class WarehouseUserCreateForm(UserCreationForm):
    roles = forms.MultipleChoiceField(label="Роли", choices=ROLE_CHOICES, widget=forms.CheckboxSelectMultiple)

    class Meta(UserCreationForm.Meta):
        model = User
        fields = (*PROFILE_FIELDS, "roles")


class WarehouseUserEditForm(forms.ModelForm):
    roles = forms.MultipleChoiceField(
        label="Роли", choices=ROLE_CHOICES, widget=forms.CheckboxSelectMultiple, required=False,
    )

    class Meta:
        model = User
        fields = (*PROFILE_FIELDS, "roles")
        field_classes = {"username": UsernameField}

    def __init__(self, *args, edit_roles, **kwargs):
        super().__init__(*args, **kwargs)
        if edit_roles:
            self.initial["roles"] = list(self.instance.groups.filter(name__in=ALL).values_list("name", flat=True))
        else:
            del self.fields["roles"]

    def clean_username(self):
        username = self.cleaned_data["username"]
        if username != self.instance.username and User.objects.exclude(pk=self.instance.pk).filter(
            username__iexact=username,
        ).exists():
            raise ValidationError("Пользователь с таким логином уже существует.")
        return username


def _can_edit(operator, target):
    return operator.is_superuser or operator.pk == target.pk or not (target.is_staff or target.is_superuser)


def _save_roles(user, roles):
    obsolete = Group.objects.filter(user=user, name__in=ALL).exclude(name__in=roles)
    user.groups.remove(*obsolete)
    if ADMIN in roles:
        ensure_admin_directory_access()
    user.groups.add(*(Group.objects.get_or_create(name=role)[0] for role in ALL if role in roles))
    # Администратору нужен вход в панель справочников
    staff = user.is_superuser or ADMIN in roles
    if user.is_staff != staff:
        user.is_staff = staff
        user.save(update_fields=["is_staff"])


@role_required(ADMIN)
@require_GET
def user_list(request):
    accounts = User.objects.prefetch_related("groups").order_by("username", "pk")
    query = request.GET.get("q", "").strip()
    if query:
        accounts = accounts.filter(
            Q(username__icontains=query) | Q(first_name__icontains=query)
            | Q(last_name__icontains=query) | Q(email__icontains=query),
        )
    page = Paginator(accounts, 30).get_page(request.GET.get("page"))
    rows = [
        (user, ", ".join(group.name for group in user.groups.all() if group.name in ALL), _can_edit(request.user, user))
        for user in page
    ]
    return render(request, "warehouse/user_list.html", {"rows": rows, "page_obj": page, "q": query})


@role_required(ADMIN)
@require_http_methods(["GET", "POST"])
def user_create(request):
    form = WarehouseUserCreateForm(request.POST if request.method == "POST" else None)
    if form.is_valid():
        try:
            with transaction.atomic():
                user = form.save()
                _save_roles(user, form.cleaned_data["roles"])
        except IntegrityError:
            if not User.objects.filter(username=form.instance.username).exists():
                raise
            form.add_error("username", "Пользователь с таким логином уже существует.")
        else:
            messages.success(request, f"Создана учётная запись «{user.username}».")
            return redirect("user_edit", pk=user.pk)
    return render(request, "warehouse/user_form.html", {"details": form})


@role_required(ADMIN)
@require_http_methods(["GET", "POST"])
@transaction.atomic
def user_edit(request, pk):
    accounts = User.objects.select_for_update() if request.method == "POST" else User.objects.all()
    user = get_object_or_404(accounts, pk=pk)
    if not _can_edit(request.user, user):
        raise PermissionDenied

    own_account = user.pk == request.user.pk
    action = request.POST.get("action")
    if request.method == "POST" and action not in {"details", "password"}:
        return HttpResponseBadRequest("Неизвестное действие.")
    if action == "password" and own_account:
        raise PermissionDenied

    details = WarehouseUserEditForm(
        request.POST if action == "details" else None,
        instance=user,
        edit_roles=not (own_account or user.is_superuser or user.is_staff),
    )
    password = None if own_account else SetPasswordForm(user, request.POST if action == "password" else None)
    if action == "details" and details.is_valid():
        try:
            with transaction.atomic():
                details.save(commit=False).save(update_fields=PROFILE_FIELDS)
                if "roles" in details.cleaned_data:
                    _save_roles(user, details.cleaned_data["roles"])
        except IntegrityError:
            if not User.objects.exclude(pk=user.pk).filter(username=user.username).exists():
                raise
            details.add_error("username", "Пользователь с таким логином уже существует.")
        else:
            messages.success(request, "Учётная запись обновлена.")
            return redirect("user_edit", pk=pk)
    if action == "password" and password.is_valid():
        password.save(commit=False).save(update_fields=["password"])
        messages.success(request, "Пароль изменён.")
        return redirect("user_edit", pk=pk)
    return render(request, "warehouse/user_form.html", {
        "details": details, "target": user, "password": password,
    })
