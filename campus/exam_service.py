from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from . import models as m
from .access import audit, manages, notify, require, roles
from .grading import ADMISSION, admission, period_result, rounded


def official_rating(enrollment):
    return admission([period_result(enrollment, number) for number in (1, 2)])


def outcome(value):
    if value >= 50:
        return m.ExamAttempt.Outcome.PASS
    if value >= 25:
        return m.ExamAttempt.Outcome.FX
    return m.ExamAttempt.Outcome.F


def final_score(rating, exam_score):
    return rounded(rating * Decimal("0.6") + exam_score * Decimal("0.4"))


def examiner_for(actor, session):
    return m.Role.EXAMINER in roles(actor) and session.examiner.user_id == actor.pk


def preference_for(enrollment):
    general = m.Preference.objects.filter(user=enrollment.student.user, auto_exam=True).exists()
    choice = m.AutoPreference.objects.filter(enrollment=enrollment).values_list("choice", flat=True).first() or m.AutoPreference.Choice.DEFAULT
    effective = general if choice == m.AutoPreference.Choice.DEFAULT else choice == m.AutoPreference.Choice.ACCEPT
    return {"general": general, "choice": choice, "effective": effective}


@transaction.atomic
def update_preferences(actor, fields):
    pref, _ = m.Preference.objects.select_for_update().get_or_create(user=actor)
    if "auto_exam" in fields:
        require(m.Role.STUDENT in roles(actor))
        if pref.auto_exam != fields["auto_exam"]:
            m.ConsentHistory.objects.create(user=actor, before=str(pref.auto_exam), after=str(fields["auto_exam"]))
    for key in ("theme", "language", "auto_exam"):
        if key in fields:
            setattr(pref, key, fields[key])
    pref.full_clean()
    pref.save()


@transaction.atomic
def set_auto_preference(actor, enrollment, choice):
    m.Offering.objects.select_for_update().get(pk=enrollment.offering_id)
    require(m.Role.STUDENT in roles(actor) and enrollment.student.user_id == actor.pk and enrollment.active)
    today = timezone.localdate()
    if not enrollment.offering.semester.starts <= today <= enrollment.offering.semester.ends:
        raise ValidationError("Настройка доступна в текущем семестре.")
    if enrollment.examattempt_set.filter(kind=m.ExamAttempt.Kind.AUTO, cancelled_at__isnull=True).exists():
        raise ValidationError("Автомат уже выставлен. Для отказа подайте запрос на отмену.")
    record, _ = m.AutoPreference.objects.get_or_create(enrollment=enrollment)
    before = record.choice
    record.choice = choice
    record.full_clean()
    record.save()
    if before != choice:
        m.ConsentHistory.objects.create(user=actor, enrollment=enrollment, before=before, after=choice)


@transaction.atomic
def create_session(actor, offering, examiner, starts_at, location, enrollment=None, kind=m.ExamSession.Kind.REGULAR):
    offering = m.Offering.objects.select_for_update().get(pk=offering.pk)
    require(manages(actor, offering) and offering.active)
    if examiner.department_id != offering.semester.department_id:
        raise ValidationError("Выберите экзаменатора кафедры потока.")
    if enrollment:
        require(enrollment.offering_id == offering.pk and enrollment.active)
        latest = enrollment.examattempt_set.filter(cancelled_at__isnull=True).last()
        if kind == m.ExamSession.Kind.RETAKE:
            if not latest or not latest.approved_at or latest.needs_recalculation or latest.outcome != m.ExamAttempt.Outcome.FX:
                raise ValidationError("Пересдача назначается после утверждённого FX.")
        elif kind == m.ExamSession.Kind.DEFERRED:
            allowed = m.AcademicDecision.objects.filter(case__attempt=latest, kind__in=[
                m.AcademicDecision.Kind.RESCHEDULE, m.AcademicDecision.Kind.INDIVIDUAL,
            ]).exists()
            if not latest or not latest.approved_at or latest.needs_recalculation or not allowed:
                raise ValidationError("Сначала утвердите неявку и зарегистрируйте решение по ней.")
    exam = m.ExamSession(offering=offering, examiner=examiner, starts_at=starts_at, location=location,
                         enrollment=enrollment, kind=kind)
    exam.full_clean()
    exam.save()
    audit(actor, "exam.schedule", exam, after={"date": starts_at.isoformat(), "kind": kind})
    for row in ([enrollment] if enrollment else offering.enrollment_set.filter(active=True).select_related("student__user")):
        notify(row.student.user, f"Назначен экзамен · {offering.discipline}", reverse("exams"))
    return exam


