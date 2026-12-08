from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import F, Q

ALMATY = ZoneInfo("Asia/Almaty")


class Named(models.Model):
    name = models.CharField("Название", max_length=140)

    class Meta:
        abstract = True
        ordering = ("name", "pk")

    def __str__(self):
        return self.name


class Department(Named):
    code = models.CharField("Код", max_length=24, unique=True)
    active = models.BooleanField("Действует", default=True)


class Program(Named):
    department = models.ForeignKey(Department, models.PROTECT, verbose_name="Кафедра")
    code = models.CharField("Код", max_length=30)
    active = models.BooleanField("Действует", default=True)

    class Meta(Named.Meta):
        constraints = [models.UniqueConstraint(fields=["department", "code"], name="program_code_department")]


class AcademicYear(Named):
    name = models.CharField("Учебный год", max_length=24, unique=True)


class Semester(Named):
    department = models.ForeignKey(Department, models.PROTECT, verbose_name="Кафедра")
    year = models.ForeignKey(AcademicYear, models.PROTECT, verbose_name="Учебный год")
    number = models.PositiveSmallIntegerField("Номер", validators=[MinValueValidator(1)])
    starts = models.DateField("Начало")
    ends = models.DateField("Конец")
    weeks_count = models.PositiveSmallIntegerField("Учебных недель", validators=[MinValueValidator(2)])
    rk1_end = models.PositiveSmallIntegerField("Последняя неделя РК1", validators=[MinValueValidator(1)])

    class Meta(Named.Meta):
        constraints = [
            models.UniqueConstraint(fields=["department", "year", "number"], name="semester_number"),
            models.CheckConstraint(condition=Q(ends__gte=F("starts"), rk1_end__lt=F("weeks_count")), name="semester_bounds"),
        ]

    def clean(self):
        if self.rk1_end and self.weeks_count and self.rk1_end >= self.weeks_count:
            raise ValidationError({"rk1_end": "Оставьте минимум одну неделю для РК2."})
        if self.pk:
            weeks = self.academicweek_set.all()
            if self.starts and self.ends and weeks.exclude(starts__gte=self.starts, ends__lte=self.ends).exists():
                raise ValidationError("Даты должны включать существующие учебные недели.")
            if self.weeks_count and weeks.filter(number__gt=self.weeks_count).exists():
                raise ValidationError("В семестре уже есть неделя с большим номером.")
            if self.offering_set.filter(enrollment__marks__isnull=False).exists():
                previous = Semester.objects.get(pk=self.pk)
                if (self.rk1_end, self.weeks_count) != (previous.rk1_end, previous.weeks_count):
                    raise ValidationError("Границы РК закреплены после выставления оценок.")


class AcademicWeek(models.Model):
    semester = models.ForeignKey(Semester, models.PROTECT, verbose_name="Семестр")
    number = models.PositiveSmallIntegerField("Номер", validators=[MinValueValidator(1)])
    starts = models.DateField("Начало")
    ends = models.DateField("Конец")

    class Meta:
        ordering = ("number",)
        constraints = [
            models.UniqueConstraint(fields=["semester", "number"], name="week_number"),
            models.CheckConstraint(condition=Q(ends__gte=F("starts")), name="week_bounds"),
        ]

    def __str__(self):
        return f"{self.semester} · неделя {self.number}"

    def clean(self):
        if not (self.semester_id and self.starts and self.ends):
            return
        if not self.semester.starts <= self.starts <= self.ends <= self.semester.ends:
            raise ValidationError("Неделя должна полностью находиться в семестре.")
        if self.number and self.number > self.semester.weeks_count:
            raise ValidationError({"number": "Номер превышает число учебных недель."})
        if AcademicWeek.objects.filter(semester=self.semester, starts__lte=self.ends, ends__gte=self.starts).exclude(pk=self.pk).exists():
            raise ValidationError("Даты пересекаются с другой учебной неделей.")
        if self.pk and self.assessmentslot_set.filter(grademark__isnull=False).exists():
            previous = AcademicWeek.objects.get(pk=self.pk)
            if (self.number, self.starts, self.ends) != (previous.number, previous.starts, previous.ends):
                raise ValidationError("Неделя закреплена после выставления оценок.")

    @property
    def closes_at(self):
        monday = self.ends - timedelta(days=self.ends.weekday())
        return datetime.combine(monday + timedelta(days=10), time.min, ALMATY)

    @property
    def period(self):
        return 1 if self.number <= self.semester.rk1_end else 2


class Discipline(Named):
    department = models.ForeignKey(Department, models.PROTECT, verbose_name="Кафедра")
    code = models.CharField("Код", max_length=24)
    credits = models.PositiveSmallIntegerField("Кредиты", validators=[MinValueValidator(1)])
    description = models.TextField("Описание", blank=True)
    syllabus = models.TextField("Силлабус", blank=True)
    active = models.BooleanField("Действует", default=True)

    class Meta(Named.Meta):
        constraints = [models.UniqueConstraint(fields=["department", "code"], name="discipline_code_department")]


