from pathlib import Path

from django import forms
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, render
from django.urls import path
from django.utils import timezone

from . import learning as service, models as m
from .access import own_enrollments, require, teaches, visible_offerings
from .common import apply_action, form_page

DATETIME = {"type": "datetime-local", "step": "60"}
DATETIME_FORMAT = "%Y-%m-%dT%H:%M"


def course_for(actor, pk):
    offering = get_object_or_404(visible_offerings(actor), pk=pk)
    require(service.material_access(actor, offering) or service.enrolled(actor, offering))
    return offering


def learning_offerings(actor):
    return [item for item in visible_offerings(actor) if service.material_access(actor, item) or service.enrolled(actor, item)]


@login_required
def courses(request, pk=None):
    if not pk:
        return render(request, "campus/courses.html", {"title": "Дисциплины", "courses": learning_offerings(request.user)})
    actor = request.user
    offering = course_for(actor, pk)
    staff = service.material_access(actor, offering)
    materials = offering.coursematerial_set.select_related("week")
    if not staff:
        materials = materials.filter(published_at__lte=timezone.now())
    own = own_enrollments(actor).filter(offering=offering).first()
    return render(request, "campus/course.html", {"title": offering.discipline.name, "offering": offering, "own": own,
                  "materials": materials, "assignments": offering.assignment_set.all(), "edit": teaches(actor, offering),
                  "teaching": offering.teachingassignment_set.filter(active=True).select_related("staff__user")})


class MaterialForm(forms.Form):
    week = forms.ModelChoiceField(label="Учебная неделя", queryset=m.AcademicWeek.objects.none())
    title = forms.CharField(label="Тема", max_length=140)
    body = forms.CharField(label="Описание", required=False, widget=forms.Textarea(attrs={"rows": 5}))
    link = forms.URLField(label="Ссылка", required=False)
    file = forms.FileField(label="Вложение", required=False, help_text="Один файл PDF, PNG, JPG или TXT, до 15 МБ.")
    published = forms.BooleanField(label="Опубликовать", required=False)

    def clean(self):
        data = super().clean()
        service.validate_file(self)
        return data


@login_required
def material_form(request, offering_id, pk=None):
    offering = course_for(request.user, offering_id)
    require(teaches(request.user, offering))
    item = get_object_or_404(m.CourseMaterial, pk=pk, offering=offering) if pk else None
    initial = {"week": item.week, "title": item.title, "body": item.body, "link": item.link,
               "published": bool(item.published_at)} if item else {}
    form = MaterialForm(request.POST or None, request.FILES or None, initial=initial)
    form.fields["week"].queryset = offering.semester.academicweek_set.all()
    response = apply_action(request, form, lambda **values: service.save_material(request.user, offering, item, **values), "course", offering_id)
    return response or form_page(request, "Материал дисциплины", form, introduction=str(offering))


class AssignmentForm(forms.ModelForm):
    class Meta:
        model = m.Assignment
        fields = ("week", "title", "category", "instructions", "format", "starts_at", "due_at", "maximum", "allow_late", "slot")
        widgets = {"starts_at": forms.DateTimeInput(format=DATETIME_FORMAT, attrs=DATETIME),
                   "due_at": forms.DateTimeInput(format=DATETIME_FORMAT, attrs=DATETIME),
                   "instructions": forms.Textarea(attrs={"rows": 5})}


@login_required
def assignment_form(request, offering_id, pk=None):
    offering = course_for(request.user, offering_id)
    require(teaches(request.user, offering))
    item = get_object_or_404(m.Assignment, pk=pk, offering=offering) if pk else None
    form = AssignmentForm(request.POST or None, instance=item)
    form.fields["week"].queryset = offering.semester.academicweek_set.all()
    form.fields["slot"].queryset = m.AssessmentSlot.objects.filter(offering=offering)
    response = apply_action(request, form, lambda **values: service.save_assignment(request.user, offering, item, **values),
                            "assignment" if item else "course", item.pk if item else offering_id)
    return response or form_page(request, "Настройки задания" if item else "Новое задание", form, introduction=str(offering))


@login_required
def assignments(request):
    actor = request.user
    qs = m.Assignment.objects.filter(offering__in=learning_offerings(actor)).select_related("offering__discipline")
    own = {row.offering_id: row for row in own_enrollments(actor)}
    rows = []
    for item in qs:
        enrollment = own.get(item.offering_id)
        latest = item.submission_set.filter(enrollment=enrollment).last() if enrollment else None
        state = service.assignment_state(item, latest, timezone.now()) if enrollment else "Приём работ"
        rows.append((item, state))
    return render(request, "campus/assignments.html", {"title": "Задания", "rows": rows})


