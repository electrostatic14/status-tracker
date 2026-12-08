from dataclasses import dataclass
from datetime import datetime, time, timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from . import models as m
from .access import audit, manages, notify, require, roles, visible_offerings


@dataclass(frozen=True)
class Lesson:
    entry: m.ScheduleEntry
    starts: datetime
    ends: datetime
    teaching: m.TeachingAssignment
    location: str
    changed: str = ""


@dataclass(frozen=True)
class Event:
    starts: datetime
    title: str
    kind: str
    label: str
    details: str = ""
    url: str = ""
    offering_id: int | None = None
    ends: datetime | None = None


def lesson_series(entry):
    exceptions = {item.original_date: item for item in entry.exceptions.all()}
    start = entry.starts_at.astimezone(m.ALMATY)
    end = entry.ends_at.astimezone(m.ALMATY)
    last = entry.offering.semester.ends if entry.recurring else start.date()
    while start.date() <= last:
        change = exceptions.get(start.date())
        if not change:
            yield Lesson(entry, start, end, entry.teaching, entry.location)
        elif change.kind != m.ScheduleException.Kind.CANCELLED:
            moved = change.kind == m.ScheduleException.Kind.MOVED
            yield Lesson(entry, change.starts_at if moved else start, change.ends_at if moved else end,
                         change.teaching or entry.teaching, change.location or entry.location, change.get_kind_display())
        start += timedelta(weeks=1)
        end += timedelta(weeks=1)


def schedule_entries():
    return m.ScheduleEntry.objects.select_related("offering__discipline", "offering__semester", "teaching__staff__user").prefetch_related(
        "exceptions__teaching__staff__user")


def check_conflicts(entry):
    if not entry.active:
        return
    people = {}
    for offering, student, group in m.Enrollment.objects.filter(active=True).values_list("offering_id", "student_id", "group_id"):
        students, groups = people.setdefault(offering, (set(), set()))
        students.add(student)
        groups.add(group)
    current = list(lesson_series(entry))
    other_entries = schedule_entries().filter(active=True, offering__semester__starts__lte=entry.offering.semester.ends,
                                              offering__semester__ends__gte=entry.offering.semester.starts).exclude(pk=entry.pk)
    others = [lesson for other in other_entries for lesson in lesson_series(other)]
    students, groups = people.get(entry.offering_id, (set(), set()))
    for index, lesson in enumerate(current):
        for other in [*current[index + 1:], *others]:
            if lesson.starts >= other.ends or other.starts >= lesson.ends:
                continue
            other_students, other_groups = people.get(other.entry.offering_id, (set(), set()))
            conflicts = (lesson.teaching.staff_id == other.teaching.staff_id or
                         bool(students & other_students or groups & other_groups) or
                         (lesson.location and lesson.location.strip().casefold() == other.location.strip().casefold()))
            if conflicts or entry.offering_id == other.entry.offering_id:
                raise ValidationError(f"Конфликт расписания: {timezone.localtime(lesson.starts):%d.%m.%Y %H:%M}. Проверьте аудиторию, преподавателя и контингент.")


def lock_schedule():
    list(m.Department.objects.select_for_update().order_by("pk").values_list("pk", flat=True))


def notify_schedule(entry, text):
    for enrollment in entry.offering.enrollment_set.filter(active=True).select_related("student__user"):
        notify(enrollment.student.user, text, reverse("schedule"))


@transaction.atomic
def save_lesson(actor, entry, fields):
    lock_schedule()
    offering = fields["offering"]
    require(manages(actor, offering))
    record = m.ScheduleEntry.objects.get(pk=entry.pk) if entry else m.ScheduleEntry()
    if entry:
        require(manages(actor, record.offering))
    for key, value in fields.items():
        setattr(record, key, value)
    record.full_clean()
    if entry and record.exceptions.exists() and (entry.starts_at != record.starts_at or entry.recurring != record.recurring
                                                 or entry.offering_id != record.offering_id):
        raise ValidationError("Серия уже содержит исключения. Добавьте перенос отдельного занятия.")
    record.save()
    check_conflicts(record)
    audit(actor, "schedule.save", record)
    notify_schedule(record, f"Обновлено расписание · {record.offering.discipline}")
    return record


