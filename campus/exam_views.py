from django import forms
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.shortcuts import get_object_or_404, render
from django.urls import path
from django.utils import timezone

from . import exam_service as service, models as m
from .access import departments, manages, own_enrollments, require, roles
from .common import apply_action, form_page


def sessions(user):
    scope = Q(offering__semester__department_id__in=departments(user))
    if m.Role.EXAMINER in roles(user):
        scope |= Q(examiner__user=user)
    return m.ExamSession.objects.filter(scope).select_related("offering__discipline", "offering__semester", "examiner__user")


def exam_summary(enrollment):
    rating = service.official_rating(enrollment)
    attempts = list(enrollment.examattempt_set.select_related("session").all())
    current = next((attempt for attempt in reversed(attempts) if not attempt.cancelled_at), None)
    return {"enrollment": enrollment, "rd": rating, "attempts": attempts, "current": current,
            "eligible": rating is not None and rating >= service.ADMISSION,
            "can_pref": enrollment.active and enrollment.offering.semester.starts <= timezone.localdate() <= enrollment.offering.semester.ends
                        and not (current and current.kind == m.ExamAttempt.Kind.AUTO),
            "consent": service.preference_for(enrollment)}


@login_required
def exams(request):
    actor = request.user
    active_roles = roles(actor)
    managed = m.Offering.objects.filter(semester__department_id__in=departments(actor)).select_related("discipline", "semester")
    own = own_enrollments(actor).select_related("offering__discipline", "offering__semester", "student__user")
    cases = m.AbsenceCase.objects.filter(attempt__enrollment__offering__semester__department_id__in=departments(actor))
    if m.Role.DIRECTOR in active_roles:
        cases = cases | m.AbsenceCase.objects.filter(academicdecision__kind=m.AcademicDecision.Kind.EXPULSION)
    return render(request, "campus/exams.html", {"title": "Экзамены", "sessions": sessions(actor), "managed": managed,
                  "students": [exam_summary(row) for row in own], "cases": cases.select_related("attempt__enrollment__student__user",
                  "attempt__enrollment__offering__discipline", "academicdecision")})


@login_required
def session_view(request, pk):
    session = get_object_or_404(sessions(request.user), pk=pk)
    roster = session.offering.enrollment_set.select_related("offering__semester", "offering__discipline", "student__user")
    if session.enrollment_id:
        roster = roster.filter(pk=session.enrollment_id)
    rows = []
    for enrollment in roster:
        info = exam_summary(enrollment)
        info["rk1"], info["rk2"] = [p.value if p.approved else None for p in
                                    (service.period_result(enrollment, 1), service.period_result(enrollment, 2))]
        info["attempt"] = next((a for a in reversed(info["attempts"]) if a.session_id == session.pk and not a.cancelled_at), None)
        rows.append(info)
    return render(request, "campus/exam_session.html", {"title": "Экзаменационная ведомость", "session": session, "rows": rows,
                  "can_exam": service.examiner_for(request.user, session), "manager": manages(request.user, session.offering)})


class ExamDateForm(forms.Form):
    examiner = forms.ModelChoiceField(label="Экзаменатор", queryset=m.StaffProfile.objects.none())
    starts_at = forms.DateTimeField(label="Начало (Алматы)", widget=forms.DateTimeInput(attrs={"type": "datetime-local"}))
    location = forms.CharField(label="Аудитория", max_length=100, required=False)


@login_required
def schedule_exam(request, offering_id=None, enrollment_id=None, kind="regular"):
    enrollment = get_object_or_404(m.Enrollment, pk=enrollment_id) if enrollment_id else None
    offering = enrollment.offering if enrollment else get_object_or_404(m.Offering, pk=offering_id)
    require(manages(request.user, offering))
    form = ExamDateForm(request.POST or None)
    form.fields["examiner"].queryset = m.StaffProfile.objects.filter(department=offering.semester.department,
                                                                    user__roleassignment__role=m.Role.EXAMINER).distinct()
    response = apply_action(request, form, lambda **values: service.create_session(
        request.user, offering, **values, enrollment=enrollment, kind=kind), "exams")
    return response or form_page(request, dict(m.ExamSession.Kind.choices)[kind], form, introduction=str(enrollment or offering))


class AttemptForm(forms.Form):
    kind = forms.ChoiceField(label="Тип результата", choices=m.ExamAttempt.Kind.choices)
    exam_score = forms.DecimalField(label="Балл за фактический экзамен", min_value=0, max_value=100, decimal_places=2, required=False)