def validate_target(actor, session, enrollment):
    require(examiner_for(actor, session) and enrollment.offering_id == session.offering_id
            and (session.enrollment_id is None or session.enrollment_id == enrollment.pk) and enrollment.active)


@transaction.atomic
def record_attempt(actor, session, enrollment, kind, exam_score=None):
    m.Offering.objects.select_for_update().get(pk=session.offering_id)
    session = m.ExamSession.objects.select_for_update().get(pk=session.pk)
    validate_target(actor, session, enrollment)
    if session.closed_at:
        raise ValidationError("Ведомость закрыта.")
    attempts = enrollment.examattempt_set.all()
    if attempts.filter(session=session, cancelled_at__isnull=True).exists():
        raise ValidationError("Результат уже внесён в эту ведомость.")
    rd = official_rating(enrollment)
    if rd is None or rd < ADMISSION:
        raise ValidationError("Экзамен доступен при утверждённом РД не ниже 50.")
    previous = attempts.filter(cancelled_at__isnull=True).last()
    if session.kind == m.ExamSession.Kind.RETAKE:
        if not previous or previous.outcome != m.ExamAttempt.Outcome.FX or previous.needs_recalculation:
            raise ValidationError("Нет действующего результата FX.")
        rd = previous.rating
    if session.kind == m.ExamSession.Kind.DEFERRED:
        if not previous or previous.kind != m.ExamAttempt.Kind.ABSENCE or previous.needs_recalculation:
            raise ValidationError("Нет действующей неявки.")
    consent = {}
    if kind == m.ExamAttempt.Kind.AUTO:
        if session.kind != m.ExamSession.Kind.REGULAR:
            raise ValidationError("Автомат доступен в основной ведомости.")
        m.Preference.objects.select_for_update().get_or_create(user=enrollment.student.user)
        consent = preference_for(enrollment)
        if not consent["effective"]:
            raise ValidationError("Нет действующего согласия студента на автомат.")
        if exam_score is not None:
            raise ValidationError("Балл для автомата устанавливается по РД.")
        exam_score = rd
    elif (kind == m.ExamAttempt.Kind.SCORE) != (exam_score is not None):
        raise ValidationError("Числовой балл вводится только для фактического экзамена.")
    if exam_score is not None:
        exam_score = m.score("Экзамен").clean(exam_score, None)
    final = final_score(rd, exam_score) if exam_score is not None else None
    last = attempts.last()
    attempt = m.ExamAttempt(session=session, enrollment=enrollment, number=last.number + 1 if last else 1, kind=kind,
                            rating=rd, exam_score=exam_score, final=final, outcome=outcome(final) if final is not None else "",
                            consent_snapshot=consent, actor=actor)
    attempt.full_clean()
    attempt.save()
    if kind == m.ExamAttempt.Kind.ABSENCE:
        m.AbsenceCase.objects.create(attempt=attempt)
    audit(actor, "exam.record", attempt, after={"kind": kind, "rd": str(rd), "exam": str(exam_score), "final": str(final), "consent": consent})
    notify(enrollment.student.user, f"Внесён результат · {enrollment.offering.discipline}", reverse("exams"))
    return attempt


@transaction.atomic
def approve_attempt(actor, attempt):
    m.Offering.objects.select_for_update().get(pk=attempt.session.offering_id)
    attempt = m.ExamAttempt.objects.select_for_update().get(pk=attempt.pk)
    require(examiner_for(actor, attempt.session))
    if attempt.cancelled_at or attempt.needs_recalculation:
        raise ValidationError("Результат отменён или требует перерасчёта.")
    if not attempt.approved_at:
        attempt.approved_at = timezone.now()
        attempt.save(update_fields=["approved_at"])
        audit(actor, "exam.approve", attempt)
    return attempt


