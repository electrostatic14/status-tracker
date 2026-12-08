import re
from decimal import Decimal, InvalidOperation
from io import BytesIO
from zipfile import BadZipFile, ZipFile

from defusedxml.common import DefusedXmlException
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils.exceptions import InvalidFileException

from . import grading, models as m
from .access import audit, require, teaches

SHEET = "Журнал"
HEADERS = ("Код студента", "Студент")
SIGNING_SALT = "campus.journal.xlsx.v1"
MAX_STUDENTS = 1000
MAX_POSITIONS = 60
MAX_CHANGES = 500
MAX_UPLOAD = 2 * 1024 * 1024
MAX_EXPANDED = 12 * 1024 * 1024
TOKEN_AGE = 20 * 60


def roster(offering):
    return offering.enrollment_set.filter(active=True).select_related("student__user").order_by("student__code")


def positions(offering, week):
    return m.AssessmentSlot.objects.filter(offering=offering, week=week).order_by("pk")


def snapshot(mark):
    return [mark.status, str(mark.value) if mark.value is not None else None] if mark else ["", None]


def display(status, value):
    if status == m.MarkStatus.SCORE:
        return value
    return {"absent": "н.я", "exempt": "н.п"}.get(status, "—")


def read_mark(raw):
    if raw is None or isinstance(raw, str) and not raw.strip():
        return None
    if isinstance(raw, bool):
        raise ValidationError("Введите число от 0 до 100, н.я, н.п или «очистить».")
    label = str(raw).strip().casefold()
    special = {"н.я": m.MarkStatus.ABSENT, "н.п": m.MarkStatus.EXEMPT, "очистить": ""}
    if label in special:
        return [special[label], None]
    try:
        value = Decimal(label.replace(",", "."))
        if not value.is_finite() or value < 0 or value > 100 or not re.fullmatch(r"\d{1,3}(?:[.,]\d{1,2})?", label):
            raise InvalidOperation
    except InvalidOperation as error:
        raise ValidationError("Введите балл от 0 до 100 с точностью до сотых, н.я, н.п или «очистить».") from error
    return [m.MarkStatus.SCORE, str(value.quantize(Decimal("0.01")))]


