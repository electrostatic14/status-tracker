from dataclasses import dataclass

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import UserCreationForm
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.forms import modelform_factory
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render

from . import models as m
from .access import audit, departments, require, roles
from .common import form_page


@dataclass(frozen=True)
class Section:
    model: type
    label: str
    scope: str
    fields: tuple


ACADEMIC = {
    "programs": Section(m.Program, "Образовательные программы", "department", ("department", "code", "name", "active")),
    "plans": Section(m.StudyPlan, "Учебные планы", "program__department", ("program", "discipline", "term")),
    "semesters": Section(m.Semester, "Семестры", "department", ("department", "year", "name", "number", "starts", "ends", "weeks_count", "rk1_end")),
    "weeks": Section(m.AcademicWeek, "Учебные недели", "semester__department", ("semester", "number", "starts", "ends")),
    "disciplines": Section(m.Discipline, "Дисциплины", "department", ("department", "code", "name", "credits", "description", "syllabus", "active")),
    "groups": Section(m.AcademicGroup, "Академические группы", "program__department", ("program", "name", "active")),
    "students": Section(m.StudentProfile, "Профили студентов", "department", ("user", "department", "code", "active")),
    "staff": Section(m.StaffProfile, "Профили сотрудников", "department", ("user", "department", "position")),
    "membership": Section(m.GroupMembership, "История групп", "group__program__department", ("student", "group", "starts", "ends")),
    "offerings": Section(m.Offering, "Потоки", "semester__department", ("semester", "discipline", "code", "active")),
    "enrollments": Section(m.Enrollment, "Зачисления и повторное изучение", "offering__semester__department", ("offering", "student", "group", "previous", "active")),
    "teaching": Section(m.TeachingAssignment, "Назначения преподавателей", "offering__semester__department", ("offering", "staff", "lesson_type", "active")),
}
TECHNICAL = {
    "departments": Section(m.Department, "Кафедры", "", ("code", "name", "active")),
    "years": Section(m.AcademicYear, "Учебные годы", "", ("name",)),
    "roles": Section(m.RoleAssignment, "Назначение ролей", "", ("user", "role", "department", "group")),
}

FK_SCOPE = {
    m.Department: "pk", m.Program: "department", m.Semester: "department",
    m.AcademicWeek: "semester__department", m.Discipline: "department",
    m.AcademicGroup: "program__department", m.StudentProfile: "department",
    m.StaffProfile: "department", m.Offering: "semester__department",
    m.Enrollment: "offering__semester__department",
}

IMMUTABLE_FIELDS = {
    m.Program: ("department",), m.StudyPlan: ("program", "discipline", "term"),
    m.Semester: ("department", "year", "number"), m.Offering: ("semester", "discipline"),
    m.AcademicWeek: ("semester",), m.Discipline: ("department",),
    m.AcademicGroup: ("program",), m.StudentProfile: ("user", "department"),
    m.StaffProfile: ("user", "department"), m.GroupMembership: ("student", "group", "starts"),
    m.Enrollment: ("offering", "student", "group", "previous"),
    m.TeachingAssignment: ("offering", "staff", "lesson_type"),
}