@transaction.atomic
def close_session(actor, session):
    m.Offering.objects.select_for_update().get(pk=session.offering_id)
    session = m.ExamSession.objects.select_for_update().get(pk=session.pk)
    require(examiner_for(actor, session))
    if session.closed_at:
        raise ValidationError("Ведомость уже закрыта.")
    roster = session.offering.enrollment_set.filter(active=True)
    if session.enrollment_id:
        roster = roster.filter(pk=session.enrollment_id)
    for row in roster:
        rating = official_rating(row)
        if rating is None:
            raise ValidationError("В ведомости остались зачисления без утверждённого допуска.")
        if rating >= ADMISSION and not session.examattempt_set.filter(
            enrollment=row, approved_at__isnull=False, cancelled_at__isnull=True, needs_recalculation=False,
        ).exists():
            raise ValidationError("Утвердите все результаты ведомости.")
    if m.AutoCancellation.objects.filter(attempt__session=session, decision__isnull=True).exists():
        raise ValidationError("Рассмотрите запросы на отмену автомата.")
    session.closed_at = timezone.now()
    session.save(update_fields=["closed_at"])
    audit(actor, "exam.close", session)


def flag_recalculation(actor, offering, enrollment=None):
    qs = m.ExamAttempt.objects.filter(enrollment__offering=offering, cancelled_at__isnull=True, needs_recalculation=False)
    if enrollment:
        qs = qs.filter(enrollment=enrollment)
    seen = set()
    for attempt in qs.order_by("enrollment_id", "-number"):
        if attempt.enrollment_id in seen:
            continue
        seen.add(attempt.enrollment_id)
        if attempt.enrollment.examattempt_set.filter(cancelled_at__isnull=True, number__gt=attempt.number).exists():
            continue
        attempt.needs_recalculation = True
        attempt.save(update_fields=["needs_recalculation"])
        audit(actor, "exam.recalculation_required", attempt)


@transaction.atomic
def recalculate(actor, attempt, reason):
    m.Offering.objects.select_for_update().get(pk=attempt.session.offering_id)
    attempt = m.ExamAttempt.objects.select_for_update().get(pk=attempt.pk)
    require(manages(actor, attempt.enrollment.offering))
    if not attempt.needs_recalculation or attempt.cancelled_at:
        raise ValidationError("У результата нет запроса на перерасчёт.")
    rating = official_rating(attempt.enrollment)
    if rating is None:
        raise ValidationError("Утвердите оба РК.")
    before = {"rd": str(attempt.rating), "exam": str(attempt.exam_score), "final": str(attempt.final)}
    if rating < ADMISSION:
        attempt.cancelled_at = timezone.now()
    else:
        attempt.rating = rating
        if attempt.kind == m.ExamAttempt.Kind.AUTO:
            attempt.exam_score = rating
        if attempt.exam_score is not None:
            attempt.final = final_score(rating, attempt.exam_score)
            attempt.outcome = outcome(attempt.final)
    attempt.needs_recalculation = False
    attempt.save()
    audit(actor, "exam.recalculate", attempt, before=before, after={
        "rd": str(rating), "exam": str(attempt.exam_score), "final": str(attempt.final), "cancelled": bool(attempt.cancelled_at),
    }, reason=reason)
    notify(attempt.enrollment.student.user, "Экзаменационный результат пересчитан", reverse("exams"))


@transaction.atomic
def request_cancel_auto(actor, attempt, reason):
    m.Offering.objects.select_for_update().get(pk=attempt.session.offering_id)
    attempt = m.ExamAttempt.objects.select_for_update().get(pk=attempt.pk)
    require(m.Role.STUDENT in roles(actor) and attempt.enrollment.student.user_id == actor.pk)
    if attempt.kind != m.ExamAttempt.Kind.AUTO or attempt.session.closed_at or attempt.cancelled_at:
        raise ValidationError("Запрос доступен для действующего автомата в открытой ведомости.")
    item, created = m.AutoCancellation.objects.get_or_create(attempt=attempt, defaults={"reason": reason})
    if not created:
        raise ValidationError("Запрос уже зарегистрирован.")
    audit(actor, "auto.cancel_request", item, reason=reason)
    notify(attempt.session.examiner.user, "Поступил запрос на отмену автомата", reverse("exam-session", args=[attempt.session_id]))


@transaction.atomic
def decide_cancel_auto(actor, item, approved, comment):
    m.Offering.objects.select_for_update().get(pk=item.attempt.session.offering_id)
    item = m.AutoCancellation.objects.select_for_update().get(pk=item.pk)
    attempt = item.attempt
    require(examiner_for(actor, attempt.session) or manages(actor, attempt.enrollment.offering))
    if attempt.session.closed_at or item.decision is not None or attempt.cancelled_at:
        raise ValidationError("Запрос недоступен для рассмотрения.")
    item.decision, item.comment, item.decided_by = approved, comment, actor
    item.save()
    if approved:
        attempt.cancelled_at = timezone.now()
        attempt.save(update_fields=["cancelled_at"])
    audit(actor, "auto.cancel_decide", item, after={"approved": approved}, reason=comment)
    notify(attempt.enrollment.student.user, "Рассмотрен запрос на отмену автомата", reverse("exams"))


