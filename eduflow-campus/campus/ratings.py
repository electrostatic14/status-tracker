from collections import defaultdict

from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, render
from django.urls import path
from django.utils import timezone

from .access import own_enrollments
from .grading import mean, period_result, rounded
from .models import Enrollment


def discipline_score(enrollment, final=False):
    if final:
        attempt = enrollment.examattempt_set.filter(approved_at__isnull=False, cancelled_at__isnull=True).last()
        return (attempt.final, 1) if attempt and not attempt.needs_recalculation and attempt.final is not None else (None, 0)
    available = [result.value for result in (period_result(enrollment, 1), period_result(enrollment, 2)) if result.value is not None]
    return (rounded(mean(available)), len(available)) if available else (None, 0)


def ranking(anchor, scope, final=False):
    qs = Enrollment.objects.filter(offering__semester=anchor.offering.semester).select_related("offering__semester", "student")
    if scope == "stream":
        qs = qs.filter(offering=anchor.offering)
    else:
        qs = qs.filter(group=anchor.group)
        if scope == "discipline":
            qs = qs.filter(offering__discipline=anchor.offering.discipline)
    grouped = defaultdict(dict)
    for row in qs.order_by("pk"):
        score, count = discipline_score(row, final)
        if score is not None:
            grouped[row.student_id][row.offering.discipline_id] = (score, count)
    data = [(student, rounded(mean([score for score, _ in entries.values()])), len(entries),
             sum(count for _, count in entries.values())) for student, entries in grouped.items()]
    result = []
    place = 0
    previous = None
    for index, (student, score, disciplines, periods) in enumerate(sorted(data, key=lambda row: (-row[1], row[0])), 1):
        if score != previous:
            place = index
        previous = score
        own = student == anchor.student_id
        result.append((place, "Вы" if own else f"Участник {student:04d}", score, disciplines, periods, own))
    return result


@login_required
def ratings(request):
    own = own_enrollments(request.user).select_related("offering__discipline", "offering__semester", "group")
    identifier = request.GET.get("enrollment")
    anchor = get_object_or_404(own, pk=identifier) if identifier and identifier.isdigit() else own.first()
    scope = request.GET.get("scope", "group")
    if scope not in ("group", "stream", "discipline"):
        scope = "group"
    can_final = anchor and timezone.localdate() > anchor.offering.semester.ends
    final = bool(can_final and request.GET.get("final") == "1")
    rows = ranking(anchor, scope, final) if anchor else []
    return render(request, "campus/ratings.html", {"title": "Рейтинги", "anchor": anchor, "own": own, "scope": scope,
                  "rows": rows, "current": next((r for r in rows if r[-1]), None), "can_final": can_final, "final": final,
                  "scopes": [("group", "Академическая группа"), ("stream", "Учебный поток"), ("discipline", "Дисциплина в группе")]})


urlpatterns = [path("ratings/", ratings, name="ratings")]
