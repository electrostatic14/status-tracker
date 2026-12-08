from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max, Q
from django.urls import reverse
from django.utils import timezone

from . import models as m
from .access import audit, dean_groups, manages, notify, require, teaches

ZERO = Decimal("0")
HUNDRED = Decimal("100")
ADMISSION = Decimal("50")


def rounded(value):
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def mean(values):
    return sum(values, ZERO) / len(values) if values else None


def weights_total(weights):
    if sum(weights, ZERO) != HUNDRED:
        raise ValidationError("Сумма веса активных категорий должна составлять 100%.")


def week_status(week, moment=None):
    moment = moment or timezone.now()
    date = moment.astimezone(m.ALMATY).date()
    if date < week.starts:
        return "Будущая"
    if moment >= week.closes_at:
        return "Закрыта"
    return "Льготный период" if date > week.ends else "Открыта"


def active_grant(actor, enrollment, week, moment):
    return m.UnlockGrant.objects.filter(
        enrollment=enrollment, request__offering_id=enrollment.offering_id,
        request__week=week, request__status=m.UnlockRequest.Status.APPROVED,
        expires_at__gt=moment, revoked_at__isnull=True,
    ).filter(Q(teacher=actor) | Q(teacher__isnull=True, request__teacher=actor)).order_by("-expires_at", "-pk").first()


class JournalClosed(ValidationError):
    pass


def grade_access(actor, enrollment, offering, week, moment):
    require(teaches(actor, offering) and enrollment.active and offering.active)
    if moment.astimezone(m.ALMATY).date() < week.starts:
        raise JournalClosed("Учебная неделя ещё не началась.")
    if moment >= week.closes_at:
        grant = active_grant(actor, enrollment, week, moment)
        if not grant:
            raise JournalClosed("Неделя закрыта. Запросите точечное разрешение деканата.")
        return grant
    return None


@transaction.atomic
def change_mark(actor, enrollment, slot, status, value=None, *, moment=None, source=""):
    offering = m.Offering.objects.select_for_update().get(pk=enrollment.offering_id)
    require(slot.offering_id == offering.pk)
    moment = moment or timezone.now()
    week = m.AcademicWeek.objects.get(pk=slot.week_id)
    grant = grade_access(actor, enrollment, offering, week, moment)
    mark = m.GradeMark.objects.filter(enrollment=enrollment, slot=slot).first()
    before = {"status": mark.status, "value": str(mark.value)} if mark else {}
    if status:
        mark = mark or m.GradeMark(enrollment=enrollment, slot=slot)
        mark.status, mark.value = status, value
        mark.full_clean()
        after = {"status": status, "value": str(value)}
        if before == after:
            return mark
        mark.save()
    else:
        if value is not None:
            raise ValidationError("У пустой отметки не может быть балла.")
        after = {}
        if not mark:
            return None
        mark.delete()
    reason = " ".join(part for part in [source, f"Разрешение #{grant.pk}" if grant else ""] if part)
    audit(actor, "grade.change", enrollment, before={"slot": slot.pk, **before},
          after={"slot": slot.pk, **after}, reason=reason)
    invalidate(actor, offering, periods=[week.period], enrollment=enrollment)
    notify(enrollment.student.user, f"Обновлена отметка · {offering.discipline}", reverse("journal-entry", args=[enrollment.pk]))
    return mark if status else None


def invalidate(actor, offering, *, periods=(1, 2), enrollment=None):
    results = m.PeriodResult.objects.filter(enrollment__offering=offering, period__in=periods, invalidated_at__isnull=True)
    if enrollment:
        results = results.filter(enrollment=enrollment)
    for result in results:
        result.invalidated_at = timezone.now()
        result.save(update_fields=["invalidated_at"])
        audit(actor, "period.reopen", result, before={"value": str(result.value)}, after={"state": "preliminary"})
    from .exam_service import flag_recalculation
    flag_recalculation(actor, offering, enrollment)


@transaction.atomic
def add_slot(actor, offering, **fields):
    offering = m.Offering.objects.select_for_update().get(pk=offering.pk)
    require(teaches(actor, offering) and offering.active)
    scheme = m.AssessmentScheme.objects.filter(offering=offering).first()
    if not scheme:
        raise ValidationError("Сначала настройте схему оценивания.")
    slot = m.AssessmentSlot(offering=offering, **fields)
    week = slot.week
    if timezone.now() >= week.closes_at:
        raise ValidationError("Новые позиции можно планировать только до закрытия недели.")
    qs = m.AssessmentSlot.objects.filter(offering=offering)
    if slot.kind == m.AssessmentSlot.Kind.CONTROL:
        if not scheme.control_weight:
            raise ValidationError("Для отдельной работы РК задайте её вес в схеме.")
        if qs.filter(kind=slot.kind, week__number__lte=week.semester.rk1_end if week.period == 1 else week.semester.weeks_count,
                     week__number__gt=0 if week.period == 1 else week.semester.rk1_end).exists():
            raise ValidationError("В этом периоде уже есть отдельная работа РК.")
    elif scheme.multiple:
        slot.position = (qs.filter(week=week, category=slot.category).aggregate(last=Max("position"))["last"] or 0) + 1
    slot.full_clean()
    slot.save()
    invalidate(actor, offering, periods=[week.period])
    audit(actor, "slot.create", slot)
    return slot


