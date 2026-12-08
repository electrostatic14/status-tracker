import os
from datetime import datetime, time, timedelta
from decimal import Decimal
from secrets import token_urlsafe

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from campus import exam_service, grading, models as m
from campus.access import notify

ACCOUNTS = {
    "student": ("Алия", "Садыкова", m.Role.STUDENT),
    "student2": ("Данияр", "Омаров", m.Role.STUDENT),
    "student3": ("Мира", "Есенова", m.Role.STUDENT),
    "student4": ("Тимур", "Аскаров", m.Role.STUDENT),
    "teacher": ("Айгуль", "Касенова", m.Role.TEACHER),
    "examiner": ("Арман", "Ильясов", m.Role.EXAMINER),
    "department": ("Жанна", "Серикова", m.Role.DEPARTMENT),
    "dean": ("Марат", "Беков", m.Role.DEAN),
    "director": ("Дина", "Рахимова", m.Role.DIRECTOR),
    "tech": ("Ренат", "Мусин", m.Role.TECH),
}


def create(model, **fields):
    item = model(**fields)
    item.full_clean()
    item.save()
    return item


def at(day, hour=0, minute=0):
    return datetime.combine(day, time(hour, minute), m.ALMATY)


def decimal(value):
    return Decimal(str(value))


class Command(BaseCommand):
    help = "Создать вымышленные локальные данные. Уже созданные записи не изменяются."

    def add_arguments(self, parser):
        password = parser.add_mutually_exclusive_group()
        password.add_argument("--password-file", help="Записать сгенерированный пароль в новый локальный файл с правами 0600.")
        password.add_argument("--use-environment-password", action="store_true",
                              help="Использовать EDUFLOW_SHOWCASE_PASSWORD без вывода пароля.")

    def handle(self, *args, **options):
        if not settings.CAMPUS_DEMO_MODE:
            raise CommandError("Для демонстрационных данных явно включите EDUFLOW_DEMO_MODE=1.")
        user_model = get_user_model()
        names = [f"demo_{name}" for name in ACCOUNTS]
        path = options.get("password_file")
        handle = None
        if path and os.path.exists(path):
            raise CommandError("Файл пароля уже существует. Пропустите --password-file при повторном запуске.")
        with transaction.atomic():
            if m.AuditEvent.objects.filter(action="demo.seeded", target="demo:v1").exists():
                self.stdout.write("Демонстрационные данные уже созданы.")
                return
            if user_model.objects.filter(username__in=names).exists() or m.Department.objects.filter(code__in=["DEMO-IT", "DEMO-EE"]).exists():
                raise CommandError("Обнаружены зарезервированные демонстрационные идентификаторы. Используйте отдельную БД.")
            student_password = None
            if options["use_environment_password"]:
                password = os.environ.get("EDUFLOW_SHOWCASE_PASSWORD", "")
                if len(password) < 16:
                    raise CommandError("Задайте случайный EDUFLOW_SHOWCASE_PASSWORD длиной от 16 символов.")
                student_password = os.environ.get("EDUFLOW_SHOWCASE_STUDENT_PASSWORD")
                if not student_password or len(student_password) < 16 or student_password == password:
                    raise CommandError("Задайте отдельный EDUFLOW_SHOWCASE_STUDENT_PASSWORD длиной от 16 символов.")
                if m.Offering.objects.exists():
                    raise CommandError("Для показа используйте отдельную базу без учебных данных.")
            else:
                password = token_urlsafe(12)
            self.seed(password, student_password=student_password)
            m.AuditEvent.objects.create(action="demo.seeded", target="demo:v1")
            if path:
                handle = os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w")
                with handle:
                    handle.write(password + "\n")
        self.stdout.write(self.style.SUCCESS("Демонстрационные данные созданы."))
        self.stdout.write("Роли: " + ", ".join(names))
        if handle:
            self.stdout.write(f"Локальный пароль сохранён в {path}.")
        elif not options["use_environment_password"]:
            self.stdout.write(f"Пароль локальной демонстрации: {password}")

    def seed(self, password, student_password=None):
        today = timezone.localdate()
        monday = today - timedelta(days=today.weekday())
        first = monday - timedelta(weeks=11)
        it = create(m.Department, name="Цифровые системы", code="DEMO-IT")
        energy = create(m.Department, name="Энергетические технологии", code="DEMO-EE")
        program = create(m.Program, department=it, code="DEMO-IS", name="Информационная безопасность")
        reserve = create(m.Program, department=energy, code="DEMO-POWER", name="Электроэнергетика")
        main_group = create(m.AcademicGroup, program=program, name="СИБ-26")
        other_group = create(m.AcademicGroup, program=program, name="СИБ-26Б")
        create(m.AcademicGroup, program=reserve, name="ЭН-26")
        year = create(m.AcademicYear, name=f"{first.year if first.month >= 8 else first.year - 1}/{first.year + 1 if first.month >= 8 else first.year}")
        semester = create(m.Semester, department=it, year=year, name="Текущий семестр",
                          starts=first, ends=first + timedelta(days=104), number=1, weeks_count=15, rk1_end=7)
        create(m.Semester, department=energy, year=year, name="Текущий семестр · Энергетика", starts=first,
               ends=semester.ends, number=1, weeks_count=15, rk1_end=7)
        weeks = {number: create(m.AcademicWeek, semester=semester, number=number,
                               starts=first + timedelta(weeks=number - 1), ends=first + timedelta(weeks=number - 1, days=6))
                 for number in range(1, 16)}
        user_model = get_user_model()
        users = {key: user_model.objects.create_user(
            username=f"demo_{key}", password=student_password if key == "student" and student_password else password,
            first_name=first_name, last_name=last_name,
        ) for key, (first_name, last_name, _) in ACCOUNTS.items()}
        for key, (_, _, role) in ACCOUNTS.items():
            create(m.RoleAssignment, user=users[key], role=role, department=it if role == m.Role.DEPARTMENT else None,
                   group=main_group if role == m.Role.DEAN else None)
        staff = create(m.StaffProfile, user=users["teacher"], department=it, position="Преподаватель")
        examiner = create(m.StaffProfile, user=users["examiner"], department=it, position="Экзаменатор")
        students = []
        for index, key in enumerate(("student", "student2", "student3", "student4"), 1):
            group = main_group if index < 4 else other_group
            student = create(m.StudentProfile, user=users[key], department=it, code=f"DEMO-{index:03d}")
            create(m.GroupMembership, student=student, group=group, starts=first)
            students.append((student, group))

        courses = [
            ("FK 101121", "FK 101121-1P", "Высшая математика", 5, "Исследование функций и практические задачи с производными.",
             [("Лекция", 20), ("СРСП", 30), ("Практика", 50)], "Практическая работа №4"),
            ("CS 102", "CS 102-1P", "Основы программирования", 6, "Алгоритмы, структуры данных и программирование на Python.",
             [("Лабораторная", 60), ("СРС", 40)], "Массивы и словари"),
            ("PHY 104", "PHY 104-1L", "Физика", 5, "Механика, электричество и лабораторные измерения.",
             [("Лекция", 35), ("Лабораторная", 45), ("Практика", 20)], "Отчёт по лабораторной"),
            ("NET 110", "NET 110-1P", "Компьютерные сети", 4, "Модели сетевого взаимодействия и адресация.",
             [("Практика", 70), ("СРС", 30)], "Схема локальной сети"),
        ]
        rows = []
        for index, (code, stream, name, credits, description, weights, work) in enumerate(courses):
            discipline = create(m.Discipline, department=it, code=code, name=name, credits=credits,
                                description=description, syllabus=f"{description}\nВиды работ: " + ", ".join(name for name, weight in weights) + ".")
            create(m.StudyPlan, program=program, discipline=discipline, term=1)
            offering = create(m.Offering, semester=semester, discipline=discipline, code=stream)
            teaching = create(m.TeachingAssignment, offering=offering, staff=staff, lesson_type=weights[-1][0])
            enrolled = [create(m.Enrollment, offering=offering, student=student, group=group)
                        for student, group in students if index < 2 or group == main_group]
            scheme = create(m.AssessmentScheme, offering=offering, multiple=index == 0, control_weight=20 if index == 1 else 0)
            categories = [create(m.AssessmentCategory, scheme=scheme, name=kind, weight=weight) for kind, weight in weights]
            for week_no in (6, 10, 12):
                for category_index, category in enumerate(categories):
                    slot = create(m.AssessmentSlot, offering=offering, week=weeks[week_no], category=category,
                                  title=f"{category.name} · работа {week_no}")
                    for student_index, enrollment in enumerate(enrolled):
                        if week_no == 12 and index in (0, 1, 3):
                            continue
                        points = [86, 74, 58, 72][student_index] + index * 2 + category_index - (3 if week_no == 6 else 0)
                        if index == 3 and student_index in (1, 2):
                            points = 60 if student_index == 1 else 30
                        create(m.GradeMark, enrollment=enrollment, slot=slot, status=m.MarkStatus.SCORE, value=decimal(points))
                if index == 1 and week_no != 12:
                    slot = create(m.AssessmentSlot, offering=offering, week=weeks[week_no], kind=m.AssessmentSlot.Kind.CONTROL,
                                  title=f"Контрольная работа РК{weeks[week_no].period}")
                    for student_index, enrollment in enumerate(enrolled):
                        create(m.GradeMark, enrollment=enrollment, slot=slot, status=m.MarkStatus.SCORE, value=decimal(81 - student_index * 4))
            if index == 0:
                for slot_index, status in enumerate((m.MarkStatus.EXEMPT, m.MarkStatus.ABSENT), 2):
                    slot = create(m.AssessmentSlot, offering=offering, week=weeks[10], category=categories[0],
                                  title="Дополнительная работа" if slot_index == 2 else "Разбор задач", position=slot_index)
                    for enrollment in enrolled:
                        create(m.GradeMark, enrollment=enrollment, slot=slot, status=status)
            for enrollment in enrolled:
                for period in (1, 2):
                    if period == 1 or index == 2:
                        grading.approve_period(users["teacher"], enrollment, period)

            if index == 3:
                # У этих студентов оценки РК2 полны, чтобы показать утверждённые FX и F.
                for enrollment in enrolled[1:]:
                    points = 60 if enrollment == enrolled[1] else 30
                    for slot in m.AssessmentSlot.objects.filter(offering=offering, week=weeks[12]):
                        create(m.GradeMark, enrollment=enrollment, slot=slot, status=m.MarkStatus.SCORE, value=decimal(points))
                    grading.approve_period(users["teacher"], enrollment, 2)

            lesson_date = monday + timedelta(days=(today.weekday() + index + 1) % 7)
            start = at(lesson_date, (9, 10, 13, 15)[index], (30, 10, 20, 0)[index])
            create(m.ScheduleEntry, offering=offering, teaching=teaching, starts_at=start, ends_at=start + timedelta(minutes=80),
                   location=("Б-204", "В-310", "А-112", "В-208")[index], recurring=True)

            visible_slot = m.AssessmentSlot.objects.filter(offering=offering, week=weeks[12], category=categories[-1]).first()
            assignment = create(m.Assignment, offering=offering, week=weeks[12], slot=visible_slot, title=work, category=categories[-1].name,
                                instructions=f"{description} Подготовьте короткий ответ и приведите один самостоятельно составленный пример.",
                                format=m.Assignment.Format.TEXT, starts_at=timezone.now() - timedelta(days=2),
                                due_at=at(today + timedelta(days=index + 1), 21), maximum=decimal(100),
                                allow_late=index == 1, author=users["teacher"])
            create(m.CourseMaterial, offering=offering, week=weeks[12], title=f"Конспект · {name}", body=description,
                   author=users["teacher"], published_at=timezone.now())
            if index in (2, 3):
                exam = exam_service.create_session(users["department"], offering, examiner, at(today + timedelta(days=9 + index), 10), "Б-304")
                if index == 3:
                    attempt = exam_service.record_attempt(users["examiner"], exam, enrolled[1], m.ExamAttempt.Kind.SCORE, decimal(0))
                    exam_service.approve_attempt(users["examiner"], attempt)
                    exam_service.create_session(users["department"], offering, examiner, at(today + timedelta(days=16), 10),
                                                "Б-304", enrolled[1], m.ExamSession.Kind.RETAKE)
                    exam_service.record_non_admission(users["department"], enrolled[2], "Демонстрационное решение кафедры по недопуску.",
                                                      repeat_course=True)
                else:
                    exam_service.set_auto_preference(users["student"], enrolled[0], m.AutoPreference.Choice.ACCEPT)
                    attempt = exam_service.record_attempt(users["examiner"], exam, enrolled[1], m.ExamAttempt.Kind.ABSENCE)
                    exam_service.approve_attempt(users["examiner"], attempt)
                    m.AbsenceCase.objects.filter(attempt=attempt).update(explanation="Демонстрационное объяснение для рассмотрения.",
                                                                        explained_at=timezone.now())
            rows.append((offering, enrolled, assignment))
        offering, enrollments, _ = rows[0]
        grading.request_unlock(users["teacher"], offering, weeks[10], offering.enrollment_set.filter(pk=enrollments[1].pk),
                               "Внести результат демонстрационной отработки.")
        create(m.AcademicEvent, semester=semester, title="Консультационная неделя", date=min(today + timedelta(days=4), semester.ends),
               note="Проверьте задания и подготовьте вопросы к занятиям.")
        create(m.PersonalReminder, user=users["student"], title="Повторить тему производных", starts_at=at(today + timedelta(days=1), 18))
        for _, _, assignment in rows[:2]:
            notify(users["student"], f"Новое задание · {assignment.title}", reverse("assignment", args=[assignment.pk]))
        notify(users["student"], "Обновлено расписание текущей недели", reverse("schedule"))