@login_required
def attempt_create(request, pk, enrollment_id):
    session = get_object_or_404(sessions(request.user), pk=pk)
    enrollment = get_object_or_404(m.Enrollment, pk=enrollment_id, offering=session.offering)
    service.validate_target(request.user, session, enrollment)
    form = AttemptForm(request.POST or None)
    selected = request.GET.get("kind", "score")
    allowed = [(key, label) for key, label in m.ExamAttempt.Kind.choices if key != "auto" or
               (session.kind == "regular" and service.preference_for(enrollment)["effective"])
               or request.method == "POST"]
    form.fields["kind"].choices = allowed
    form.initial["kind"] = selected if selected in dict(allowed) else "score"
    response = apply_action(request, form, lambda **values: service.record_attempt(request.user, session, enrollment, **values),
                            "exam-session", pk)
    return response or form_page(request, "Результат экзамена", form, introduction=str(enrollment))


class ReasonForm(forms.Form):
    reason = forms.CharField(label="Основание", max_length=300, widget=forms.Textarea(attrs={"rows": 3}))


class NoteForm(forms.Form):
    repeat_course = forms.BooleanField(label="Назначить повторное изучение (F)", required=False)
    note = forms.CharField(label="Дальнейшие действия", max_length=300, widget=forms.Textarea(attrs={"rows": 3}))


@login_required
def attempt_action(request, pk, action):
    item = get_object_or_404(m.ExamAttempt.objects.select_related("session__examiner", "enrollment__offering__semester"), pk=pk)
    actor = request.user
    if action == "approve":
        require(service.examiner_for(actor, item.session))
        title, label = "Утвердить результат", "Утвердить"
        form = forms.Form(request.POST or None)
        handler = lambda: service.approve_attempt(actor, item)
    else:
        require(manages(actor, item.enrollment.offering))
        title, label = "Пересчитать итог", "Пересчитать"
        form = ReasonForm(request.POST or None)
        handler = lambda **values: service.recalculate(actor, item, **values)
    response = apply_action(request, form, handler, "exam-session", item.session_id)
    return response or form_page(request, title, form, introduction=str(item.enrollment), submit_label=label)


@login_required
def close_view(request, pk):
    item = get_object_or_404(sessions(request.user), pk=pk)
    require(service.examiner_for(request.user, item))
    form = forms.Form(request.POST or None)
    return apply_action(request, form, lambda: service.close_session(request.user, item), "exam-session", pk) or form_page(
        request, "Закрыть ведомость", form, introduction="После закрытия обычный ввод результатов и отмена автомата недоступны.",
        submit_label="Закрыть ведомость")


class ChoiceForm(forms.Form):
    choice = forms.ChoiceField(label="Предпочтение для дисциплины", choices=m.AutoPreference.Choice.choices)


@login_required
def preference_view(request, pk):
    enrollment = get_object_or_404(own_enrollments(request.user), pk=pk)
    form = ChoiceForm(request.POST or None, initial={"choice": service.preference_for(enrollment)["choice"]})
    return apply_action(request, form, lambda **values: service.set_auto_preference(request.user, enrollment, **values), "exams") or form_page(
        request, "Выбор автомата", form, introduction=str(enrollment.offering))


class ApprovalForm(forms.Form):
    approved = forms.TypedChoiceField(label="Решение", choices=[("yes", "Одобрить"), ("no", "Отклонить")], coerce=lambda value: value == "yes")
    comment = forms.CharField(label="Комментарий", max_length=300)


@login_required
def auto_cancel(request, pk, decide=False):
    attempt = get_object_or_404(m.ExamAttempt, pk=pk)
    if decide:
        require(service.examiner_for(request.user, attempt.session) or manages(request.user, attempt.enrollment.offering))
        item = get_object_or_404(m.AutoCancellation, attempt=attempt)
        form = ApprovalForm(request.POST or None)
        response = apply_action(request, form, lambda **values: service.decide_cancel_auto(request.user, item, **values),
                                "exam-session", attempt.session_id)
        return response or form_page(request, "Рассмотреть отмену автомата", form, introduction=item.reason)
    require(own_enrollments(request.user).filter(pk=attempt.enrollment_id).exists())
    form = ReasonForm(request.POST or None)
    return apply_action(request, form, lambda **values: service.request_cancel_auto(request.user, attempt, **values), "exams") or form_page(
        request, "Запрос отмены автомата", form, introduction=str(attempt.enrollment.offering))


