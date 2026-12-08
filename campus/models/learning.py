from pathlib import Path
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from .academic import AcademicWeek, Enrollment, Offering
from .grading import AssessmentSlot, score


def private_path(instance, filename):
    return f"course-files/{uuid4().hex}{Path(filename).suffix.lower()}"


class CourseMaterial(models.Model):
    offering = models.ForeignKey(Offering, models.PROTECT)
    week = models.ForeignKey(AcademicWeek, models.PROTECT, verbose_name="Неделя")
    title = models.CharField("Тема", max_length=140)
    body = models.TextField("Описание", blank=True)
    link = models.URLField("Ссылка", blank=True)
    file = models.FileField("Файл", upload_to=private_path, blank=True)
    file_label = models.CharField(max_length=120, blank=True)
    author = models.ForeignKey("auth.User", models.PROTECT)
    published_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("week__number", "title")

    def __str__(self):
        return self.title

    def clean(self):
        if self.week_id and self.offering_id and self.week.semester_id != self.offering.semester_id:
            raise ValidationError({"week": "Выберите неделю этого потока."})


class Assignment(models.Model):
    class Format(models.TextChoices):
        TEXT = "text", "Текст"
        LINK = "link", "Ссылка"
        FILE = "file", "Файл"

    offering = models.ForeignKey(Offering, models.PROTECT)
    week = models.ForeignKey(AcademicWeek, models.PROTECT, verbose_name="Неделя")
    slot = models.OneToOneField(AssessmentSlot, models.PROTECT, null=True, blank=True, verbose_name="Позиция журнала")
    title = models.CharField("Заголовок", max_length=140)
    category = models.CharField("Категория", max_length=80)
    instructions = models.TextField("Задание")
    format = models.CharField("Формат ответа", max_length=4, choices=Format.choices)
    starts_at = models.DateTimeField("Открытие приёма")
    due_at = models.DateTimeField("Дедлайн")
    maximum = score("Максимум", default=100)
    allow_late = models.BooleanField("Принимать поздние ответы", default=False)
    author = models.ForeignKey("auth.User", models.PROTECT)

    class Meta:
        ordering = ("due_at", "pk")
        constraints = [
            models.CheckConstraint(condition=Q(due_at__gt=F("starts_at")), name="assignment_dates"),
            models.CheckConstraint(condition=Q(maximum__gte=0, maximum__lte=100) & (Q(slot__isnull=True) | Q(maximum__gt=0)),
                                   name="assignment_maximum"),
        ]

    def __str__(self):
        return self.title

    def clean(self):
        if self.offering_id and self.week_id and self.week.semester_id != self.offering.semester_id:
            raise ValidationError({"week": "Выберите неделю этого потока."})
        if self.slot_id and (self.slot.offering_id != self.offering_id or self.slot.week_id != self.week_id):
            raise ValidationError({"slot": "Позиция должна относиться к потоку и неделе задания."})
        if self.maximum is not None and self.slot_id and self.maximum <= 0:
            raise ValidationError({"maximum": "Для переноса оценки максимум должен быть больше нуля."})
        if self.pk and self.submission_set.exists() and Assignment.objects.filter(pk=self.pk).exclude(format=self.format, maximum=self.maximum).exists():
            raise ValidationError("После первой сдачи формат и шкала задания закреплены.")


class Submission(models.Model):
    assignment = models.ForeignKey(Assignment, models.PROTECT)
    enrollment = models.ForeignKey(Enrollment, models.PROTECT)
    version = models.PositiveSmallIntegerField()
    text = models.TextField("Ответ", max_length=8000, blank=True)
    link = models.URLField("Ссылка на работу", blank=True)
    file = models.FileField("Файл", upload_to=private_path, blank=True)
    file_label = models.CharField(max_length=120, blank=True)
    submitted_at = models.DateTimeField(default=timezone.now)
    late = models.BooleanField(default=False)

    class Meta:
        ordering = ("version",)
        constraints = [models.UniqueConstraint(fields=["assignment", "enrollment", "version"], name="submission_version")]

    def clean(self):
        if self.assignment_id:
            if self.enrollment_id and self.enrollment.offering_id != self.assignment.offering_id:
                raise ValidationError("Задание относится к другому потоку.")
            supplied = {name for name in ("text", "link", "file") if getattr(self, name)}
            if supplied != {self.assignment.format}:
                raise ValidationError("Отправьте ответ в формате задания.")


class SubmissionFeedback(models.Model):
    class Transfer(models.TextChoices):
        NONE = "none", "Перенос не запрошен"
        DONE = "done", "Перенесено в журнал"
        BLOCKED = "blocked", "Неделя закрыта или ещё не началась"

    submission = models.ForeignKey(Submission, models.PROTECT, related_name="feedback")
    author = models.ForeignKey("auth.User", models.PROTECT)
    value = score("Балл", null=True, blank=True)
    comment = models.TextField("Комментарий", max_length=2000)
    revision = models.BooleanField("Вернуть на доработку", default=False)
    transfer = models.CharField(max_length=10, choices=Transfer.choices, default=Transfer.NONE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at", "pk")
