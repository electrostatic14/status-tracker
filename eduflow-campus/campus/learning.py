from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from . import models as m
from .access import audit, manages, notify, require, roles, teaches
from .grading import JournalClosed, change_mark, rounded

MAX_FILE = 15 * 1024 * 1024


def validate_url(value):
    if value:
        URLValidator(schemes=["http", "https"])(value)


def validate_upload(upload):
    if not upload:
        return ""
    if not 0 < upload.size <= MAX_FILE:
        raise ValidationError("Размер файла должен быть не больше 15 МБ.")
    name = Path(upload.name.replace(chr(92), "/")).name
    suffix = Path(name).suffix.lower()
    header = upload.read(512)
    upload.seek(0)
    signatures = {".pdf": b"%PDF-", ".png": bytes.fromhex("89504e470d0a1a0a"), ".jpg": bytes.fromhex("ffd8ff"), ".jpeg": bytes.fromhex("ffd8ff")}
    if suffix == ".txt":
        try:
            text = header.decode("utf-8", errors="strict") if upload.size <= 512 else header.decode("utf-8", errors="replace")
            if any(ord(char) < 32 and char not in "\n\r\t" for char in text):
                raise ValueError
        except (UnicodeError, ValueError):
            raise ValidationError("Текстовый файл должен быть в UTF-8.") from None
    elif suffix not in signatures or not header.startswith(signatures[suffix]):
        raise ValidationError("Допустимые форматы: PDF, PNG, JPG и TXT с соответствующим содержимым.")
    return name[:100] + suffix if len(name) > 120 else name


def material_access(actor, offering):
    return teaches(actor, offering) or manages(actor, offering)


def enrolled(actor, offering):
    return m.Role.STUDENT in roles(actor) and offering.enrollment_set.filter(student__user=actor).exists()


def submission_access(actor, submission):
    offering = submission.assignment.offering
    return teaches(actor, offering) or (m.Role.STUDENT in roles(actor) and submission.enrollment.student.user_id == actor.pk)


def validate_file(form, field="file"):
    try:
        validate_upload(form.cleaned_data.get(field))
    except ValidationError as error:
        form.add_error(field, error)


@transaction.atomic
def save_material(actor, offering, material, *, week, title, body, link, file, published):
    offering = m.Offering.objects.select_for_update().get(pk=offering.pk)
    require(teaches(actor, offering) and offering.active)
    validate_url(link)
    record = m.CourseMaterial.objects.get(pk=material.pk, offering=offering) if material else m.CourseMaterial(offering=offering, author=actor)
    record.week, record.title, record.body, record.link = week, title, body, link
    if file:
        record.file_label = validate_upload(file)
        record.file = file
    if published:
        record.published_at = record.published_at or timezone.now()
    else:
        record.published_at = None
    record.full_clean()
    record.save()
    audit(actor, "material.save", record, after={"published": published})
    return record


@transaction.atomic
def save_assignment(actor, offering, assignment, **fields):
    offering = m.Offering.objects.select_for_update().get(pk=offering.pk)
    require(teaches(actor, offering) and offering.active)
    record = m.Assignment.objects.get(pk=assignment.pk, offering=offering) if assignment else m.Assignment(offering=offering, author=actor)
    previous_due = record.due_at if assignment else None
    for key, value in fields.items():
        setattr(record, key, value)
    record.full_clean()
    record.save()
    if previous_due != record.due_at:
        for row in offering.enrollment_set.filter(active=True).select_related("student__user"):
            title = "Изменён дедлайн" if assignment else "Новое задание"
            notify(row.student.user, f"{title} · {record.title}", reverse("assignment", args=[record.pk]))
    audit(actor, "assignment.save", record, before={"due": str(previous_due)}, after={"due": str(record.due_at)})
    return record


def submission_allowed(assignment, enrollment, latest, now):
    if not enrollment.active or not assignment.offering.active or now < assignment.starts_at:
        return False
    feedback = latest.feedback.last() if latest else None
    if feedback and not feedback.revision:
        return False
    return now <= assignment.due_at or assignment.allow_late


@transaction.atomic
def submit(actor, assignment, enrollment, *, text="", link="", file=None):
    m.Offering.objects.select_for_update().get(pk=assignment.offering_id)
    assignment = m.Assignment.objects.select_for_update().get(pk=assignment.pk)
    require(m.Role.STUDENT in roles(actor) and enrollment.student.user_id == actor.pk and enrollment.offering_id == assignment.offering_id)
    now = timezone.now()
    latest = assignment.submission_set.filter(enrollment=enrollment).last()
    if not submission_allowed(assignment, enrollment, latest, now):
        raise ValidationError("Срок приёма закрыт или ответ уже проверен.")
    validate_url(link)
    record = m.Submission(assignment=assignment, enrollment=enrollment, version=latest.version + 1 if latest else 1,
                          text=text, link=link, file=file, file_label=validate_upload(file), submitted_at=now, late=now > assignment.due_at)
    record.full_clean()
    record.save()
    audit(actor, "assignment.submit", record, after={"version": record.version, "late": record.late})
    return record


@transaction.atomic
def review(actor, submission, value, comment, revision, transfer):
    offering = m.Offering.objects.select_for_update().get(pk=submission.assignment.offering_id)
    require(teaches(actor, offering) and offering.active)
    assignment = m.Assignment.objects.get(pk=submission.assignment_id)
    latest = assignment.submission_set.filter(enrollment=submission.enrollment).last()
    if latest.pk != submission.pk:
        raise ValidationError("Появилась новая версия работы. Откройте актуальную сдачу.")
    if value is not None:
        value = m.score("Балл").clean(value, None)
        if value > assignment.maximum:
            raise ValidationError("Балл превышает максимум задания.")
    if not revision and value is None:
        raise ValidationError("Укажите балл за проверку или верните работу на доработку.")
    state = m.SubmissionFeedback.Transfer.NONE
    if transfer:
        if revision or not assignment.slot_id or not assignment.maximum:
            raise ValidationError("Для переноса нужен проверенный ответ и связанная позиция журнала.")
        try:
            change_mark(actor, submission.enrollment, assignment.slot, m.MarkStatus.SCORE,
                        rounded(value / assignment.maximum * 100), source=f"Задание #{assignment.pk}")
        except JournalClosed:
            state = m.SubmissionFeedback.Transfer.BLOCKED
        else:
            state = m.SubmissionFeedback.Transfer.DONE
    record = m.SubmissionFeedback.objects.create(submission=submission, author=actor, value=value, comment=comment,
                                                 revision=revision, transfer=state)
    audit(actor, "assignment.review", record, after={"value": str(value), "revision": revision, "transfer": state})
    notify(submission.enrollment.student.user, f"Проверена работа · {assignment.title}", reverse("assignment", args=[assignment.pk]))
    return record


def assignment_state(assignment, submission, now):
    if submission:
        feedback = submission.feedback.last()
        if feedback:
            return "На доработке" if feedback.revision else "Проверено"
        return "Сдано с опозданием" if submission.late else "Сдано"
    if now > assignment.due_at:
        return "Просрочено"
    return "Не сдано"