@login_required
def catalog(request, section=None, pk=None, edit=False, technical=False):
    require((m.Role.TECH if technical else m.Role.DEPARTMENT) in roles(request.user))
    sections = TECHNICAL if technical else ACADEMIC
    index = "technical" if technical else "catalog"
    entry_route = "technical-section" if technical else "catalog-section"
    if not section:
        return render(request, "campus/catalog.html", {"title": "Администрирование" if technical else "Учебная организация",
                      "sections": sections, "entry_route": entry_route, "technical": technical})
    if section not in sections:
        raise Http404
    spec = sections[section]
    queryset = spec.model.objects.all()
    owned = departments(request.user)
    if spec.scope:
        queryset = queryset.filter(**{spec.scope + "__in": owned})
    if not edit:
        return render(request, "campus/catalog_list.html", {"title": spec.label, "entries": queryset,
                      "enabled": "active" in spec.fields, "section": section, "index": index,
                      "edit_route": "technical-edit" if technical else "catalog-edit",
                      "create_route": "technical-create" if technical else "catalog-create",
                      "revoke": technical and section == "roles"})

    with transaction.atomic():
        instance = get_object_or_404(queryset.select_for_update(), pk=pk) if pk else None
        field_names = [name for name in spec.fields if not instance or name not in IMMUTABLE_FIELDS.get(spec.model, ())]
        widgets = {field.name: forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}) for field in spec.model._meta.fields
                   if isinstance(field, models.DateField) and field.name in field_names}
        form_class = modelform_factory(spec.model, fields=field_names, widgets=widgets)
        form = form_class(request.POST or None, instance=instance)
        for name, field in form.fields.items():
            if technical or not isinstance(field, forms.ModelChoiceField):
                continue
            related = field.queryset.model
            if related in FK_SCOPE:
                field.queryset = field.queryset.filter(**{FK_SCOPE[related] + "__in": owned})
            if name == "user":
                student = spec.model is m.StudentProfile
                assigned = m.RoleAssignment.objects.filter(role=m.Role.STUDENT if student else m.Role.TEACHER).values("user_id")
                if not student:
                    assigned = m.RoleAssignment.objects.filter(role__in=[m.Role.TEACHER, m.Role.EXAMINER, m.Role.DEPARTMENT]).values("user_id")
                field.queryset = field.queryset.filter(pk__in=assigned, is_superuser=False, is_active=True)
                field.queryset = field.queryset.filter(**{("studentprofile" if student else "staffprofile") + "__isnull": True})
        if request.method == "POST" and form.is_valid():
            try:
                with transaction.atomic():
                    entry = form.save(commit=False)
                    entry.full_clean()
                    entry.save()
                    audit(request.user, "catalog.edit" if pk else "catalog.create", entry)
            except ValidationError as error:
                form.add_error(None, error.messages)
            except IntegrityError:
                form.add_error(None, "Запись конфликтует с уже существующими данными.")
            else:
                messages.success(request, "Запись сохранена.")
                return redirect(entry_route, section)
    return form_page(request, spec.label, form, introduction=str(instance) if instance else "Новая запись")


class AccountForm(UserCreationForm):
    class Meta(UserCreationForm.Meta):
        model = get_user_model()
        fields = ("username", "first_name", "last_name")


@login_required
def accounts(request):
    require(m.Role.TECH in roles(request.user))
    form = AccountForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            user = form.save()
            audit(request.user, "account.create", user)
        messages.success(request, "Аккаунт создан. Назначьте системную роль.")
        return redirect("technical-section", "roles")
    return form_page(request, "Новый аккаунт", form, introduction="После создания назначьте пользователю роль.")


@login_required
def audit_log(request):
    require(m.Role.TECH in roles(request.user))
    return render(request, "campus/audit.html", {"title": "Журнал аудита", "events": m.AuditEvent.objects.select_related("actor")[:150]})


@login_required
def revoke_role(request, pk):
    require(m.Role.TECH in roles(request.user))
    entry = get_object_or_404(m.RoleAssignment, pk=pk)
    if request.method == "POST":
        with transaction.atomic():
            entry = get_object_or_404(m.RoleAssignment.objects.select_for_update(), pk=pk)
            require(entry.user_id != request.user.pk or entry.role != m.Role.TECH)
            audit(request.user, "role.revoke", entry, before={"user": entry.user_id, "role": entry.role})
            entry.delete()
        messages.success(request, "Роль отозвана.")
        return redirect("technical-section", "roles")
    return form_page(request, "Отозвать роль", forms.Form(), introduction=str(entry), submit_label="Отозвать")


@login_required
def home(request):
    from .dashboard import dashboard
    return dashboard(request)
