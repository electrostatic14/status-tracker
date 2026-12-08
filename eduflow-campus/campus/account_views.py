from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm, SetPasswordForm
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render

from .access import audit, require, roles
from .common import form_page
from .models import Role

User = get_user_model()


def manageable_accounts():
    return User.objects.filter(is_staff=False, is_superuser=False)


@login_required
def account_list(request):
    require(Role.TECH in roles(request.user))
    query = request.GET.get("q", "").strip()[:120]
    accounts = manageable_accounts().prefetch_related("roleassignment_set").order_by("username")
    if query:
        accounts = accounts.filter(Q(username__icontains=query) | Q(first_name__icontains=query) | Q(last_name__icontains=query))
    page = Paginator(accounts, 30).get_page(request.GET.get("page"))
    for account in page:
        account.can_edit = account.pk != request.user.pk and all(
            role.role != Role.TECH for role in account.roleassignment_set.all()
        )
    return render(request, "campus/accounts.html", {"title": "Управление аккаунтами", "page": page, "query": query})


class AccountEditForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ("first_name", "last_name", "is_active")
        labels = {"is_active": "Разрешить вход"}


@login_required
def edit_account(request, pk):
    require(Role.TECH in roles(request.user))
    with transaction.atomic():
        account = get_object_or_404(manageable_accounts().select_for_update(), pk=pk)
        require(account.pk != request.user.pk and Role.TECH not in roles(account))
        was_active = account.is_active
        form = AccountEditForm(request.POST or None, instance=account)
        if request.method == "POST" and form.is_valid():
            account = form.save(commit=False)
            if was_active and not account.is_active:
                account.set_unusable_password()
            account.save(update_fields=["first_name", "last_name", "is_active", "password"])
            audit(request.user, "account.update", account, before={"active": was_active}, after={"active": account.is_active})
            messages.success(request, "Аккаунт обновлён.")
            return redirect("account-list")
    return form_page(request, "Изменить аккаунт", form, introduction=account.username)


@login_required
def reset_account_password(request, pk):
    require(Role.TECH in roles(request.user))
    with transaction.atomic():
        account = get_object_or_404(manageable_accounts().select_for_update(), pk=pk)
        require(account.pk != request.user.pk and Role.TECH not in roles(account))
        form = SetPasswordForm(account, request.POST or None)
        if request.method == "POST" and form.is_valid():
            form.save()
            audit(request.user, "account.password_reset", account)
            messages.success(request, "Новый пароль сохранён.")
            return redirect("account-list")
    return form_page(request, "Назначить новый пароль", form, introduction=account.username)


@login_required
def change_password(request):
    form = PasswordChangeForm(request.user, request.POST or None)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            user = form.save()
            audit(user, "account.password_change", user)
        update_session_auth_hash(request, user)
        messages.success(request, "Пароль изменён.")
        return redirect("profile")
    return form_page(request, "Изменить свой пароль", form)
