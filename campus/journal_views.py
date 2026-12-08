from decimal import Decimal

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.urls import path

from . import grading as g, models as m
from .access import dean_groups, manages, own_enrollments, require, roles, teaches, visible_enrollments, visible_offerings
from .common import apply_action, form_page


def get_offering(user, pk):
    return get_object_or_404(visible_offerings(user), pk=pk)


def get_enrollment(user, pk):
    row = get_object_or_404(m.Enrollment.objects.select_related("offering__discipline", "offering__semester", "student__user"), pk=pk)
    require(visible_enrollments(user, row.offering).filter(pk=pk).exists())
    return row


@login_required
def journal(request, offering_id=None, enrollment_id=None):
    actor = request.user
    require(roles(actor) & {m.Role.STUDENT, m.Role.TEACHER, m.Role.DEPARTMENT, m.Role.DEAN})
    offerings = visible_offerings(actor)
    semester = request.GET.get("semester")
    if semester and semester.isdigit():
        offerings = offerings.filter(semester_id=int(semester))
    if enrollment_id:
        enrollment = get_enrollment(actor, enrollment_id)
        offering = enrollment.offering
    elif offering_id:
        offering = get_offering(actor, offering_id)
        qs = visible_enrollments(actor, offering)
        require(teaches(actor, offering) or manages(actor, offering) or qs.exists())
        enrollment = qs.first() if qs.count() == 1 else None
    else:
        return render(request, "campus/journal_index.html", {"title": "Электронный журнал", "offerings": offerings,
                      "semesters": m.Semester.objects.filter(offering__in=visible_offerings(actor)).distinct(), "selected": semester})
    edit = teaches(actor, offering)
    manager = manages(actor, offering)
    context = {"title": "Электронный журнал", "offering": offering, "enrollment": enrollment,
               "edit": edit, "manager": manager, "enrollments": visible_enrollments(actor, offering)}
    if enrollment:
        slots = m.AssessmentSlot.objects.filter(offering=offering).select_related("week", "category")
        week = request.GET.get("week")
        category = request.GET.get("category")
        if week and week.isdigit():
            slots = slots.filter(week_id=int(week))
        if category and category.isdigit():
            slots = slots.filter(category_id=int(category))
        marks = {mark.slot_id: mark for mark in enrollment.marks.all()}
        moment = timezone.now()
        rows = []
        for slot in slots:
            state = g.week_status(slot.week, moment)
            allowed = state in {"Открыта", "Льготный период"}
            if edit and state == "Закрыта" and g.active_grant(actor, enrollment, slot.week, moment):
                state, allowed = "Временно открыта", True
            rows.append((slot, marks.get(slot.pk), state, edit and allowed and enrollment.active and offering.active))
        periods = [g.period_result(enrollment, number) for number in (1, 2)]
        rating = g.admission(periods)
        provisional = g.mean([period.value for period in periods if period.value is not None])
        context.update(rows=rows, periods=periods, rating=rating, provisional=g.rounded(provisional) if provisional is not None else None,
                       admitted=rating is not None and rating >= g.ADMISSION, own=enrollment.student.user_id == actor.pk,
                       weeks=offering.semester.academicweek_set.all(), categories=m.AssessmentCategory.objects.filter(scheme__offering=offering),
                       selected_week=week, selected_category=category)
    return render(request, "campus/journal.html", context)


class MarkForm(forms.Form):
    status = forms.ChoiceField(label="Отметка", choices=[("", "Пусто"), *m.MarkStatus.choices], required=False)
    value = forms.DecimalField(label="Балл", min_value=0, max_value=100, decimal_places=2, required=False)

    def clean(self):
        data = super().clean()
        if (data.get("status") == m.MarkStatus.SCORE) != (data.get("value") is not None):
            self.add_error("value", "Укажите балл только для числовой отметки.")
        return data


@login_required
def mark(request, enrollment_id, slot_id):
    enrollment = get_enrollment(request.user, enrollment_id)
    require(teaches(request.user, enrollment.offering))
    slot = get_object_or_404(m.AssessmentSlot, pk=slot_id, offering=enrollment.offering)
    existing = enrollment.marks.filter(slot=slot).first()
    form = MarkForm(request.POST or None, initial={"status": existing.status, "value": existing.value} if existing else None)
    response = apply_action(request, form, lambda **values: g.change_mark(request.user, enrollment, slot, **values),
                            "journal-entry", enrollment.pk)
    return response or form_page(request, "Отметка в журнале", form, introduction=f"{enrollment.student} · {slot}")


