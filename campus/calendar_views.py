import calendar
from datetime import date, timedelta

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path
from django.utils import timezone

from . import models as m, scheduling as service
from .access import audit, departments, manages, require, roles, visible_offerings
from .common import apply_action, form_page
from .learning_views import DATETIME, DATETIME_FORMAT

DAY_NAMES = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
MONTHS = ("Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь")
KINDS = [("lesson", "Занятия"), ("exam", "Экзамены"), ("deadline", "Дедлайны"),
         ("academic", "Учебные события"), ("reminder", "Напоминания")]


def chosen_date(value):
    try:
        result = date.fromisoformat(value)
        return result if 1900 <= result.year <= 2200 else timezone.localdate()
    except (ValueError, TypeError):
        return timezone.localdate()


@login_required
def calendar_view(request, only_lessons=False):
    actor = request.user
    anchor = chosen_date(request.GET.get("date"))
    view = request.GET.get("view", "week" if only_lessons else "list")
    if view not in ("month", "week", "list"):
        view = "list"
    if view == "month":
        first = anchor.replace(day=1)
        last = anchor.replace(day=calendar.monthrange(anchor.year, anchor.month)[1])
        start = first - timedelta(days=first.weekday())
        end = last + timedelta(days=7 - last.weekday())
        previous, following = first - timedelta(days=1), last + timedelta(days=1)
        label = f"{MONTHS[anchor.month - 1]} {anchor.year}"
    else:
        start = anchor - timedelta(days=anchor.weekday()) if view == "week" else anchor
        interval = timedelta(days=7 if view == "week" else 14)
        end = start + interval
        previous, following = anchor - interval, anchor + interval
        label = f"{start:%d.%m} — {end - timedelta(days=1):%d.%m.%Y}"
    offering_id = request.GET.get("offering")
    scope = visible_offerings(actor)
    offering = get_object_or_404(scope, pk=offering_id) if offering_id and offering_id.isdigit() else None
    selected = request.GET.get("kind")
    rows = service.calendar_events(actor, start, end, include_all=not only_lessons,
                                   offering_id=offering.pk if offering else None)
    if selected and not only_lessons:
        rows = [item for item in rows if item.kind == selected]
    dates = {}
    for item in rows:
        dates.setdefault(timezone.localtime(item.starts).date(), []).append(item)
    days = [(start + timedelta(days=i), dates.get(start + timedelta(days=i), [])) for i in range((end - start).days)]
    managed = service.schedule_entries().filter(offering__semester__department_id__in=departments(actor)) if only_lessons else []
    return render(request, "campus/calendar.html", {"title": "Расписание" if only_lessons else "Учебный календарь",
                  "only_lessons": only_lessons, "view": view, "anchor": anchor, "days": days, "label": label,
                  "previous": previous, "following": following, "day_names": DAY_NAMES, "rows": rows,
                  "offerings": scope, "selected_kind": selected, "selected_offering": offering, "kinds": KINDS,
                  "manager": m.Role.DEPARTMENT in roles(actor), "student": m.Role.STUDENT in roles(actor), "managed": managed})


class LessonForm(forms.ModelForm):
    class Meta:
        model = m.ScheduleEntry
        fields = ("offering", "teaching", "starts_at", "ends_at", "location", "online", "recurring", "active")
        widgets = {name: forms.DateTimeInput(format=DATETIME_FORMAT, attrs=DATETIME) for name in ("starts_at", "ends_at")}

    def clean_online(self):
        from .learning import validate_url
        value = self.cleaned_data["online"]
        validate_url(value)
        return value


@login_required
def lesson_form(request, pk=None):
    actor = request.user
    require(m.Role.DEPARTMENT in roles(actor))
    managed = m.Offering.objects.filter(semester__department_id__in=departments(actor))
    item = get_object_or_404(m.ScheduleEntry, pk=pk, offering__in=managed) if pk else None
    form = LessonForm(request.POST or None, instance=item)
    form.fields["offering"].queryset = managed
    form.fields["teaching"].queryset = m.TeachingAssignment.objects.filter(offering__in=managed, active=True)
    return apply_action(request, form, lambda **values: service.save_lesson(actor, item, values), "schedule") or form_page(
        request, "Изменить занятие" if item else "Новое занятие", form)