@transaction.atomic
def explain_absence(actor, case, explanation):
    case = m.AbsenceCase.objects.select_for_update().get(pk=case.pk)
    require(m.Role.STUDENT in roles(actor) and case.attempt.enrollment.student.user_id == actor.pk)
    if m.AcademicDecision.objects.filter(case=case).exists() or case.attempt.cancelled_at:
        raise ValidationError("Случай уже рассмотрен или закрыт.")
    case.explanation, case.explained_at = explanation, timezone.now()
    case.save(update_fields=["explanation", "explained_at"])
    audit(actor, "absence.explain", case)


@transaction.atomic
def decide_absence(actor, case, kind, reason):
    case = m.AbsenceCase.objects.select_for_update().get(pk=case.pk)
    require(manages(actor, case.attempt.enrollment.offering) and case.attempt.enrollment.student.user_id != actor.pk)
    if case.attempt.cancelled_at or case.attempt.needs_recalculation or not case.attempt.approved_at:
        raise ValidationError("Утвердите действующую неявку в ведомости.")
    if m.AcademicDecision.objects.filter(case=case).exists():
        raise ValidationError("Решение уже зарегистрировано.")
    decision = m.AcademicDecision.objects.create(case=case, kind=kind, reason=reason, author=actor)
    audit(actor, "absence.department_decision", decision, after={"kind": kind}, reason=reason)
    notify(case.attempt.enrollment.student.user, "Вынесено решение кафедры по неявке", reverse("absence-case", args=[case.pk]))


@transaction.atomic
def approve_expulsion(actor, decision, approved, comment):
    decision = m.AcademicDecision.objects.select_for_update().get(pk=decision.pk)
    require(m.Role.DIRECTOR in roles(actor) and decision.kind == m.AcademicDecision.Kind.EXPULSION
            and decision.author_id != actor.pk and decision.case.attempt.enrollment.student.user_id != actor.pk)
    if m.DecisionApproval.objects.filter(decision=decision).exists():
        raise ValidationError("Решение уже рассмотрено.")
    approval = m.DecisionApproval.objects.create(decision=decision, director=actor, approved=approved, comment=comment)
    audit(actor, "absence.director_approval", approval, after={"approved": approved}, reason=comment)
    notify(decision.case.attempt.enrollment.student.user, "Директор рассмотрел предложение кафедры", reverse("absence-case", args=[decision.case_id]))


@transaction.atomic
def register_expulsion(actor, decision, reason):
    decision = m.AcademicDecision.objects.select_for_update().get(pk=decision.pk)
    require(manages(actor, decision.case.attempt.enrollment.offering) and decision.kind == m.AcademicDecision.Kind.EXPULSION)
    if not m.DecisionApproval.objects.filter(decision=decision, approved=True).exists() or decision.registered_at:
        raise ValidationError("Нужны согласование директора и ещё не зарегистрированное решение.")
    decision.registered_at = timezone.now()
    decision.registration_reason = reason
    decision.save(update_fields=["registered_at", "registration_reason"])
    audit(actor, "absence.register", decision, reason=reason)
    notify(decision.case.attempt.enrollment.student.user, "Зарегистрировано согласованное академическое решение", reverse("absence-case", args=[decision.case_id]))


@transaction.atomic
def record_non_admission(actor, enrollment, note, repeat_course=False):
    m.Offering.objects.select_for_update().get(pk=enrollment.offering_id)
    require(manages(actor, enrollment.offering))
    rating = official_rating(enrollment)
    if rating is None or rating >= ADMISSION:
        raise ValidationError("Нужен утверждённый РД ниже 50.")
    record, _ = m.NonAdmissionRecord.objects.update_or_create(enrollment=enrollment, defaults={"note": note, "actor": actor, "rating": rating, "repeat_course": repeat_course})
    audit(actor, "exam.non_admission", record, after={"rating": str(rating), "repeat_course": repeat_course}, reason=note)
    notify(enrollment.student.user, "Кафедра зарегистрировала действия по недопуску", reverse("exams"))