class SchemeForm(forms.Form):
    multiple = forms.BooleanField(label="Несколько отметок по категории в неделю", required=False)
    control_weight = forms.DecimalField(label="Вес отдельного РК, % (0 — накопительный режим)", min_value=0, max_value=100, decimal_places=2)
    categories = forms.CharField(label="Категории и веса", widget=forms.Textarea(attrs={"rows": 5}),
                                 help_text="По одной категории на строку в формате: Лекция = 20")
    reason = forms.CharField(label="Основание изменения кафедрой", required=False, max_length=300)

    def clean_categories(self):
        pairs = []
        for line in self.cleaned_data["categories"].splitlines():
            if not line.strip():
                continue
            name, sep, weight = line.partition("=")
            if not (sep and name.strip() and len(name.strip()) <= 80):
                raise forms.ValidationError("Укажите название и вес каждой категории через знак «=».")
            field = forms.DecimalField(min_value=0, max_value=100, decimal_places=2)
            pairs.append((name.strip(), field.clean(weight.strip().replace(",", "."))))
        g.weights_total([weight for _, weight in pairs])
        return pairs


@login_required
def scheme(request, offering_id):
    offering = get_offering(request.user, offering_id)
    require(teaches(request.user, offering) or manages(request.user, offering))
    saved = m.AssessmentScheme.objects.filter(offering=offering).first()
    initial = {"control_weight": Decimal("0")}
    if saved:
        initial.update(multiple=saved.multiple, control_weight=saved.control_weight,
                       categories="\n".join(f"{c.name} = {c.weight}" for c in saved.categories.filter(active=True)))
    form = SchemeForm(request.POST or None, initial=initial)
    response = apply_action(request, form, lambda **values: g.save_scheme(request.user, offering, **values),
                            "journal-offering", offering.pk)
    return response or form_page(request, "Схема оценивания", form, introduction=str(offering))


class SlotForm(forms.Form):
    week = forms.ModelChoiceField(label="Неделя", queryset=m.AcademicWeek.objects.none())
    category = forms.ModelChoiceField(label="Категория", queryset=m.AssessmentCategory.objects.none(), required=False)
    title = forms.CharField(label="Название позиции", max_length=120)
    kind = forms.ChoiceField(label="Вид позиции", choices=m.AssessmentSlot.Kind.choices, initial=m.AssessmentSlot.Kind.CURRENT)


@login_required
def slot(request, offering_id):
    offering = get_offering(request.user, offering_id)
    require(teaches(request.user, offering))
    form = SlotForm(request.POST or None)
    form.fields["week"].queryset = offering.semester.academicweek_set.all()
    form.fields["category"].queryset = m.AssessmentCategory.objects.filter(scheme__offering=offering, active=True)
    response = apply_action(request, form, lambda **values: g.add_slot(request.user, offering, **values),
                            "journal-offering", offering.pk)
    return response or form_page(request, "Добавить оценочную позицию", form, introduction=str(offering))


@login_required
def approve(request, enrollment_id, number):
    enrollment = get_enrollment(request.user, enrollment_id)
    require(number in (1, 2) and (teaches(request.user, enrollment.offering) or manages(request.user, enrollment.offering)))
    form = forms.Form(request.POST or None)
    response = apply_action(request, form, lambda: g.approve_period(request.user, enrollment, number),
                            "journal-entry", enrollment.pk)
    return response or form_page(request, f"Утвердить РК{number}", form, introduction=str(enrollment), submit_label="Утвердить")


class UnlockForm(forms.Form):
    week = forms.ModelChoiceField(label="Неделя", queryset=m.AcademicWeek.objects.none())
    enrollments = forms.ModelMultipleChoiceField(label="Студенты", queryset=m.Enrollment.objects.none(), widget=forms.CheckboxSelectMultiple)
    reason = forms.CharField(label="Причина", max_length=300, widget=forms.Textarea(attrs={"rows": 4}))

    def clean_enrollments(self):
        rows = self.cleaned_data["enrollments"]
        if rows.values("group").distinct().count() > 1:
            raise forms.ValidationError("Подайте отдельную заявку для каждой академической группы.")
        return rows