class ExplanationForm(forms.Form):
    explanation = forms.CharField(label="Объяснение", max_length=1500, widget=forms.Textarea(attrs={"rows": 5}))


class AbsenceDecisionForm(ReasonForm):
    kind = forms.ChoiceField(label="Решение кафедры", choices=m.AcademicDecision.Kind.choices)


@login_required
def absence_view(request, pk, action=None):
    case = get_object_or_404(m.AbsenceCase, pk=pk)
    enrollment = case.attempt.enrollment
    decision = m.AcademicDecision.objects.filter(case=case).first()
    approval = m.DecisionApproval.objects.filter(decision=decision).first() if decision else None
    own = own_enrollments(request.user).filter(pk=enrollment.pk).exists()
    manager = manages(request.user, enrollment.offering)
    director = m.Role.DIRECTOR in roles(request.user) and bool(decision and decision.kind == m.AcademicDecision.Kind.EXPULSION)
    require(own or manager or director)
    if not action:
        return render(request, "campus/absence.html", {"title": "Экзаменационная неявка", "case": case, "enrollment": enrollment,
                      "own": own, "manager": manager, "director": director, "decision": decision, "approval": approval})
    if action == "explain":
        require(own)
        form, title = ExplanationForm(request.POST or None, initial={"explanation": case.explanation}), "Объяснение по неявке"
        callback = lambda **values: service.explain_absence(request.user, case, **values)
    elif action == "decide":
        require(manager)
        form, title = AbsenceDecisionForm(request.POST or None), "Решение кафедры"
        callback = lambda **values: service.decide_absence(request.user, case, **values)
    elif action == "approve":
        require(director)
        form, title = ApprovalForm(request.POST or None), "Согласование директора"
        callback = lambda **values: service.approve_expulsion(request.user, decision, **values)
    else:
        require(manager and decision)
        form, title = ReasonForm(request.POST or None), "Регистрация решения"
        callback = lambda **values: service.register_expulsion(request.user, decision, **values)
    return apply_action(request, form, callback, "absence-case", pk) or form_page(request, title, form, introduction=str(enrollment))


@login_required
def non_admit(request, pk):
    row = get_object_or_404(m.Enrollment, pk=pk)
    require(manages(request.user, row.offering))
    form = NoteForm(request.POST or None)
    return apply_action(request, form, lambda **values: service.record_non_admission(request.user, row, **values), "exams") or form_page(
        request, "Решение по недопуску", form, introduction=str(row))


urlpatterns = [
    path("exams/", exams, name="exams"),
    path("exams/session/<int:pk>/", session_view, name="exam-session"),
    path("exams/session/<int:pk>/close/", close_view, name="exam-close"),
    path("exams/session/<int:pk>/student/<int:enrollment_id>/", attempt_create, name="exam-record"),
    path("exams/stream/<int:offering_id>/new/", schedule_exam, name="exam-schedule"),
    path("exams/student/<int:enrollment_id>/retake/", schedule_exam, {"kind": "retake"}, name="exam-retake"),
    path("exams/student/<int:enrollment_id>/deferred/", schedule_exam, {"kind": "deferred"}, name="exam-deferred"),
    path("exams/student/<int:pk>/preference/", preference_view, name="exam-preference"),
    path("exams/student/<int:pk>/non-admit/", non_admit, name="exam-non-admit"),
    path("exams/attempt/<int:pk>/approve/", attempt_action, {"action": "approve"}, name="exam-approve"),
    path("exams/attempt/<int:pk>/recalculate/", attempt_action, {"action": "recalculate"}, name="exam-recalculate"),
    path("exams/attempt/<int:pk>/cancel/", auto_cancel, name="auto-cancel"),
    path("exams/attempt/<int:pk>/cancel/decide/", auto_cancel, {"decide": True}, name="auto-decide"),
    path("exams/absence/<int:pk>/", absence_view, name="absence-case"),
    path("exams/absence/<int:pk>/explain/", absence_view, {"action": "explain"}, name="absence-explain"),
    path("exams/absence/<int:pk>/decide/", absence_view, {"action": "decide"}, name="absence-decide"),
    path("exams/absence/<int:pk>/approve/", absence_view, {"action": "approve"}, name="absence-approve"),
    path("exams/absence/<int:pk>/register/", absence_view, {"action": "register"}, name="absence-register"),
]
