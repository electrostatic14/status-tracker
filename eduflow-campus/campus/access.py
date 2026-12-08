from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db.models import Q

from .models import Enrollment, Offering, Role, RoleAssignment


def roles(user):
    if not user.is_authenticated:
        return set()
    if not hasattr(user, "_campus_roles"):
        user._campus_roles = set(RoleAssignment.objects.filter(user=user).values_list("role", flat=True))
    return user._campus_roles


def require(condition):
    if not condition:
        raise PermissionDenied


def departments(user):
    return RoleAssignment.objects.filter(user=user, role=Role.DEPARTMENT).values("department_id")


def dean_groups(user):
    return RoleAssignment.objects.filter(user=user, role=Role.DEAN).values("group_id")


def teaches(user, offering):
    return Role.TEACHER in roles(user) and offering.teachingassignment_set.filter(staff__user=user, active=True).exists()


def manages(user, offering):
    return offering.semester.department_id in departments(user).values_list("department_id", flat=True)


def own_enrollments(user):
    return Enrollment.objects.filter(student__user=user) if Role.STUDENT in roles(user) else Enrollment.objects.none()


def visible_offerings(user):
    active_roles = roles(user)
    scope = Q(semester__department_id__in=departments(user))
    if Role.STUDENT in active_roles:
        scope |= Q(enrollment__student__user=user)
    if Role.TEACHER in active_roles:
        scope |= Q(teachingassignment__staff__user=user, teachingassignment__active=True)
    if Role.EXAMINER in active_roles:
        scope |= Q(examsession__examiner__user=user)
    if Role.DEAN in active_roles:
        scope |= Q(enrollment__group_id__in=dean_groups(user))
    return Offering.objects.filter(scope).distinct().select_related("discipline", "semester")


def visible_enrollments(user, offering):
    return Enrollment.objects.filter(offering=offering).filter(
        Q(pk__in=own_enrollments(user)) | Q(group_id__in=dean_groups(user))
        | Q(offering__semester__department_id__in=departments(user))
        | (Q(offering__teachingassignment__staff__user=user, offering__teachingassignment__active=True)
           if Role.TEACHER in roles(user) else Q(pk__in=[]))
    ).distinct().select_related("student__user", "group", "offering__semester", "offering__discipline")


def audit(actor, action, obj, *, before=None, after=None, reason=""):
    from .models import AuditEvent

    AuditEvent.objects.create(actor=actor, action=action, target=f"{obj._meta.model_name}:{obj.pk}",
                              before=before or {}, after=after or {}, reason=reason[:300])


def notify(recipient, message, url=""):
    from .models import Notification

    Notification.objects.create(recipient=recipient, text=message, url=url)


STUDENT_NAV = [
    ("home", "Главная", "home"), ("journal", "Электронный журнал", "book"),
    ("ratings", "Рейтинги", "chart"), ("schedule", "Расписание", "clock"),
    ("calendar", "Учебный календарь", "calendar"), ("courses", "Дисциплины", "layers"),
    ("assignments", "Задания", "check"), ("exams", "Экзамены", "award"),
]


def navigation(request):
    user = request.user
    active_roles = roles(user)
    items = []
    if user.is_authenticated:
        items.append(STUDENT_NAV[0])
        if active_roles & {Role.STUDENT, Role.TEACHER, Role.DEAN, Role.DEPARTMENT}:
            items.append(STUDENT_NAV[1])
        if Role.STUDENT in active_roles:
            items.append(STUDENT_NAV[2])
        if active_roles & {Role.STUDENT, Role.TEACHER, Role.DEPARTMENT}:
            items.extend(STUDENT_NAV[3:7])
        if active_roles & {Role.STUDENT, Role.EXAMINER, Role.DEPARTMENT, Role.DIRECTOR}:
            items.append(STUDENT_NAV[7])
        if Role.DEPARTMENT in active_roles:
            items.append(("catalog", "Учебная организация", "layers"))
        if active_roles & {Role.TEACHER, Role.DEAN}:
            items.append(("unlocks", "Открытие журнала", "key"))
        if Role.TECH in active_roles:
            items.append(("technical", "Администрирование", "settings"))
    preference = getattr(request, "campus_preference", None)
    labels = [label for code, label in Role.choices if code in active_roles]
    return {"nav_items": items, "student_nav": Role.STUDENT in active_roles, "role_labels": labels,
            "campus_name": settings.CAMPUS_NAME, "campus_description": settings.CAMPUS_DESCRIPTION,
            "theme": preference.theme if preference else "light",
            "unread_count": user.notification_set.filter(read_at__isnull=True).count() if user.is_authenticated else 0}