class StudyPlan(models.Model):
    program = models.ForeignKey(Program, models.PROTECT, verbose_name="Программа")
    discipline = models.ForeignKey(Discipline, models.PROTECT, verbose_name="Дисциплина")
    term = models.PositiveSmallIntegerField("Семестр по плану", validators=[MinValueValidator(1)])

    class Meta:
        constraints = [models.UniqueConstraint(fields=["program", "discipline", "term"], name="plan_discipline_term")]

    def clean(self):
        if self.program_id and self.discipline_id and self.program.department_id != self.discipline.department_id:
            raise ValidationError("Программа и дисциплина должны относиться к одной кафедре.")

    def __str__(self):
        return f"{self.program} · {self.discipline} · {self.term}"


class AcademicGroup(Named):
    program = models.ForeignKey(Program, models.PROTECT, verbose_name="Программа")
    active = models.BooleanField("Действует", default=True)

    class Meta(Named.Meta):
        constraints = [models.UniqueConstraint(fields=["program", "name"], name="group_name_program")]


class StudentProfile(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, models.PROTECT, verbose_name="Пользователь")
    department = models.ForeignKey(Department, models.PROTECT, verbose_name="Кафедра")
    code = models.CharField("Учебный номер", max_length=24, unique=True)
    active = models.BooleanField("Обучается", default=True)

    def __str__(self):
        return self.user.get_full_name() or self.user.username


class StaffProfile(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, models.PROTECT, verbose_name="Пользователь")
    department = models.ForeignKey(Department, models.PROTECT, verbose_name="Кафедра")
    position = models.CharField("Должность", max_length=100, blank=True)

    def __str__(self):
        return self.user.get_full_name() or self.user.username


class GroupMembership(models.Model):
    student = models.ForeignKey(StudentProfile, models.PROTECT, verbose_name="Студент")
    group = models.ForeignKey(AcademicGroup, models.PROTECT, verbose_name="Группа")
    starts = models.DateField("Начало")
    ends = models.DateField("Конец", null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["student"], condition=Q(ends__isnull=True), name="membership_current"),
            models.CheckConstraint(condition=Q(ends__isnull=True) | Q(ends__gte=F("starts")), name="membership_bounds"),
        ]

    def clean(self):
        if self.student_id and self.group_id and self.starts:
            if self.student.department_id != self.group.program.department_id:
                raise ValidationError("Группа и студент должны относиться к одной кафедре.")
            overlapping = GroupMembership.objects.filter(student=self.student).exclude(pk=self.pk)
            if self.ends:
                overlapping = overlapping.filter(starts__lte=self.ends)
            if overlapping.filter(Q(ends__isnull=True) | Q(ends__gte=self.starts)).exists():
                raise ValidationError("Периоды принадлежности к группам пересекаются.")
            if self.pk and GroupMembership.objects.filter(pk=self.pk).exclude(student=self.student, group=self.group, starts=self.starts).exists():
                raise ValidationError("Для перевода завершите действующий период и добавьте новый.")

    def __str__(self):
        return f"{self.student} · {self.group}"


class Role(models.TextChoices):
    STUDENT = "student", "Студент"
    TEACHER = "teacher", "Преподаватель"
    EXAMINER = "examiner", "Экзаменатор"
    DEPARTMENT = "department", "Кафедра"
    DEAN = "dean", "Деканат"
    DIRECTOR = "director", "Директор"
    TECH = "tech", "Технический администратор"


class RoleAssignment(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, verbose_name="Пользователь")
    role = models.CharField("Роль", max_length=16, choices=Role.choices)
    department = models.ForeignKey(Department, models.PROTECT, null=True, blank=True, verbose_name="Кафедра")
    group = models.ForeignKey(AcademicGroup, models.PROTECT, null=True, blank=True, verbose_name="Группа")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "role"], condition=Q(department__isnull=True, group__isnull=True), name="role_global_unique"),
            models.UniqueConstraint(fields=["user", "role", "department"], condition=Q(department__isnull=False, group__isnull=True), name="role_department_unique"),
            models.UniqueConstraint(fields=["user", "role", "group"], condition=Q(group__isnull=False, department__isnull=True), name="role_group_unique"),
            models.CheckConstraint(condition=(
                Q(role="department", department__isnull=False, group__isnull=True)
                | Q(role="dean", department__isnull=True, group__isnull=False)
                | Q(role__in=["student", "teacher", "examiner", "director", "tech"], department__isnull=True, group__isnull=True)
            ), name="role_scope"),
        ]

    def clean(self):
        if self.role == Role.DEPARTMENT and not self.department_id:
            raise ValidationError({"department": "Укажите кафедру."})
        if self.role == Role.DEAN and not self.group_id:
            raise ValidationError({"group": "Укажите группу."})

    def __str__(self):
        return f"{self.user} · {self.get_role_display()}"


