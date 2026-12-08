from datetime import datetime, timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from . import exam_service as exams, grading, journal_excel, learning, models as m, ratings, scheduling

D = Decimal
User = get_user_model()


@override_settings(DEBUG=True, SECURE_SSL_REDIRECT=False, CAMPUS_DEMO_MODE=True)
class CampusTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        output = StringIO()
        call_command("seed_demo", stdout=output)
        cls.password = output.getvalue().splitlines()[-1].split(": ", 1)[1]
        cls.student = User.objects.get(username="demo_student")
        cls.other = User.objects.get(username="demo_student2")
        cls.teacher = User.objects.get(username="demo_teacher")
        cls.department = User.objects.get(username="demo_department")
        cls.dean = User.objects.get(username="demo_dean")
        cls.examiner = User.objects.get(username="demo_examiner")
        cls.director = User.objects.get(username="demo_director")
        cls.offering = m.Offering.objects.get(code="FK 101121-1P")
        cls.enrollment = m.Enrollment.objects.get(offering=cls.offering, student__user=cls.student)
        cls.other_row = m.Enrollment.objects.get(offering=cls.offering, student__user=cls.other)
        cls.old_slot = m.AssessmentSlot.objects.filter(offering=cls.offering, week__number=10).first()
        cls.open_slot = m.AssessmentSlot.objects.filter(offering=cls.offering, week__number=12).first()
        cls.physics = m.ExamSession.objects.get(offering__discipline__code="PHY 104")
        cls.phys_row = m.Enrollment.objects.get(offering=cls.physics.offering, student__user=cls.student)
        cls.assignment = m.Assignment.objects.get(offering=cls.offering)

    def test_all_roles_login_and_sections(self):
        endpoints = {
            "student": ["journal", "ratings", "schedule", "calendar", "courses", "assignments", "exams"],
            "teacher": ["journal", "schedule", "calendar", "courses", "assignments", "unlocks"],
            "examiner": ["exams"], "department": ["catalog", "journal", "schedule", "calendar", "exams"],
            "dean": ["journal", "unlocks"], "director": ["exams"], "tech": ["technical", "audit"],
        }
        for username, pages in endpoints.items():
            with self.subTest(username=username):
                response = self.client.post(reverse("login"), {"username": f"demo_{username}", "password": self.password})
                self.assertRedirects(response, reverse("home"))
                for page in (*pages, "profile", "notifications"):
                    self.assertEqual(self.client.get(reverse(page)).status_code, 200, page)
                self.client.post(reverse("logout"))

    def test_seed_is_idempotent(self):
        count = m.Enrollment.objects.count()
        output = StringIO()
        call_command("seed_demo", stdout=output)
        self.assertIn("уже созданы", output.getvalue())
        self.assertEqual(m.Enrollment.objects.count(), count)

    def test_scope_catalog_post_and_journal_id(self):
        self.client.force_login(self.department)
        forbidden = m.Program.objects.get(department__code="DEMO-EE")
        self.assertEqual(self.client.get(reverse("catalog-edit", args=["programs", forbidden.pk])).status_code, 404)
        data = {"department": forbidden.department_id, "code": "OTHER", "name": "Чужая запись", "active": "on"}
        result = self.client.post(reverse("catalog-create", args=["programs"]), data)
        self.assertEqual(result.status_code, 200)
        self.assertFalse(m.Program.objects.filter(code="OTHER").exists())
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(reverse("journal-entry", args=[self.other_row.pk])).status_code, 403)
        url = reverse("journal-mark", args=[self.enrollment.pk, self.open_slot.pk])
        self.assertEqual(self.client.post(url, {"status": "score", "value": "95"}).status_code, 403)
        self.client.force_login(self.examiner)
        self.assertIn(self.client.post(url, {"status": "score", "value": "95"}).status_code, (403, 404))

    def test_grade_valid_values_and_database_constraint(self):
        for value in (D("0"), D("100"), D("99.75")):
            mark = grading.change_mark(self.teacher, self.enrollment, self.open_slot, m.MarkStatus.SCORE, value)
            self.assertEqual(mark.value, value)
        for status, value in (("score", D("-1")), ("score", D("101")), ("score", D("2.001")), ("absent", D("4")), ("score", None)):
            with self.subTest(status=status, value=value), self.assertRaises(ValidationError):
                grading.change_mark(self.teacher, self.enrollment, self.open_slot, status, value)
        with self.assertRaises(IntegrityError), transaction.atomic():
            m.GradeMark.objects.filter(pk=mark.pk).update(status=m.MarkStatus.EXEMPT, value=D("80"))
        grading.change_mark(self.teacher, self.enrollment, self.open_slot, "")
        self.assertFalse(self.enrollment.marks.filter(slot=self.open_slot).exists())

    def test_weights_normalization_and_weekly_aggregation(self):
        first = grading.period_result(self.enrollment, 1)
        last = grading.period_result(self.enrollment, 2)
        self.assertTrue(first.approved)
        self.assertFalse(last.approved)
        self.assertEqual(last.components[0][2], [(10, D("43"))])
        grading.change_mark(self.teacher, self.enrollment, self.open_slot, m.MarkStatus.SCORE, D("0"))
        updated = grading.period_result(self.enrollment, 2)
        self.assertEqual(updated.components[0][1], D("21.5"))
        self.assertEqual(updated.components[0][2], [(10, D("43")), (12, D("0"))])
        with self.assertRaises(ValidationError):
            grading.approve_period(self.teacher, self.enrollment, 2)
        with self.assertRaises(ValidationError):
            grading.save_scheme(self.department, self.offering, True, D("0"), [("Практика", D("99"))], "Тест")
        with self.assertRaises(ValidationError):
            grading.save_scheme(self.teacher, self.offering, True, D("0"), [("Практика", D("100"))])
        blank = m.Enrollment.objects.get(offering=self.offering, student__user__username="demo_student4")
        m.GradeMark.objects.filter(enrollment=blank, slot__week__number=10).exclude(slot__category__name="Лекция").delete()
        self.assertEqual(grading.period_result(blank, 2).used_weight, D("20"))

    def test_one_slot_per_week_and_multiple_positions(self):
        for offering, multiple in [(self.offering, True), (self.physics.offering, False)]:
            scheme = offering.assessmentscheme
            self.assertEqual(scheme.multiple, multiple)
            week = offering.semester.academicweek_set.get(number=12)
            category = scheme.categories.first()
            if multiple:
                extra = grading.add_slot(self.teacher, offering, week=week, category=category, title="Вторая работа", kind="current")
                self.assertEqual(extra.position, 2)
            else:
                with self.assertRaises(ValidationError):
                    grading.add_slot(self.teacher, offering, week=week, category=category, title="Дублирование", kind="current")

    def test_rounding_and_admission_boundaries(self):
        def result(number, value, approved=True):
            return grading.Period(number, D(value), approved, D("100"), [], [])

        self.assertEqual(grading.admission([result(1, "48.61"), result(2, "52")]), D("50.31"))
        for value, eligible in (("50.00", True), ("49.99", False)):
            rating = grading.admission([result(1, value), result(2, value)])
            self.assertEqual(rating >= grading.ADMISSION, eligible)
        self.assertIsNone(grading.admission([result(1, "52", False), result(2, "52")]))

    def test_week_cutoff_example_and_precise_grants(self):
        example = m.AcademicWeek(starts=datetime(2026, 11, 30).date(), ends=datetime(2026, 12, 6).date())
        self.assertEqual(example.closes_at, datetime(2026, 12, 10, 0, 0, tzinfo=m.ALMATY))
        cutoff = self.old_slot.week.closes_at
        grading.change_mark(self.teacher, self.enrollment, self.old_slot, "score", D("73"), moment=cutoff - timedelta(microseconds=1))
        with self.assertRaises(grading.JournalClosed):
            grading.change_mark(self.teacher, self.enrollment, self.old_slot, "score", D("70"), moment=cutoff)
        item = m.UnlockRequest.objects.get(offering=self.offering)
        future = timezone.now() + timedelta(hours=2)
        grading.decide_unlock(self.dean, item, True, future, "Разрешено")
        grant = item.grants.get()
        grading.change_mark(self.teacher, self.other_row, self.old_slot, "absent", moment=future - timedelta(microseconds=1))
        with self.assertRaises(grading.JournalClosed):
            grading.change_mark(self.teacher, self.other_row, self.old_slot, "score", D("73"), moment=future)
        with self.assertRaises(grading.JournalClosed):
            grading.change_mark(self.teacher, self.enrollment, self.old_slot, "score", D("73"))
        with self.assertRaises(PermissionDenied):
            grading.change_mark(self.examiner, self.other_row, self.old_slot, "score", D("73"))
        with self.assertRaises(PermissionDenied):
            grading.change_mark(self.teacher, self.other_row,
                                 m.AssessmentSlot.objects.filter(offering=self.physics.offering).first(), "score", D("73"))
        wrong_week = m.AssessmentSlot.objects.filter(offering=self.offering, week__number=6).first()
        with self.assertRaises(grading.JournalClosed):
            grading.change_mark(self.teacher, self.other_row, wrong_week, "score", D("73"))
        grading.revoke_grant(self.dean, grant)
        with self.assertRaises(grading.JournalClosed):
            grading.change_mark(self.teacher, self.other_row, self.old_slot, "score", D("73"))
        events = m.AuditEvent.objects.filter(action="grade.change")
        self.assertTrue(events.filter(reason=f"Разрешение #{grant.pk}").exists())
        self.assertTrue(events.filter(after__status="absent").exists())

    def test_role_can_save_a_grade_and_student_reads_it(self):
        self.client.force_login(self.teacher)
        url = reverse("journal-mark", args=[self.enrollment.pk, self.open_slot.pk])
        result = self.client.post(url, {"status": "score", "value": "97"}, follow=True)
        self.assertContains(result, "97")
        self.client.force_login(self.student)
        self.assertContains(self.client.get(reverse("journal-entry", args=[self.enrollment.pk])), "97")

    def test_exam_scale_and_real_zero(self):
        self.assertEqual(exams.final_score(D("90"), D("30")), D("66.00"))
        self.assertEqual(exams.final_score(D("90"), D("0")), D("54.00"))
        for value, status in [("24.99", "f"), ("25", "fx"), ("49.99", "fx"), ("50", "passed"), ("100", "passed")]:
            self.assertEqual(exams.outcome(D(value)), status)
        m.PeriodResult.objects.filter(enrollment=self.phys_row).update(value=D("90"))
        attempt = exams.record_attempt(self.examiner, self.physics, self.phys_row, "score", D("0"))
        self.assertEqual((attempt.final, attempt.outcome), (D("54.00"), "passed"))
        self.assertFalse(m.AbsenceCase.objects.filter(attempt=attempt).exists())

    def test_consent_order_default_rejection_and_automatic_result(self):
        exams.set_auto_preference(self.student, self.phys_row, "default")
        with self.assertRaises(ValidationError):
            exams.record_attempt(self.examiner, self.physics, self.phys_row, "auto")
        exams.update_preferences(self.student, {"auto_exam": True})
        exams.set_auto_preference(self.student, self.phys_row, "decline")
        with self.assertRaises(ValidationError):
            exams.record_attempt(self.examiner, self.physics, self.phys_row, "auto")
        exams.update_preferences(self.student, {"auto_exam": False})
        exams.set_auto_preference(self.student, self.phys_row, "accept")
        m.PeriodResult.objects.filter(enrollment=self.phys_row).update(value=D("49.99"))
        with self.assertRaises(ValidationError):
            exams.record_attempt(self.examiner, self.physics, self.phys_row, "auto")
        m.PeriodResult.objects.filter(enrollment=self.phys_row).update(value=D("75"))
        attempt = exams.record_attempt(self.examiner, self.physics, self.phys_row, "auto")
        self.assertEqual((attempt.exam_score, attempt.final), (D("75"), D("75")))
        self.assertTrue(attempt.consent_snapshot["effective"])
        exams.request_cancel_auto(self.student, attempt, "Выбираю экзамен.")
        exams.decide_cancel_auto(self.examiner, attempt.autocancellation, True, "Разрешено")
        attempt.refresh_from_db()
        self.assertIsNotNone(attempt.cancelled_at)

    def test_absence_and_two_distinct_decision_makers(self):
        case = m.AbsenceCase.objects.get(attempt__session=self.physics)
        self.assertIsNone(case.attempt.exam_score)
        self.assertIsNone(case.attempt.final)
        self.assertEqual(case.attempt.outcome, "")
        exams.decide_absence(self.department, case, m.AcademicDecision.Kind.EXPULSION, "Демонстрационный случай")
        decision = case.academicdecision
        with self.assertRaises(ValidationError):
            exams.register_expulsion(self.department, decision, "Без согласования")
        m.RoleAssignment.objects.create(user=self.department, role=m.Role.DIRECTOR)
        if hasattr(self.department, "_campus_roles"):
            del self.department._campus_roles
        with self.assertRaises(PermissionDenied):
            exams.approve_expulsion(self.department, decision, True, "Самосогласование")
        exams.approve_expulsion(self.director, decision, True, "Решение согласовано")
        case.attempt.enrollment.refresh_from_db()
        self.assertTrue(case.attempt.enrollment.active)
        exams.register_expulsion(self.department, decision, "Зарегистрировано академическим сотрудником")
        self.assertTrue(m.AcademicDecision.objects.get(pk=decision.pk).registered_at)

    def test_fx_retry_and_f_uses_new_cycle(self):
        session = m.ExamSession.objects.get(kind="retake")
        row = session.enrollment
        first = row.examattempt_set.get()
        self.assertEqual(first.outcome, "fx")
        second = exams.record_attempt(self.examiner, session, row, "score", D("85"))
        self.assertEqual(second.rating, first.rating)
        self.assertEqual((first.number, second.number), (1, 2))
        first.refresh_from_db()
        self.assertEqual(first.outcome, "fx")
        decision = m.NonAdmissionRecord.objects.get(repeat_course=True)
        old = decision.enrollment
        previous = old.offering.semester
        start = previous.ends + timedelta(days=1)
        term = m.Semester.objects.create(department=previous.department, year=previous.year, name="Следующий семестр",
                                        number=2, starts=start, ends=start + timedelta(days=30), weeks_count=4, rk1_end=2)
        new = m.Offering.objects.create(semester=term, discipline=old.offering.discipline, code="NEW")
        enrollment = m.Enrollment(offering=new, student=old.student, group=old.group, previous=old)
        enrollment.full_clean()
        enrollment.save()
        self.assertFalse(enrollment.marks.exists())
        self.assertTrue(old.marks.exists())

    def test_recalculation_after_permitted_edit(self):
        m.PeriodResult.objects.filter(enrollment=self.phys_row).update(value=D("90"))
        attempt = exams.record_attempt(self.examiner, self.physics, self.phys_row, "score", D("0"))
        exams.approve_attempt(self.examiner, attempt)
        slot = m.AssessmentSlot.objects.filter(offering=self.physics.offering, week__number=12).first()
        grading.change_mark(self.teacher, self.phys_row, slot, "score", D("80"))
        attempt.refresh_from_db()
        self.assertTrue(attempt.needs_recalculation)
        self.assertIsNone(exams.official_rating(self.phys_row))
        grading.approve_period(self.teacher, self.phys_row, 2)
        exams.recalculate(self.department, attempt, "Утверждены исправленные оценки")
        attempt.refresh_from_db()
        self.assertFalse(attempt.needs_recalculation)
        self.assertEqual(attempt.final, exams.final_score(exams.official_rating(self.phys_row), D("0")))

    def test_rankings_scope_ties_and_aliases(self):
        m.GradeMark.objects.filter(enrollment__in=[self.enrollment, self.other_row], status="score").update(value=D("75"))
        m.PeriodResult.objects.filter(enrollment__in=[self.enrollment, self.other_row]).update(value=D("75"))
        fourth = m.Enrollment.objects.get(offering=self.offering, student__user__username="demo_student4")
        m.GradeMark.objects.filter(enrollment=fourth).delete()
        m.PeriodResult.objects.filter(enrollment=fourth).delete()
        for name in ("group", "stream", "discipline"):
            rows = ratings.ranking(self.enrollment, name)
            self.assertEqual(len(rows), 3)
            self.assertEqual(sum(1 for row in rows if row[-1]), 1)
            self.assertTrue(all(row[1].startswith("Участник") for row in rows if not row[-1]))
            if name != "group":
                self.assertEqual([r[0] for r in rows][:2], [1, 1])
        self.client.force_login(self.student)
        result = self.client.get(reverse("ratings"), {"enrollment": self.other_row.pk})
        self.assertEqual(result.status_code, 404)

    def test_calendar_updates_source_and_private_reminders(self):
        today = timezone.localdate()
        entry = m.ScheduleEntry.objects.filter(offering=self.offering).first()
        original = timezone.localtime(entry.starts_at).date()
        end = today + timedelta(days=14)
        first = scheduling.calendar_events(self.student, today - timedelta(days=7), end)
        self.assertTrue(any(event.kind == "lesson" and event.offering_id == self.offering.pk for event in first))
        self.assertTrue(any(event.title == self.assignment.title and event.starts == self.assignment.due_at for event in first))
        self.assertTrue(any(event.kind == "reminder" for event in first))
        self.assertFalse(any(event.kind == "reminder" for event in scheduling.calendar_events(self.other, today, end)))
        new_date = entry.starts_at + timedelta(hours=7)
        scheduling.save_exception(self.department, entry, original_date=original, kind="moved", starts_at=new_date,
                                  ends_at=new_date + timedelta(hours=1), location="В-404")
        after = scheduling.calendar_events(self.student, today - timedelta(days=7), end)
        self.assertTrue(any(event.starts == new_date and "В-404" in event.details for event in after))
        self.assertFalse(any(event.starts == entry.starts_at and event.offering_id == self.offering.pk for event in after))
        m.Assignment.objects.filter(pk=self.assignment.pk).update(due_at=self.assignment.due_at + timedelta(hours=2))
        after = scheduling.calendar_events(self.student, today, end)
        self.assertTrue(any(event.title == self.assignment.title and event.starts == self.assignment.due_at + timedelta(hours=2)
                            for event in after))

    def test_schedule_conflicts(self):
        entry = m.ScheduleEntry.objects.filter(offering=self.offering).first()
        fields = dict(offering=entry.offering, teaching=entry.teaching, starts_at=entry.starts_at,
                      ends_at=entry.ends_at, location=entry.location)
        with self.assertRaises(ValidationError):
            scheduling.save_lesson(self.department, None, fields)

    def test_lms_submission_review_privacy_and_closed_transfer(self):
        submission = learning.submit(self.student, self.assignment, self.enrollment, text="Демонстрационный ответ")
        with self.assertRaises(PermissionDenied):
            learning.submit(self.other, self.assignment, self.enrollment, text="Чужое зачисление")
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(reverse("submission", args=[submission.pk])).status_code, 403)
        self.client.force_login(self.teacher)
        self.assertContains(self.client.get(reverse("submission", args=[submission.pk])), "Демонстрационный ответ")
        success = learning.review(self.teacher, submission, D("95"), "Проверено", False, True)
        self.assertEqual(success.transfer, "done")
        self.assertEqual(self.enrollment.marks.get(slot=self.assignment.slot).value, D("95"))
        m.Assignment.objects.filter(pk=self.assignment.pk).update(slot=self.old_slot, week=self.old_slot.week)
        saved = learning.review(self.teacher, submission, D("80"), "Журнал закрыт", False, True)
        self.assertEqual(saved.transfer, "blocked")
        self.assertNotEqual(self.enrollment.marks.get(slot=self.old_slot).value, D("80"))

    def test_protected_file_and_csrf(self):
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=Path(directory)):
            m.Assignment.objects.filter(pk=self.assignment.pk).update(format=m.Assignment.Format.FILE)
            self.assignment.refresh_from_db()
            submission = learning.submit(self.student, self.assignment, self.enrollment,
                                         file=SimpleUploadedFile("ответ.txt", b"demo", content_type="text/plain"))
            self.assertTrue((Path(directory) / submission.file.name).is_file())
            self.client.force_login(self.student)
            response = self.client.get(reverse("submission-file", args=[submission.pk]))
            self.assertEqual(b"".join(response.streaming_content), b"demo")
            self.assertIn("attachment", response["Content-Disposition"])
            self.assertEqual(self.client.get("/media/" + submission.file.name).status_code, 404)
            self.client.force_login(self.other)
            self.assertEqual(self.client.get(reverse("submission-file", args=[submission.pk])).status_code, 403)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.teacher)
        url = reverse("journal-mark", args=[self.enrollment.pk, self.open_slot.pk])
        self.assertEqual(csrf.post(url, {"status": "score", "value": "90"}).status_code, 403)
        self.assertEqual(csrf.get(url).status_code, 200)
        self.assertEqual(csrf.post(url, {"status": "score", "value": "90", "csrfmiddlewaretoken": csrf.cookies["csrftoken"].value}).status_code, 302)

    def test_locale_and_theme_follow_saved_profile(self):
        self.client.force_login(self.student)
        page = self.client.get(reverse("home"), headers={"accept-language": "en-US"})
        self.assertEqual(page["Content-Language"], "ru")
        response = self.client.post(reverse("profile"), {"theme": "dark", "language": "en"}, follow=True)
        self.assertEqual(response["Content-Language"], "en")
        self.assertContains(response, 'data-theme="dark"')

    def test_unlock_can_delegate_to_assigned_teacher_only(self):
        item = m.UnlockRequest.objects.get(offering=self.offering)
        teacher = User.objects.create_user("alternate_teacher")
        m.RoleAssignment.objects.create(role=m.Role.TEACHER, user=teacher)
        future = timezone.now() + timedelta(hours=1)
        with self.assertRaises(ValidationError):
            grading.decide_unlock(self.dean, item, True, future, "Решение", teacher=teacher)
        profile = m.StaffProfile.objects.create(user=teacher, department=self.offering.semester.department)
        m.TeachingAssignment.objects.create(offering=self.offering, staff=profile, lesson_type="Практика")
        result = self.client
        result.force_login(self.dean)
        response = result.post(reverse("unlock-decide", args=[item.pk]),
                               {"approved": "yes", "teacher": teacher.pk, "comment": "Решение",
                                "expires_at": timezone.localtime(future).strftime("%Y-%m-%dT%H:%M")})
        self.assertRedirects(response, reverse("unlocks"))
        with self.assertRaises(grading.JournalClosed):
            grading.change_mark(self.teacher, self.other_row, self.old_slot, "score", D("72"))
        self.assertEqual(grading.change_mark(teacher, self.other_row, self.old_slot, "score", D("72")).value, D("72"))

    def test_teacher_creates_assignment_and_student_submits_via_forms(self):
        self.client.force_login(self.teacher)
        date_format = "%Y-%m-%dT%H:%M"
        starts = timezone.localtime() - timedelta(hours=2)
        result = self.client.post(reverse("assignment-new", args=[self.offering.pk]), {
            "week": self.open_slot.week_id, "title": "Короткая работа", "category": "Практика",
            "instructions": "Приведите пример.", "format": "text", "starts_at": starts.strftime(date_format),
            "due_at": (starts + timedelta(days=1)).strftime(date_format), "maximum": "100",
        })
        self.assertRedirects(result, reverse("course", args=[self.offering.pk]))
        assignment = m.Assignment.objects.get(title="Короткая работа")
        self.client.force_login(self.student)
        result = self.client.post(reverse("assignment-submit", args=[assignment.pk]), {"text": "Мой ответ."})
        self.assertRedirects(result, reverse("assignment", args=[assignment.pk]))
        submission = assignment.submission_set.get()
        self.client.force_login(self.teacher)
        result = self.client.post(reverse("submission", args=[submission.pk]), {"value": "88", "comment": "Принято."})
        self.assertRedirects(result, reverse("submission", args=[submission.pk]))
        self.assertEqual(submission.feedback.get().value, D("88"))

    def excel_upload(self, week, entries):
        book = load_workbook(BytesIO(journal_excel.workbook_template(self.offering, week)))
        sheet = book[journal_excel.SHEET]
        rows = {row[0].value: row[0].row for row in list(sheet.rows)[1:]}
        cols = {int(cell.value.split(" · ")[0][1:]): cell.column for cell in sheet[1][2:]}
        for enrollment, slot, value in entries:
            sheet.cell(rows[enrollment.student.code], cols[slot.pk], value)
        stream = BytesIO()
        book.save(stream)
        book.close()
        return SimpleUploadedFile("grades.xlsx", stream.getvalue())

    def test_excel_download_preview_and_apply_require_teacher(self):
        week = self.open_slot.week
        url = reverse("journal-excel", args=[self.offering.pk])
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(url, {"week": week.pk, "download": 1}).status_code, 403)
        self.client.force_login(self.teacher)
        response = self.client.get(url, {"week": week.pk, "download": 1})
        self.assertEqual(response.content[:2], b"PK")
        upload = self.excel_upload(week, [(self.enrollment, self.open_slot, "93,50"),
                                          (self.other_row, self.open_slot, "н.я")])
        response = self.client.post(url, {"week": week.pk, "upload": upload})
        self.assertEqual(len(response.context["preview_rows"]), 2)
        self.assertFalse(self.enrollment.marks.filter(slot=self.open_slot).exists())
        saved = self.client.post(url, {"week": week.pk, "confirm": "1", "token": response.context["token"]})
        self.assertRedirects(saved, reverse("journal-offering", args=[self.offering.pk]))
        self.assertEqual(self.enrollment.marks.get(slot=self.open_slot).value, D("93.50"))
        self.assertEqual(self.other_row.marks.get(slot=self.open_slot).status, m.MarkStatus.ABSENT)
        self.assertTrue(m.AuditEvent.objects.filter(action="grade.excel_import", after__changes=2).exists())

    def test_excel_rejects_formulas_bounds_and_closed_weeks(self):
        for value in ("=SUM(60,20)", "101", True, "99,999"):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                upload = self.excel_upload(self.open_slot.week, [(self.enrollment, self.open_slot, value)])
                journal_excel.preview(self.teacher, self.offering, self.open_slot.week, upload)
        closed = self.old_slot.week
        upload = self.excel_upload(closed, [(self.other_row, self.old_slot, 77)])
        with self.assertRaisesMessage(ValidationError, "Неделя закрыта"):
            journal_excel.preview(self.teacher, self.offering, closed, upload)
        grant = m.UnlockRequest.objects.get(offering=self.offering)
        grading.decide_unlock(self.dean, grant, True, timezone.now() + timedelta(hours=1), "")
        upload = self.excel_upload(closed, [(self.other_row, self.old_slot, 77)])
        _, token = journal_excel.preview(self.teacher, self.offering, closed, upload)
        self.assertEqual(journal_excel.apply(self.teacher, self.offering, closed, token), 1)
        self.assertEqual(self.other_row.marks.get(slot=self.old_slot).value, D("77"))

    def test_excel_confirmation_rejects_stale_rows_and_rolls_back(self):
        week = self.open_slot.week
        upload = self.excel_upload(week, [(self.enrollment, self.open_slot, 80), (self.other_row, self.open_slot, 90)])
        _, token = journal_excel.preview(self.teacher, self.offering, week, upload)
        grading.change_mark(self.teacher, self.other_row, self.open_slot, "score", D("91"))
        with self.assertRaisesMessage(ValidationError, "Журнал изменился"):
            journal_excel.apply(self.teacher, self.offering, week, token)
        self.assertFalse(self.enrollment.marks.filter(slot=self.open_slot).exists())
        self.assertEqual(self.other_row.marks.get(slot=self.open_slot).value, D("91"))

    def test_operator_can_suspend_account_and_set_a_new_password(self):
        tech = User.objects.get(username="demo_tech")
        edit = reverse("account-edit", args=[self.student.pk])
        reset = reverse("account-reset-password", args=[self.student.pk])
        self.assertTrue(self.client.login(username=self.student.username, password=self.password))
        self.assertEqual(self.client.get(edit).status_code, 403)
        old_session = self.client
        operator = Client()
        operator.force_login(tech)
        self.assertContains(operator.get(reverse("account-list"), {"q": "demo_student"}), self.student.username)
        self.assertRedirects(operator.post(edit, {"first_name": self.student.first_name}), reverse("account-list"))
        self.student.refresh_from_db()
        self.assertFalse(self.student.is_active)
        self.assertFalse(self.student.has_usable_password())
        self.assertRedirects(operator.post(edit, {"is_active": "on"}), reverse("account-list"))
        self.assertEqual(old_session.get(reverse("home")).status_code, 302)
        temporary = "Scene!.campus27#work"
        self.assertRedirects(operator.post(reset, {"new_password1": temporary, "new_password2": temporary}),
                             reverse("account-list"))
        self.assertTrue(Client().login(username=self.student.username, password=temporary))
        self.assertFalse(Client().login(username=self.student.username, password=self.password))

    def test_operator_bootstrap_creates_scoped_role(self):
        from unittest.mock import patch

        with patch("campus.management.commands.create_operator.getpass", return_value="B7!Y-portalpass9"):
            out = StringIO()
            call_command("create_operator", "campus_operator", stdout=out)
        worker = User.objects.get(username="campus_operator")
        self.assertTrue(worker.check_password("B7!Y-portalpass9"))
        self.assertFalse(worker.is_superuser)
        self.assertEqual(set(worker.roleassignment_set.values_list("role", flat=True)), {m.Role.TECH})
        self.assertNotIn("B7!Y-portalpass9", out.getvalue())


@override_settings(CAMPUS_DEMO_MODE=True)
class HostedShowcaseTests(TestCase):
    def test_only_student_account_uses_the_shareable_password(self):
        from unittest.mock import patch

        student_password = "pupils-fixture-example-!!"
        staff_password = "staff-fixture-example-!!"
        with patch.dict("os.environ", {
            "EDUFLOW_SHOWCASE_STUDENT_PASSWORD": student_password,
            "EDUFLOW_SHOWCASE_PASSWORD": staff_password,
        }):
            output = StringIO()
            call_command("seed_demo", use_environment_password=True, stdout=output)
        student = User.objects.get(username="demo_student")
        teacher = User.objects.get(username="demo_teacher")
        self.assertTrue(student.check_password(student_password))
        self.assertFalse(teacher.check_password(student_password))
        self.assertTrue(teacher.check_password(staff_password))
        self.assertNotIn(student_password, output.getvalue())
        self.assertNotIn(staff_password, output.getvalue())