def workbook_template(offering, week):
    slots = list(positions(offering, week)[:MAX_POSITIONS + 1])
    enrollments = list(roster(offering)[:MAX_STUDENTS + 1])
    if not slots or not enrollments:
        raise ValidationError("Добавьте оценочные позиции и активные зачисления в потоке.")
    if len(slots) > MAX_POSITIONS or len(enrollments) > MAX_STUDENTS:
        raise ValidationError("В шаблоне может быть до 1000 студентов и 60 позиций.")

    book = Workbook()
    sheet = book.active
    sheet.title = SHEET
    sheet.freeze_panes = "C2"
    sheet.append([*HEADERS, *(f"#{slot.pk} · {slot.title}" for slot in slots)])
    for cell in sheet[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = PatternFill("solid", fgColor="19365A")
    for row in enrollments:
        sheet.append([row.student.code, str(row.student)])
        for cell in sheet[sheet.max_row]:
            cell.data_type = "s"
    for column in sheet.iter_cols(min_row=1, max_row=1):
        sheet.column_dimensions[column[0].column_letter].width = 34
    book_buffer = BytesIO()
    book.save(book_buffer)
    return book_buffer.getvalue()


def open_sheet(upload):
    if not upload.name.lower().endswith(".xlsx") or upload.size > MAX_UPLOAD:
        raise ValidationError("Выберите файл .xlsx размером до 2 МБ.")
    data = BytesIO(upload.read())
    try:
        with ZipFile(data) as archive:
            items = archive.infolist()
            if (len(items) > 180 or sum(item.file_size for item in items) > MAX_EXPANDED
                    or any(item.filename.lower().endswith("vbaproject.bin") for item in items)):
                raise ValidationError("Размер содержимого превышает лимит или книга содержит макросы.")
        book = load_workbook(data, read_only=True, data_only=False, keep_links=False)
    except (BadZipFile, InvalidFileException, OSError, KeyError, TypeError, ValueError,
            SyntaxError, DefusedXmlException) as error:
        raise ValidationError("Не удалось прочитать книгу Excel.") from error
    return book


def validate_header(header, slots):
    if tuple(cell.value for cell in header[:2]) != HEADERS:
        raise ValidationError("Скачайте шаблон этого потока и сохраните заголовки первых двух столбцов.")
    seen = set()
    columns = []
    for cell in header[2:]:
        match = re.match(r"^#([0-9]{1,15}) · ", cell.value) if isinstance(cell.value, str) else None
        if not match or int(match[1]) not in slots or int(match[1]) in seen:
            raise ValidationError("Столбцы оценок должны относиться к выбранной неделе и не повторяться.")
        slot_id = int(match[1])
        columns.append(slot_id)
        seen.add(slot_id)
    if not columns:
        raise ValidationError("В таблице нет оценочных позиций.")
    return columns


def read_changes(upload, offerings_roster, slots, old_marks):
    book = open_sheet(upload)
    errors, changes = [], []
    try:
        if SHEET not in book.sheetnames:
            raise ValidationError(f"В книге должен быть лист «{SHEET}». Скачайте шаблон.")
        sheet = book[SHEET]
        if (sheet.max_row or 0) > MAX_STUDENTS + 1 or (sheet.max_column or 0) > MAX_POSITIONS + 2:
            raise ValidationError("В таблице может быть до 1000 студентов и 60 позиций.")
        rows = sheet.iter_rows(max_row=sheet.max_row or MAX_STUDENTS + 1,
                               max_col=sheet.max_column or MAX_POSITIONS + 2)
        headers = list(next(rows, ()))
        while headers and headers[-1].value is None:
            headers.pop()
        columns = validate_header(headers, slots)
        seen = set()
        for number, row in enumerate(rows, 2):
            if not any(cell.value is not None for cell in row):
                continue
            code = str(row[0].value).strip() if row[0].value is not None else ""
            if row[0].data_type == "f" or code not in offerings_roster:
                errors.append(f"Строка {number}: код студента отсутствует в активном списке потока.")
                continue
            if code in seen:
                errors.append(f"Строка {number}: код студента повторяется.")
                continue
            seen.add(code)
            if any(cell.value is not None for cell in row[len(headers):]):
                errors.append(f"Строка {number}: заполнен столбец без заголовка.")
                continue
            enrollment = offerings_roster[code]
            for col, slot_id in enumerate(columns, 2):
                cell = row[col]
                try:
                    if cell.data_type == "f":
                        raise ValidationError("Вставьте значения вместо формул.")
                    new = read_mark(cell.value)
                except ValidationError as error:
                    errors.append(f"{cell.coordinate}: {error.messages[0]}")
                    continue
                before = snapshot(old_marks.get((enrollment.pk, slot_id)))
                if new is not None and new != before:
                    changes.append([enrollment.pk, slot_id, before, new])
    except (BadZipFile, OSError, KeyError, TypeError, ValueError, SyntaxError, DefusedXmlException) as error:
        raise ValidationError("Лист Excel повреждён или не поддерживается.") from error
    finally:
        book.close()
    if len(changes) > MAX_CHANGES:
        errors.append("За один импорт можно внести до 500 изменений.")
    if errors:
        raise ValidationError(errors[:12] + ([f"И ещё ошибок: {len(errors) - 12}."] if len(errors) > 12 else []))
    if not changes:
        raise ValidationError("В файле нет новых отметок.")
    return changes


def preview(actor, offering, week, upload):
    require(teaches(actor, offering) and offering.active)
    students = {row.student.code: row for row in roster(offering)}
    by_slot = {slot.pk: slot for slot in positions(offering, week)}
    old = {(mark.enrollment_id, mark.slot_id): mark for mark in
           m.GradeMark.objects.filter(enrollment__offering=offering, slot__in=by_slot)}
    changes = read_changes(upload, students, by_slot, old)
    by_id = {row.pk: row for row in students.values()}
    moment = timezone.now()
    errors, rows = [], []
    for enrollment_id, slot_id, before, after in changes:
        enrollment, slot = by_id[enrollment_id], by_slot[slot_id]
        try:
            grading.grade_access(actor, enrollment, offering, week, moment)
        except grading.JournalClosed as error:
            errors.append(f"{enrollment.student} · {slot.title}: {error.messages[0]}")
        rows.append((str(enrollment.student), slot.title, display(*before), display(*after)))
    if errors:
        raise ValidationError(errors[:12])
    token = signing.dumps([actor.pk, offering.pk, week.pk, changes], salt=SIGNING_SALT, compress=True)
    return rows, token


@transaction.atomic
def apply(actor, offering, week, token):
    try:
        owner_id, offering_id, week_id, changes = signing.loads(token, salt=SIGNING_SALT, max_age=TOKEN_AGE)
    except signing.BadSignature as error:
        raise ValidationError("Подтверждение устарело. Загрузите файл повторно.") from error
    require((owner_id, offering_id, week_id) == (actor.pk, offering.pk, week.pk))
    offering = m.Offering.objects.select_for_update().get(pk=offering.pk)
    require(teaches(actor, offering) and offering.active)
    enrollments = roster(offering).in_bulk({row[0] for row in changes})
    slots = positions(offering, week).in_bulk({row[1] for row in changes})
    marks = {(mark.enrollment_id, mark.slot_id): mark for mark in
             m.GradeMark.objects.filter(enrollment_id__in=enrollments, slot_id__in=slots)}
    for enrollment_id, slot_id, before, (status, value) in changes:
        if enrollment_id not in enrollments or slot_id not in slots or snapshot(marks.get((enrollment_id, slot_id))) != before:
            raise ValidationError("Журнал изменился после проверки. Загрузите файл повторно.")
        grading.change_mark(actor, enrollments[enrollment_id], slots[slot_id], status,
                            Decimal(value) if value is not None else None, source="Импорт Excel")
    audit(actor, "grade.excel_import", offering, after={"week": week.number, "changes": len(changes)})
    return len(changes)
