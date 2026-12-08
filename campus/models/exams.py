from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from .academic import Enrollment, Offering, Role, RoleAssignment, StaffProfile
from .grading import score


class ExamSession(models.Model):
    class Kind(models.TextChoices):
        REGULAR = "regular", "Основной экзамен"
        RETAKE = "retake", "Пересдача FX"
        DEFERRED = "deferred", "После неявки"

    offering = models.ForeignKey(Offering, models.PROTECT, verbose_name="Поток")
    examiner = models.ForeignKey(StaffProfile, models.PROTECT, verbose_name="Экзаменатор")
    starts_at = models.DateTimeField("Дата и время")
    location = models.CharField("Аудитория", max_length=100, blank=True)
    kind = models.CharField(max_length=8, choices=Kind.choices, default=Kind.REGULAR)
    enrollment = models.ForeignKey(Enrollment, models.PROTECT, null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("starts_at", "pk")
        constraints = [
            models.UniqueConstraint(fields=["offering"], condition=Q(kind="regular"), name="one_regular_exam"),
            models.CheckConstraint(condition=(Q(kind="regular", enrollment__isnull=True)
                                               | Q(kind__in=["retake", "deferred"], enrollment__isnull=False)), name="exam_session_scope"),
            models.UniqueConstraint(fields=["offering", "enrollment"], condition=Q(closed_at__isnull=True, enrollment__isnull=False),
                                    name="one_pending_individual_exam"),
        ]

    def clean(self):
        if self.examiner_id and not RoleAssignment.objects.filter(user=self.examiner.user, role=Role.EXAMINER).exists():
            raise ValidationError({"examiner": "У пользователя должна быть роль экзаменатора."})
        if self.enrollment_id and self.enrollment.offering_id != self.offering_id:
            raise ValidationError("Зачисление должно относиться к ведомости потока.")

    def __str__(self):
        return f"{self.offering} · {self.get_kind_display()}"


class AutoPreference(models.Model):
    class Choice(models.TextChoices):
        DEFAULT = "default", "По общей настройке"
        ACCEPT = "accept", "Согласен на автомат"
        DECLINE = "decline", "Буду сдавать экзамен"

    enrollment = models.OneToOneField(Enrollment, models.PROTECT)
    choice = models.CharField("Предпочтение", max_length=8, choices=Choice.choices, default=Choice.DEFAULT)


class ConsentHistory(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT)
    enrollment = models.ForeignKey(Enrollment, models.PROTECT, null=True)
    before = models.CharField(max_length=8)
    after = models.CharField(max_length=8)
    changed_at = models.DateTimeField(auto_now_add=True)


class ExamAttempt(models.Model):
    class Kind(models.TextChoices):
        SCORE = "score", "Фактический экзамен"
        AUTO = "auto", "Автомат"
        ABSENCE = "absence", "Неявка"

    class Outcome(models.TextChoices):
        PASS = "passed", "Сдано"
        FX = "fx", "FX · пересдача"
        F = "f", "F · повторное изучение"

    session = models.ForeignKey(ExamSession, models.PROTECT)
    enrollment = models.ForeignKey(Enrollment, models.PROTECT)
    number = models.PositiveSmallIntegerField()
    kind = models.CharField(max_length=8, choices=Kind.choices)
    rating = score("Рейтинг допуска")
    exam_score = score("Экзамен", null=True, blank=True)
    final = score("Итог", null=True, blank=True)
    outcome = models.CharField(max_length=8, choices=Outcome.choices, blank=True)
    consent_snapshot = models.JSONField(default=dict, blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    needs_recalculation = models.BooleanField(default=False)

    class Meta:
        ordering = ("number", "pk")
        constraints = [
            models.UniqueConstraint(fields=["enrollment", "number"], name="exam_attempt_number"),
            models.UniqueConstraint(fields=["enrollment", "session"], condition=Q(cancelled_at__isnull=True), name="exam_attempt_current"),
            models.CheckConstraint(condition=(Q(kind="absence", exam_score__isnull=True, final__isnull=True, outcome="")
                | Q(kind__in=["score", "auto"], exam_score__isnull=False, exam_score__gte=0,
                    exam_score__lte=100, final__isnull=False, final__gte=0, final__lte=100, outcome__in=["passed", "fx", "f"])),
                name="exam_attempt_value"),
        ]


class AutoCancellation(models.Model):
    attempt = models.OneToOneField(ExamAttempt, models.PROTECT)
    reason = models.CharField("Причина отмены", max_length=300)
    created_at = models.DateTimeField(auto_now_add=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True)
    decision = models.BooleanField(null=True)
    comment = models.CharField("Комментарий", max_length=300, blank=True)


class AbsenceCase(models.Model):
    attempt = models.OneToOneField(ExamAttempt, models.PROTECT)
    explanation = models.TextField("Объяснение", max_length=1500, blank=True)
    explained_at = models.DateTimeField(null=True)


class AcademicDecision(models.Model):
    class Kind(models.TextChoices):
        RESCHEDULE = "reschedule", "Другая дата экзамена"
        INDIVIDUAL = "individual", "Индивидуальный срок"
        REFUSED = "refused", "Отказ / иное решение"
        EXPULSION = "expulsion", "Предложить отчисление"

    case = models.OneToOneField(AbsenceCase, models.PROTECT)
    kind = models.CharField("Решение", choices=Kind.choices, max_length=10)
    reason = models.CharField("Основание", max_length=300)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    registered_at = models.DateTimeField(null=True)
    registration_reason = models.CharField("Основание регистрации", max_length=300, blank=True)


class DecisionApproval(models.Model):
    decision = models.OneToOneField(AcademicDecision, models.PROTECT)
    director = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT)
    approved = models.BooleanField("Согласовать")
    comment = models.CharField("Комментарий", max_length=300)
    created_at = models.DateTimeField(auto_now_add=True)


class NonAdmissionRecord(models.Model):
    enrollment = models.OneToOneField(Enrollment, models.PROTECT)
    note = models.CharField("Дальнейшие действия", max_length=300)
    rating = score("Подтверждённый РД", null=True, blank=True)
    repeat_course = models.BooleanField("Назначить повторное изучение (F)", default=False)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
