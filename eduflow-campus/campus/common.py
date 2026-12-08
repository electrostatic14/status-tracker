from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from .access import roles
from .models import Preference


def form_page(request, title, form, **context):
    return render(request, "campus/form.html", {"title": title, "form": form, **context})


def apply_action(request, form, action, destination, *args):
    if request.method == "POST" and form.is_valid():
        try:
            action(**form.cleaned_data)
        except ValidationError as error:
            form.add_error(None, error.messages)
        else:
            messages.success(request, "Изменения сохранены.")
            return redirect(destination, *args)
    return None


class PreferenceForm(forms.ModelForm):
    class Meta:
        model = Preference
        fields = ("theme", "language", "auto_exam")


@login_required
def profile(request):
    pref, _ = Preference.objects.get_or_create(user=request.user)
    form = PreferenceForm(request.POST or None, instance=pref)
    if "student" not in roles(request.user):
        form.fields.pop("auto_exam")
    if request.method == "POST" and form.is_valid():
        from .exam_service import update_preferences

        update_preferences(request.user, form.cleaned_data)
        messages.success(request, "Настройки сохранены.")
        return redirect("profile")
    return form_page(request, "Профиль и настройки", form, change_password=True,
                     introduction=request.user.get_full_name() or request.user.username)


@login_required
def notifications(request):
    qs = request.user.notification_set.all()
    if request.method == "POST":
        item = request.POST.get("item")
        if item:
            qs = qs.filter(pk=get_object_or_404(qs, pk=item).pk)
        qs.filter(read_at__isnull=True).update(read_at=timezone.now())
        return redirect("notifications")
    return render(request, "campus/notifications.html", {"title": "Уведомления", "items": qs[:100]})
