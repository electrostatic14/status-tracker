from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q

from .academic import ALMATY, Offering, Semester, TeachingAssignment


class ScheduleEntry(models.Model):
    offering = models.ForeignKey(Offering, models.PROTECT, verbose_name="Поток")
    teaching = models.ForeignKey(TeachingAssignment, models.PROTECT, verbose_name="Назначение преподавателя")
    starts_at = models.DateTimeField("Начало")
    ends_at = models.DateTimeField("Окончание")
    location = models.CharField("Аудитория / корпус", max_length=100, blank=True)
    online = models.URLField("Онлайн-ссылка", blank=True)
    recurring = models.BooleanField("Еженедельно до конца семестра", default=False)
    active = models.BooleanField("Действует", default=True)

    class Meta:
        ordering = ("starts_at",)
        constraints = [models.CheckConstraint(condition=Q(ends_at__gt=F("starts_at")), name="lesson_times")]

    def clean(self):
        if self.offering_id and self.teaching_id and self.teaching.offering_id != self.offering_id:
            raise ValidationError({"teaching": "Выберите назначение на этот поток."})
        if not self.location and not self.online:
            raise ValidationError("Укажите аудиторию или онлайн-ссылку.")
        if self.starts_at and self.ends_at and self.offering_id:
            start = self.starts_at.astimezone(ALMATY).date()
            end = self.ends_at.astimezone(ALMATY).date()
            if start != end or not self.offering.semester.starts <= start <= self.offering.semester.ends:
                raise ValidationError("Занятие должно занимать один день внутри семестра.")

    def __str__(self):
        return f"{self.offering} · {self.starts_at.astimezone(ALMATY):%d.%m %H:%M}"


class ScheduleException(models.Model):
    class Kind(models.TextChoices):
        CANCELLED = "cancelled", "Отмена"
        MOVED = "moved", "Перенос"
        REPLACED = "replaced", "Замена преподавателя"

    entry = models.ForeignKey(ScheduleEntry, models.PROTECT, related_name="exceptions")
    original_date = models.DateField("Дата занятия")
    kind = models.CharField("Изменение", max_length=9, choices=Kind.choices)
    starts_at = models.DateTimeField("Новое начало", null=True, blank=True)
    ends_at = models.DateTimeField("Новое окончание", null=True, blank=True)
    location = models.CharField("Новая аудитория", max_length=100, blank=True)
    teaching = models.ForeignKey(TeachingAssignment, models.PROTECT, null=True, blank=True, verbose_name="Преподаватель на замену")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["entry", "original_date"], name="schedule_exception_date")]

    def clean(self):
        if not self.entry_id or not self.original_date:
            return
        start = self.entry.starts_at.astimezone(ALMATY).date()
        last = self.entry.offering.semester.ends if self.entry.recurring else start
        if not start <= self.original_date <= last or (self.original_date - start).days % 7:
            raise ValidationError({"original_date": "На эту дату нет занятия из выбранной серии."})
        if self.teaching_id and self.teaching.offering_id != self.entry.offering_id:
            raise ValidationError({"teaching": "Замену можно выбрать из назначений потока."})
        if self.kind == self.Kind.MOVED:
            if not self.starts_at or not self.ends_at or self.starts_at >= self.ends_at:
                raise ValidationError("Укажите начало и окончание перенесённого занятия.")
            start, end = [value.astimezone(ALMATY).date() for value in (self.starts_at, self.ends_at)]
            if start != end or not self.entry.offering.semester.starts <= start <= self.entry.offering.semester.ends:
                raise ValidationError("Перенесённое занятие должно занимать один день внутри семестра.")
        if self.kind == self.Kind.REPLACED and not self.teaching_id:
            raise ValidationError({"teaching": "Выберите назначение преподавателя на замену."})


class AcademicEvent(models.Model):
    semester = models.ForeignKey(Semester, models.PROTECT, verbose_name="Семестр")
    title = models.CharField("Название", max_length=140)
    date = models.DateField("Дата")
    note = models.CharField("Описание", max_length=240, blank=True)

    def clean(self):
        if self.semester_id and self.date and not self.semester.starts <= self.date <= self.semester.ends:
            raise ValidationError({"date": "Дата должна находиться внутри семестра."})

    def __str__(self):
        return self.title


class PersonalReminder(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, models.CASCADE)
    title = models.CharField("Напоминание", max_length=140)
    starts_at = models.DateTimeField("Дата и время")