def scheme_snapshot(scheme):
    return {"multiple": scheme.multiple, "control_weight": str(scheme.control_weight),
            "categories": {c.name: str(c.weight) for c in scheme.categories.filter(active=True)}}


@transaction.atomic
def save_scheme(actor, offering, multiple, control_weight, categories, reason=""):
    offering = m.Offering.objects.select_for_update().get(pk=offering.pk)
    is_department = manages(actor, offering)
    require((is_department or teaches(actor, offering)) and offering.active)
    weights_total([weight for name, weight in categories])
    if len({name.casefold() for name, _ in categories}) != len(categories):
        raise ValidationError("Названия категорий должны различаться.")
    locked = m.GradeMark.objects.filter(enrollment__offering=offering).exists() or m.PeriodResult.objects.filter(
        enrollment__offering=offering).exists()
    if locked and not (is_department and reason.strip()):
        raise ValidationError("После начала оценивания изменение схемы требует основания кафедры.")
    scheme, created = m.AssessmentScheme.objects.get_or_create(offering=offering)
    before = {} if created else scheme_snapshot(scheme)
    if not multiple and m.AssessmentSlot.objects.filter(offering=offering, position__gt=1).exists():
        raise ValidationError("Есть недели с несколькими позициями. Сохраните режим нескольких отметок.")
    scheme.multiple, scheme.control_weight = multiple, control_weight
    scheme.full_clean()
    scheme.save()
    scheme.categories.exclude(name__in=[name for name, _ in categories]).update(active=False)
    for name, weight in categories:
        scheme.categories.update_or_create(name=name, defaults={"weight": weight, "active": True})
    after = scheme_snapshot(scheme)
    if before != after:
        invalidate(actor, offering)
        audit(actor, "scheme.change", scheme, before=before, after=after, reason=reason)
    return scheme


@dataclass
class Period:
    number: int
    value: Decimal | None
    approved: bool
    used_weight: Decimal
    components: list
    missing: list
    control: Decimal | None = None
    current: Decimal | None = None
    control_weight: Decimal = ZERO


def period_result(enrollment, number):
    offering = enrollment.offering
    scheme = m.AssessmentScheme.objects.filter(offering=offering).first()
    if not scheme:
        return Period(number, None, False, ZERO, [], ["Схема оценивания не настроена."])
    slot_range = {"week__number__lte" if number == 1 else "week__number__gt": offering.semester.rk1_end}
    slots = m.AssessmentSlot.objects.filter(offering=offering, **slot_range).select_related("week")
    marks = {mark.slot_id: mark for mark in enrollment.marks.filter(slot__in=slots)}
    weekly = defaultdict(lambda: defaultdict(list))
    missing = []
    control = None
    for slot in slots:
        mark = marks.get(slot.pk)
        if not mark:
            missing.append(f"Нет отметки: {slot}")
            continue
        numeric = mark.value if mark.status == m.MarkStatus.SCORE else ZERO if mark.status == m.MarkStatus.ABSENT else None
        if slot.kind == m.AssessmentSlot.Kind.CONTROL:
            control = numeric
        elif numeric is not None:
            weekly[slot.category_id][slot.week.number].append(numeric)
    if scheme.control_weight and control is None:
        missing.append("Нет оцениваемой отдельной работы РК.")
    weighted = ZERO
    used = ZERO
    components = []
    for category in scheme.categories.filter(active=True):
        weeks = [(week, mean(values)) for week, values in sorted(weekly[category.pk].items())]
        value = mean([value for _, value in weeks])
        components.append((category, value, weeks))
        if value is None and category.weight:
            missing.append(f"Нет оцениваемых позиций: {category.name}.")
        elif value is not None:
            used += category.weight
            weighted += value * category.weight
    current = weighted / used if used else None
    parts = [(current, HUNDRED - scheme.control_weight), (control, scheme.control_weight)]
    included = [(value, weight) for value, weight in parts if value is not None and weight]
    value = rounded(sum((value * weight for value, weight in included), ZERO) / sum(weight for _, weight in included)) if included else None
    approved = enrollment.period_results.filter(period=number, invalidated_at__isnull=True).first()
    return Period(number, approved.value if approved else value, approved is not None, used,
                  components, missing, control, current, scheme.control_weight)