@transaction.atomic
def save_exception(actor, entry, **fields):
    lock_schedule()
    require(manages(actor, entry.offering))
    date = fields["original_date"]
    item = entry.exceptions.filter(original_date=date).first() or m.ScheduleException(entry=entry)
    for key, value in fields.items():
        setattr(item, key, value)
    item.full_clean()
    item.save()
    check_conflicts(entry)
    audit(actor, "schedule.exception", item, after={"kind": item.kind, "date": date.isoformat()})
    notify_schedule(entry, f"{item.get_kind_display()} занятия · {entry.offering.discipline}")
    return item


def local_start(date):
    return datetime.combine(date, time.min, m.ALMATY)


def calendar_events(actor, start, stop, include_all=True, offering_id=None):
    offerings = visible_offerings(actor)
    if offering_id:
        offerings = offerings.filter(pk=offering_id)
    entries = schedule_entries().filter(active=True, offering__in=offerings, offering__semester__starts__lt=stop,
                                        offering__semester__ends__gte=start)
    lower, upper = local_start(start), local_start(stop)
    results = []
    for entry in entries:
        for item in lesson_series(entry):
            if lower <= item.starts < upper:
                details = " · ".join(bit for bit in [item.teaching.lesson_type, str(item.teaching.staff), item.location, item.changed] if bit)
                results.append(Event(item.starts, entry.offering.discipline.name, "lesson", "Занятие", details,
                                     entry.online, entry.offering_id, item.ends))
    if not include_all:
        return sorted(results, key=lambda item: item.starts)
    exams = m.ExamSession.objects.filter(offering__in=offerings, starts_at__gte=lower, starts_at__lt=upper).select_related("offering__discipline")
    for item in exams:
        if item.enrollment_id and not (item.enrollment.student.user_id == actor.pk or item.examiner.user_id == actor.pk or manages(actor, item.offering)):
            continue
        results.append(Event(item.starts_at, item.offering.discipline.name, "exam", item.get_kind_display(), item.location,
                             reverse("exams"), item.offering_id))
    assignments = m.Assignment.objects.filter(offering__in=offerings, due_at__gte=lower, due_at__lt=upper).select_related(
        "offering__discipline", "offering__semester")
    from .learning import enrolled, material_access
    for item in assignments:
        if material_access(actor, item.offering) or enrolled(actor, item.offering):
            results.append(Event(item.due_at, item.title, "deadline", "Дедлайн", item.offering.discipline.name,
                                 reverse("assignment", args=[item.pk]), item.offering_id))
    if not offering_id:
        reminders = m.PersonalReminder.objects.filter(user=actor, starts_at__gte=lower, starts_at__lt=upper)
        results.extend(Event(item.starts_at, item.title, "reminder", "Напоминание",
                             url=reverse("reminder-edit", args=[item.pk])) for item in reminders)
        semesters = m.Semester.objects.filter(offering__in=offerings).distinct()
        for semester in semesters:
            for date, title in [(semester.starts, "Начало семестра"), (semester.ends, "Конец семестра")]:
                if start <= date < stop:
                    results.append(Event(local_start(date), title, "academic", "Семестр", semester.name))
        weeks = m.AcademicWeek.objects.filter(semester__in=semesters).select_related("semester")
        for week in weeks:
            if start <= week.starts < stop:
                results.append(Event(local_start(week.starts), f"Начало недели {week.number}", "academic", "Учебная неделя", week.semester.name))
            if start <= week.ends < stop and week.number in (week.semester.rk1_end, week.semester.weeks_count):
                title = "Окончание РК1" if week.number == week.semester.rk1_end else "Окончание РК2"
                results.append(Event(local_start(week.ends), title, "academic", "Рубежный контроль", week.semester.name))
        for item in m.AcademicEvent.objects.filter(semester__in=semesters, date__gte=start, date__lt=stop):
            results.append(Event(local_start(item.date), item.title, "academic", "Учебное событие", item.note))
    return sorted(results, key=lambda item: item.starts)