class Preference(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, models.CASCADE)
    theme = models.CharField("Тема", max_length=8, choices=[("light", "Светлая"), ("dark", "Тёмная")], default="light")
    language = models.CharField("Язык", max_length=2, choices=settings.LANGUAGES, default="ru")
    auto_exam = models.BooleanField("Получить автомат при наличии возможности", default=False)


class Offering(models.Model):
    semester = models.ForeignKey(Semester, models.PROTECT, verbose_name="Семестр")
    discipline = models.ForeignKey(Discipline, models.PROTECT, verbose_name="Дисциплина")
    code = models.CharField("Код потока", max_length=40)
    active = models.BooleanField("Действует", default=True)

    class Meta:
        ordering = ("discipline__name", "code")
        constraints = [models.UniqueConstraint(fields=["semester", "code"], name="offering_code_semester")]

    def clean(self):
        if self.semester_id and self.discipline_id and self.semester.department_id != self.discipline.department_id:
            raise ValidationError("Семестр и дисциплина должны относиться к одной кафедре.")
        if self.pk and Offering.objects.filter(pk=self.pk).exclude(semester=self.semester, discipline=self.discipline).exists():
            if self.enrollment_set.exists() or self.teachingassignment_set.exists():
                raise ValidationError("Семестр и дисциплина закреплены за действующим потоком.")

    def __str__(self):
        return f"{self.discipline} · {self.code}"


class Enrollment(models.Model):
    offering = models.ForeignKey(Offering, models.PROTECT, verbose_name="Поток")
    student = models.ForeignKey(StudentProfile, models.PROTECT, verbose_name="Студент")
    group = models.ForeignKey(AcademicGroup, models.PROTECT, verbose_name="Академическая группа")
    previous = models.OneToOneField("self", models.PROTECT, null=True, blank=True, verbose_name="Предыдущий цикл F")
    active = models.BooleanField("Действует", default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["offering", "student"], name="enrollment_student_offering")]

    def clean(self):
        if self.student_id and self.group_id and self.offering_id:
            date = self.offering.semester.starts
            if not GroupMembership.objects.filter(student=self.student, group=self.group, starts__lte=date).filter(Q(ends__gte=date) | Q(ends__isnull=True)).exists():
                raise ValidationError({"group": "На начало семестра студент не состоит в этой группе."})
        if self.pk and Enrollment.objects.filter(pk=self.pk).exclude(
            offering=self.offering, student=self.student, group=self.group, previous=self.previous,
        ).exists():
            raise ValidationError("Измените активность записи или создайте новое зачисление.")
        if self.previous_id and self.offering_id:
            if (self.previous_id == self.pk or self.previous.student_id != self.student_id
                or self.previous.offering.discipline_id != self.offering.discipline_id
                or self.previous.offering.semester.ends >= self.offering.semester.starts):
                raise ValidationError({"previous": "Выберите предыдущий цикл этого студента по той же дисциплине."})
            attempt = self.previous.examattempt_set.filter(cancelled_at__isnull=True, approved_at__isnull=False).last()
            from campus.exam_service import official_rating

            decision = getattr(self.previous, "nonadmissionrecord", None)
            rating = official_rating(self.previous)
            exam_f = attempt and attempt.outcome == "f" and not attempt.needs_recalculation
            academic_f = decision and decision.repeat_course and rating is not None and rating < 50 and rating == decision.rating
            if not (exam_f or academic_f):
                raise ValidationError({"previous": "В предыдущем цикле нужно утверждённое решение о повторном изучении."})

    def __str__(self):
        return f"{self.student} · {self.offering.code}"


class TeachingAssignment(models.Model):
    offering = models.ForeignKey(Offering, models.PROTECT, verbose_name="Поток")
    staff = models.ForeignKey(StaffProfile, models.PROTECT, verbose_name="Преподаватель")
    lesson_type = models.CharField("Вид работы", max_length=70)
    active = models.BooleanField("Действует", default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["offering", "staff", "lesson_type"], name="teaching_scope_unique")]

    def clean(self):
        if self.staff_id and not RoleAssignment.objects.filter(user=self.staff.user, role=Role.TEACHER).exists():
            raise ValidationError({"staff": "Пользователю нужна роль преподавателя."})

    def __str__(self):
        return f"{self.staff} · {self.offering.code} · {self.lesson_type}"


class AuditEvent(models.Model):
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True)
    action = models.CharField(max_length=80)
    target = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)
    before = models.JSONField(default=dict, blank=True)
    after = models.JSONField(default=dict, blank=True)
    reason = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ("-created_at", "-pk")


class Notification(models.Model):
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, models.CASCADE)
    text = models.CharField(max_length=220)
    url = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at", "-pk")