class ExceptionForm(forms.Form):
    original_date = forms.DateField(label="Исходная дата", widget=forms.DateInput(attrs={"type": "date"}))
    kind = forms.ChoiceField(label="Изменение", choices=m.ScheduleException.Kind.choices)
    starts_at = forms.DateTimeField(label="Новое начало (Алматы)", required=False, widget=forms.DateTimeInput(attrs=DATETIME))
    ends_at = forms.DateTimeField(label="Новое окончание (Алматы)", required=False, widget=forms.DateTimeInput(attrs=DATETIME))
    location = forms.CharField(label="Новая аудитория", max_length=100, required=False)
    teaching = forms.ModelChoiceField(label="Назначение на замену", queryset=m.TeachingAssignment.objects.none(), required=False)


@login_required
def exception_form(request, pk):
    item = get_object_or_404(m.ScheduleEntry, pk=pk)
    require(manages(request.user, item.offering))
    form = ExceptionForm(request.POST or None)
    form.fields["teaching"].queryset = item.offering.teachingassignment_set.filter(active=True)
    return apply_action(request, form, lambda **values: service.save_exception(request.user, item, **values), "schedule") or form_page(
        request, "Исключение из расписания", form, introduction=str(item))


class EventForm(forms.ModelForm):
    class Meta:
        model = m.AcademicEvent
        fields = ("semester", "title", "date", "note")
        widgets = {"date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"})}


@login_required
def academic_event(request, pk=None):
    actor = request.user
    require(m.Role.DEPARTMENT in roles(actor))
    allowed = m.Semester.objects.filter(department_id__in=departments(actor))
    if pk is None and request.method == "GET" and request.GET.get("list"):
        return render(request, "campus/calendar_events.html", {"title": "Учебные события",
                      "items": m.AcademicEvent.objects.filter(semester__in=allowed).order_by("-date")})
    item = get_object_or_404(m.AcademicEvent, pk=pk, semester__in=allowed) if pk else None
    form = EventForm(request.POST or None, instance=item)
    form.fields["semester"].queryset = allowed
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            event = form.save()
            audit(actor, "calendar.event", event)
        messages.success(request, "Событие сохранено.")
        return redirect("calendar")
    return form_page(request, "Учебное событие", form)


class ReminderForm(forms.ModelForm):
    class Meta:
        model = m.PersonalReminder
        fields = ("title", "starts_at")
        widgets = {"starts_at": forms.DateTimeInput(format=DATETIME_FORMAT, attrs=DATETIME)}


@login_required
def reminder(request, pk=None, delete=False):
    require(m.Role.STUDENT in roles(request.user))
    item = get_object_or_404(m.PersonalReminder, user=request.user, pk=pk) if pk else None
    if delete:
        form = forms.Form(request.POST or None)
        return apply_action(request, form, item.delete, "calendar") or form_page(
            request, "Удалить напоминание", form, introduction=item.title, submit_label="Удалить")
    form = ReminderForm(request.POST or None, instance=item)
    if request.method == "POST" and form.is_valid():
        record = form.save(commit=False)
        record.user = request.user
        record.save()
        messages.success(request, "Напоминание сохранено.")
        return redirect("calendar")
    return form_page(request, "Личное напоминание", form, delete_url=pk)


urlpatterns = [
    path("schedule/", calendar_view, {"only_lessons": True}, name="schedule"),
    path("schedule/new/", lesson_form, name="lesson-new"),
    path("schedule/<int:pk>/", lesson_form, name="lesson-edit"),
    path("schedule/<int:pk>/exceptions/", exception_form, name="lesson-exception"),
    path("calendar/", calendar_view, name="calendar"),
    path("calendar/events/", academic_event, name="calendar-event"),
    path("calendar/events/<int:pk>/", academic_event, name="calendar-event-edit"),
    path("calendar/reminder/", reminder, name="reminder-new"),
    path("calendar/reminder/<int:pk>/", reminder, name="reminder-edit"),
    path("calendar/reminder/<int:pk>/delete/", reminder, {"delete": True}, name="reminder-delete"),
]
