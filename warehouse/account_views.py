from django.contrib import messages
from django.contrib.auth import get_user_model, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm
from django.forms import ModelForm
from django.shortcuts import redirect, render


class ProfileForm(ModelForm):
    class Meta:
        model = get_user_model()
        fields = ("first_name", "last_name", "email")


@login_required
def profile(request):
    user = request.user
    details = ProfileForm(instance=user)
    password = PasswordChangeForm(user)
    if request.method == "POST":
        if request.POST.get("action") == "password":
            password = PasswordChangeForm(user, request.POST)
            if password.is_valid():
                update_session_auth_hash(request, password.save())
                messages.success(request, "Пароль изменён")
                return redirect("profile")
        elif request.POST.get("action") == "details":
            details = ProfileForm(request.POST, instance=user)
            if details.is_valid():
                details.save()
                messages.success(request, "Профиль обновлён")
                return redirect("profile")
    return render(request, "warehouse/profile.html", {"details": details, "password": password})