@login_required
def unlock_create(request, offering_id):
    offering = get_offering(request.user, offering_id)
    require(teaches(request.user, offering))
    form = UnlockForm(request.POST or None)
    form.fields["week"].queryset = offering.semester.academicweek_set.all()
    form.fields["enrollments"].queryset = offering.enrollment_set.filter(active=True).select_related("student__user")
    response = apply_action(request, form, lambda **values: g.request_unlock(request.user, offering, **values), "unlocks")
    return response or form_page(request, "Запросить открытие недели", form, introduction=str(offering))


@login_required
def unlocks(request):
    user = request.user
    require(roles(user) & {m.Role.TEACHER, m.Role.DEAN})
    items = m.UnlockRequest.objects.select_related("offering__discipline", "week", "teacher").prefetch_related("enrollments", "grants")
    visible = []
    for item in items:
        dean = g.can_decide(user, item)
        if dean or item.teacher_id == user.pk or any(grant.teacher_id == user.pk for grant in item.grants.all()):
            visible.append((item, dean))
    return render(request, "campus/unlocks.html", {"title": "Открытие журнала", "items": visible})


class DecisionForm(forms.Form):
    approved = forms.TypedChoiceField(label="Решение", choices=[("yes", "Одобрить"), ("no", "Отклонить")], coerce=lambda value: value == "yes")
    teacher = forms.ModelChoiceField(label="Разрешённый преподаватель", queryset=get_user_model().objects.none(), required=False)
    expires_at = forms.DateTimeField(label="Действует до (Алматы)", required=False, widget=forms.DateTimeInput(attrs={"type": "datetime-local"}))
    comment = forms.CharField(label="Комментарий", max_length=300, required=False)


@login_required
def unlock_decide(request, pk):
    item = get_object_or_404(m.UnlockRequest, pk=pk)
    require(g.can_decide(request.user, item))
    form = DecisionForm(request.POST or None, initial={"teacher": item.teacher_id})
    form.fields["teacher"].queryset = get_user_model().objects.filter(
        pk__in=item.offering.teachingassignment_set.filter(active=True).values("staff__user_id"),
        roleassignment__role=m.Role.TEACHER, is_active=True,
    ).exclude(pk=request.user.pk).distinct()
    response = apply_action(request, form, lambda **values: g.decide_unlock(request.user, item, **values), "unlocks")
    return response or form_page(request, "Решение по заявке", form, introduction=item.reason)


@login_required
def unlock_revoke(request, pk):
    grant = get_object_or_404(m.UnlockGrant, pk=pk)
    require(dean_groups(request.user).filter(group_id=grant.enrollment.group_id).exists() and grant.request.teacher_id != request.user.pk)
    form = forms.Form(request.POST or None)
    return apply_action(request, form, lambda: g.revoke_grant(request.user, grant), "unlocks") or form_page(
        request, "Отозвать разрешение", form, introduction=str(grant.enrollment), submit_label="Отозвать")


urlpatterns = [
    path("journal/", journal, name="journal"),
    path("journal/stream/<int:offering_id>/", journal, name="journal-offering"),
    path("journal/stream/<int:offering_id>/scheme/", scheme, name="journal-scheme"),
    path("journal/stream/<int:offering_id>/slot/", slot, name="journal-slot"),
    path("journal/stream/<int:offering_id>/request/", unlock_create, name="unlock-create"),
    path("journal/student/<int:enrollment_id>/", journal, name="journal-entry"),
    path("journal/student/<int:enrollment_id>/mark/<int:slot_id>/", mark, name="journal-mark"),
    path("journal/student/<int:enrollment_id>/approve/<int:number>/", approve, name="journal-approve"),
    path("journal/unlocks/", unlocks, name="unlocks"),
    path("journal/unlocks/<int:pk>/", unlock_decide, name="unlock-decide"),
    path("journal/grants/<int:pk>/revoke/", unlock_revoke, name="unlock-revoke"),
]