@login_required
def assignment_detail(request, pk):
    actor = request.user
    item = get_object_or_404(m.Assignment.objects.select_related("offering__discipline", "week", "slot"), pk=pk)
    course_for(actor, item.offering_id)
    teaching = teaches(actor, item.offering)
    own = own_enrollments(actor).filter(offering=item.offering).first()
    versions = item.submission_set.filter(enrollment=own).prefetch_related("feedback") if own else []
    latest = versions.last() if own else None
    now = timezone.now()
    roster = []
    if teaching:
        for enrollment in item.offering.enrollment_set.select_related("student__user"):
            submitted = item.submission_set.filter(enrollment=enrollment).last()
            roster.append((enrollment, submitted, service.assignment_state(item, submitted, now)))
    return render(request, "campus/assignment.html", {"title": item.title, "item": item, "edit": teaching, "versions": versions,
                  "own": own, "state": service.assignment_state(item, latest, now), "roster": roster,
                  "can_submit": own and service.submission_allowed(item, own, latest, now)})


class SubmitForm(forms.Form):
    text = forms.CharField(label="Ответ", max_length=8000, widget=forms.Textarea(attrs={"rows": 7}))
    link = forms.URLField(label="Ссылка")
    file = forms.FileField(label="Файл", help_text="Один файл PDF, PNG, JPG или TXT, до 15 МБ.")

    def __init__(self, format, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in tuple(self.fields):
            if name != format:
                del self.fields[name]

    def clean(self):
        data = super().clean()
        service.validate_file(self)
        return data


@login_required
def submit_view(request, pk):
    item = get_object_or_404(m.Assignment, pk=pk)
    enrollment = get_object_or_404(own_enrollments(request.user), offering=item.offering)
    form = SubmitForm(item.format, request.POST or None, request.FILES or None)
    response = apply_action(request, form, lambda **values: service.submit(request.user, item, enrollment, **values), "assignment", pk)
    return response or form_page(request, "Сдать работу", form, introduction=item.title, submit_label="Отправить")


class FeedbackForm(forms.Form):
    value = forms.DecimalField(label="Балл", min_value=0, max_value=100, decimal_places=2, required=False)
    comment = forms.CharField(label="Комментарий", max_length=2000, widget=forms.Textarea(attrs={"rows": 4}))
    revision = forms.BooleanField(label="Вернуть на доработку", required=False)
    transfer = forms.BooleanField(label="Перенести в журнал", required=False,
                                  help_text="Балл делится на максимум и умножается на 100. При закрытой неделе сохранится только проверка.")


@login_required
def submission_view(request, pk):
    item = get_object_or_404(m.Submission.objects.select_related("assignment__offering", "enrollment__student__user"), pk=pk)
    actor = request.user
    require(service.submission_access(actor, item))
    editor = teaches(actor, item.assignment.offering)
    require(request.method != "POST" or editor)
    versions = item.assignment.submission_set.filter(enrollment=item.enrollment)
    edit = editor and versions.last().pk == item.pk
    require(request.method != "POST" or edit)
    last = item.feedback.last()
    form = FeedbackForm(request.POST or None, initial={"value": last.value, "comment": last.comment, "revision": last.revision} if last else None)
    if edit:
        form.fields["value"].widget.attrs["max"] = item.assignment.maximum
        response = apply_action(request, form, lambda **values: service.review(actor, item, **values), "submission", pk)
        if response:
            return response
    return render(request, "campus/submission.html", {"title": "Сданная работа", "item": item, "form": form if edit else None,
                  "versions": versions, "feedback": item.feedback.all()})


@login_required
def download(request, pk, material=False):
    actor = request.user
    if material:
        item = get_object_or_404(m.CourseMaterial, pk=pk)
        staff = service.material_access(actor, item.offering)
        require(staff or (service.enrolled(actor, item.offering) and item.published_at and item.published_at <= timezone.now()))
    else:
        item = get_object_or_404(m.Submission, pk=pk)
        require(service.submission_access(actor, item))
    if not item.file:
        raise Http404
    try:
        file = item.file.open("rb")
    except FileNotFoundError as error:
        raise Http404 from error
    response = FileResponse(file, as_attachment=True, filename=item.file_label or Path(item.file.name).name,
                            content_type="application/octet-stream")
    response["Cache-Control"] = "private, no-store"
    return response


urlpatterns = [
    path("courses/", courses, name="courses"),
    path("courses/<int:pk>/", courses, name="course"),
    path("courses/<int:offering_id>/material/new/", material_form, name="material-new"),
    path("courses/<int:offering_id>/material/<int:pk>/", material_form, name="material-edit"),
    path("courses/<int:offering_id>/assignment/new/", assignment_form, name="assignment-new"),
    path("courses/<int:offering_id>/assignment/<int:pk>/", assignment_form, name="assignment-edit"),
    path("assignments/", assignments, name="assignments"),
    path("assignments/<int:pk>/", assignment_detail, name="assignment"),
    path("assignments/<int:pk>/submit/", submit_view, name="assignment-submit"),
    path("submissions/<int:pk>/", submission_view, name="submission"),
    path("files/material/<int:pk>/", download, {"material": True}, name="material-file"),
    path("files/submission/<int:pk>/", download, name="submission-file"),
]