def admission(periods):
    if len(periods) != 2 or not all(period.approved and period.value is not None for period in periods):
        return None
    return rounded(mean([period.value for period in periods]))


@transaction.atomic
def approve_period(actor, enrollment, number):
    offering = m.Offering.objects.select_for_update().get(pk=enrollment.offering_id)
    require((teaches(actor, offering) or manages(actor, offering)) and enrollment.active)
    result = period_result(enrollment, number)
    if result.missing or result.value is None:
        raise ValidationError(result.missing or ["Недостаточно данных для утверждения."])
    if result.approved:
        return
    row, _ = m.PeriodResult.objects.update_or_create(
        enrollment=enrollment, period=number, defaults={"value": result.value, "approved_by": actor,
                                                       "approved_at": timezone.now(), "invalidated_at": None},
    )
    audit(actor, "period.approve", row, after={"value": str(result.value), "period": number})


@transaction.atomic
def request_unlock(actor, offering, week, enrollments, reason):
    m.Offering.objects.select_for_update().get(pk=offering.pk)
    require(teaches(actor, offering) and week.semester_id == offering.semester_id)
    if timezone.now() < week.closes_at:
        raise ValidationError("Эта неделя ещё открыта.")
    ids = list(enrollments.values_list("pk", flat=True))
    if not ids or enrollments.exclude(offering=offering, active=True).exists():
        raise ValidationError("Выберите зачисленных студентов этого потока.")
    item = m.UnlockRequest.objects.create(offering=offering, week=week, teacher=actor, reason=reason)
    item.enrollments.set(ids)
    audit(actor, "unlock.request", item, after={"enrollments": ids}, reason=reason)
    return item


def can_decide(actor, item):
    scope = dean_groups(actor)
    return item.teacher_id != actor.pk and item.enrollments.exists() and not item.enrollments.exclude(group_id__in=scope).exists()


@transaction.atomic
def decide_unlock(actor, item, approved, expires_at, comment, teacher=None):
    m.Offering.objects.select_for_update().get(pk=item.offering_id)
    item = m.UnlockRequest.objects.select_for_update().get(pk=item.pk)
    require(can_decide(actor, item))
    now = timezone.now()
    if item.status != m.UnlockRequest.Status.PENDING:
        raise ValidationError("Заявка уже рассмотрена.")
    if approved and (not expires_at or expires_at <= now):
        raise ValidationError("Укажите срок в будущем.")
    teacher = teacher or item.teacher
    if approved and (teacher.pk == actor.pk or not teacher.is_active or not teaches(teacher, item.offering)):
        raise ValidationError("Укажите другого действующего преподавателя, назначенного на поток.")
    item.status = m.UnlockRequest.Status.APPROVED if approved else m.UnlockRequest.Status.REJECTED
    item.decided_by, item.decided_at, item.comment = actor, now, comment
    item.save(update_fields=["status", "decided_by", "decided_at", "comment"])
    if approved:
        m.UnlockGrant.objects.bulk_create([m.UnlockGrant(request=item, enrollment=e, teacher=teacher, expires_at=expires_at)
                                           for e in item.enrollments.all()])
    audit(actor, "unlock.decide", item, after={"status": item.status, "expires": str(expires_at), "teacher": teacher.pk if approved else None}, reason=comment)
    notify(item.teacher, f"Заявка на открытие журнала · {item.get_status_display()}", reverse("unlocks"))
    if approved and teacher != item.teacher:
        notify(teacher, "Выдано точечное разрешение на изменение журнала", reverse("unlocks"))


@transaction.atomic
def revoke_grant(actor, grant):
    m.Offering.objects.select_for_update().get(pk=grant.request.offering_id)
    grant = m.UnlockGrant.objects.select_for_update().select_related("request", "enrollment").get(pk=grant.pk)
    require(grant.request.teacher_id != actor.pk and dean_groups(actor).filter(group_id=grant.enrollment.group_id).exists())
    if grant.revoked_at is not None or grant.expires_at <= timezone.now():
        raise ValidationError("Разрешение уже не действует.")
    grant.revoked_at, grant.revoked_by = timezone.now(), actor
    grant.save(update_fields=["revoked_at", "revoked_by"])
    audit(actor, "unlock.revoke", grant)
    notify(grant.teacher or grant.request.teacher, "Разрешение на изменение отметки отозвано", reverse("unlocks"))
