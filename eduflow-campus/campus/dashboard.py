from datetime import timedelta

from django.shortcuts import render
from django.utils import timezone

from . import models as m
from .access import own_enrollments, roles, teaches, visible_offerings
from .grading import admission, mean, period_result, rounded
from .learning import assignment_state
from .scheduling import calendar_events


def dashboard(request):
    actor = request.user
    active = roles(actor)
    today = timezone.localdate()
    now = timezone.now()
    offerings = visible_offerings(actor)
    semester = m.Semester.objects.filter(offering__in=offerings, starts__lte=today, ends__gte=today).order_by("-starts", "pk").first()
    context = {"title": "Главная", "semester": semester, "today": today, "is_student": m.Role.STUDENT in active,
               "notifications": actor.notification_set.all()[:3], "name": actor.first_name or actor.username,
               "group": None, "courses": [], "work": [], "rd_count": 0}
    if m.Role.STUDENT in active:
        enrollments = own_enrollments(actor).filter(offering__semester=semester, active=True).select_related(
            "offering__discipline", "offering__semester", "group")
        data = []
        values = []
        counters = []
        due = []
        for enrollment in enrollments:
            if not context["group"]:
                context["group"] = enrollment.group
            periods = [period_result(enrollment, number) for number in (1, 2)]
            available = [result.value for result in periods if result.value is not None]
            value = rounded(mean(available)) if available else None
            rd = admission(periods)
            data.append((enrollment, value, rd))
            if value is not None:
                values.append(value)
            if rd is not None:
                counters.append(rd)
            for item in enrollment.offering.assignment_set.filter(due_at__gte=now).select_related("offering__discipline"):
                latest = item.submission_set.filter(enrollment=enrollment).last()
                state = assignment_state(item, latest, now)
                if state in {"Не сдано", "На доработке"}:
                    due.append((item, state))
        for item, state in due:
            if item.due_at <= now + timedelta(days=2):
                m.Notification.objects.get_or_create(recipient=actor, text=f"Скоро дедлайн · {item.title}",
                                                     url=f"/assignments/{item.pk}/")
        context.update(courses=data, average=rounded(mean(values)) if values else None,
                       rd_count=len(counters), admitted_count=sum(value >= 50 for value in counters),
                       work=sorted(due, key=lambda row: row[0].due_at)[:3], work_total=len(due))
    if m.Role.TEACHER in active:
        assigned = [item for item in offerings if teaches(actor, item)]
        context["assigned"] = assigned
        upcoming = [(week.closes_at, item, week) for item in assigned for week in item.semester.academicweek_set.all()
                    if week.starts <= today and week.closes_at > now]
        context["closing"] = sorted(upcoming, key=lambda item: item[0])[:4]
    if active & {m.Role.STUDENT, m.Role.TEACHER, m.Role.DEPARTMENT}:
        context["lessons"] = [item for item in calendar_events(actor, today, today + timedelta(days=8), include_all=False)
                              if item.ends >= now][:4]
    return render(request, "campus/dashboard.html", context)
