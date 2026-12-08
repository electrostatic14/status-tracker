from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q

from .academic import AcademicWeek, Enrollment, Offering

SCORE_VALIDATORS = [MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))]


def score(label, **options):
    return models.DecimalField(label, max_digits=5, decimal_places=2, validators=SCORE_VALIDATORS, **options)


class AssessmentScheme(models.Model):
    offering = models.OneToOneField(Offering, models.PROTECT, verbose_name="Поток")
    multiple = models.BooleanField("Несколько отметок в неделю", default=False)
    control_weight = score("Вес отдельного РК, %", default=0)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(control_weight__gte=0, control_weight__lte=100), name="scheme_weight_range")]


class AssessmentCategory(models.Model):
    scheme = models.ForeignKey(AssessmentScheme, models.PROTECT, related_name="categories")
    name = models.CharField("Категория", max_length=80)
    weight = score("Вес, %")
    active = models.BooleanField("Действует", default=True)

    class Meta:
        ordering = ("pk",)
        constraints = [
            models.UniqueConstraint(fields=["scheme", "name"], name="category_name"),
            models.CheckConstraint(condition=Q(weight__gte=0, weight__lte=100), name="category_weight_range"),
        ]

    def __str__(self):
        return self.name


class AssessmentSlot(models.Model):
    class Kind(models.TextChoices):
        CURRENT = "current", "Текущая оценка"
        CONTROL = "control", "Отдельная работа РК"

    offering = models.ForeignKey(Offering, models.PROTECT, verbose_name="Поток")
    week = models.ForeignKey(AcademicWeek, models.PROTECT, verbose_name="Неделя")
    category = models.ForeignKey(AssessmentCategory, models.PROTECT, null=True, blank=True, verbose_name="Категория")
    title = models.CharField("Название работы", max_length=120)
    position = models.PositiveSmallIntegerField(default=1)
    kind = models.CharField("Вид позиции", max_length=8, choices=Kind.choices, default=Kind.CURRENT)

    class Meta:
        ordering = ("week__number", "category_id", "position")
        constraints = [
            models.UniqueConstraint(fields=["offering", "week", "category", "position"], name="slot_position_unique"),
            models.UniqueConstraint(fields=["offering", "week"], condition=Q(kind="control"), name="slot_control_week_unique"),
            models.CheckConstraint(condition=(Q(kind="current", category__isnull=False) | Q(kind="control", category__isnull=True)), name="slot_kind_category"),
        ]

    def __str__(self):
        return f"Неделя {self.week.number} · {self.title}"

    def clean(self):
        if self.week_id and self.offering_id and self.week.semester_id != self.offering.semester_id:
            raise ValidationError({"week": "Выберите неделю семестра потока."})
        if self.kind == self.Kind.CURRENT and not self.category_id:
            raise ValidationError({"category": "Укажите категорию текущего контроля."})
        if self.category_id and (self.category.scheme.offering_id != self.offering_id or not self.category.active):
            raise ValidationError({"category": "Укажите активную категорию схемы потока."})
        if self.kind == self.Kind.CONTROL and self.category_id:
            raise ValidationError({"category": "Отдельная работа РК не относится к категории."})


class MarkStatus(models.TextChoices):
    SCORE = "score", "Балл"
    ABSENT = "absent", "н.я"
    EXEMPT = "exempt", "н.п"


class GradeMark(models.Model):
    enrollment = models.ForeignKey(Enrollment, models.PROTECT, related_name="marks")
    slot = models.ForeignKey(AssessmentSlot, models.PROTECT)
    status = models.CharField("Отметка", max_length=8, choices=MarkStatus.choices)
    value = score("Балл", null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["enrollment", "slot"], name="mark_position_unique"),
            models.CheckConstraint(condition=(Q(status="score", value__isnull=False, value__gte=0, value__lte=100)
                                               | Q(status__in=["absent", "exempt"], value__isnull=True)), name="mark_value_status"),
        ]

    def clean(self):
        if (self.status == MarkStatus.SCORE) != (self.value is not None):
            raise ValidationError({"value": "Числовое значение допустимо только для отметки «Балл»."})
        if self.enrollment_id and self.slot_id and self.enrollment.offering_id != self.slot.offering_id:
            raise ValidationError("Позиция и студент должны относиться к одному потоку.")

    @property
    def display(self):
        return self.value if self.status == MarkStatus.SCORE else self.get_status_display()


class PeriodResult(models.Model):
    enrollment = models.ForeignKey(Enrollment, models.PROTECT, related_name="period_results")
    period = models.PositiveSmallIntegerField(choices=[(1, "РК1"), (2, "РК2")])
    value = score("Утверждённый балл", null=True)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT)
    approved_at = models.DateTimeField()
    invalidated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["enrollment", "period"], name="result_period_unique")]


class UnlockRequest(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "На рассмотрении"
        APPROVED = "approved", "Одобрена"
        REJECTED = "rejected", "Отклонена"

    offering = models.ForeignKey(Offering, models.PROTECT)
    week = models.ForeignKey(AcademicWeek, models.PROTECT)
    teacher = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, related_name="journal_requests")
    enrollments = models.ManyToManyField(Enrollment, verbose_name="Студенты")
    reason = models.CharField("Причина", max_length=300)
    created_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.PENDING)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, related_name="+")
    decided_at = models.DateTimeField(null=True)
    comment = models.CharField("Комментарий", max_length=300, blank=True)

    class Meta:
        ordering = ("-created_at",)


class UnlockGrant(models.Model):
    request = models.ForeignKey(UnlockRequest, models.PROTECT, related_name="grants")
    enrollment = models.ForeignKey(Enrollment, models.PROTECT)
    teacher = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, related_name="+", verbose_name="Преподаватель")
    expires_at = models.DateTimeField("Действует до")
    revoked_at = models.DateTimeField(null=True)
    revoked_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["request", "enrollment"], name="unlock_student_unique")]
