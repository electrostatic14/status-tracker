from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path
from django.utils import timezone

from . import journal_excel
from .access import require, teaches
from .journal_views import get_offering

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class ExcelForm(forms.Form):
    upload = forms.FileField(label="Книга Excel", widget=forms.ClearableFileInput(attrs={"accept": ".xlsx"}))


@login_required
def workbook(request, offering_id):
    user = request.user
    offering = get_offering(user, offering_id)
    require(teaches(user, offering) and offering.active)
    weeks = offering.semester.academicweek_set.all()
    today = timezone.localdate()
    eligible_week = weeks.filter(starts__lte=today).last() or weeks.first()
    number = request.POST.get("week") if request.method == "POST" else request.GET.get("week")
    selected = get_object_or_404(weeks, pk=number) if number and number.isdigit() else eligible_week
    context = {"title": "Импорт оценок из Excel", "offering": offering, "week": selected, "weeks": weeks}
    if selected is None:
        return render(request, "campus/excel.html", context)

    if request.method == "GET" and request.GET.get("download") == "1":
        try:
            content = journal_excel.workbook_template(offering, selected)
        except ValidationError as error:
            messages.error(request, " ".join(error.messages))
        else:
            response = HttpResponse(content, content_type=XLSX)
            response["Content-Disposition"] = f'attachment; filename="eduflow-{offering.pk}-week-{selected.number}.xlsx"'
            response["Cache-Control"] = "private, no-store"
            return response

    form = ExcelForm(request.POST if request.method == "POST" else None,
                     request.FILES if request.method == "POST" else None)
    if request.method == "POST" and "confirm" in request.POST:
        try:
            count = journal_excel.apply(user, offering, selected, request.POST.get("token", ""))
        except ValidationError as error:
            context["errors"] = error.messages
            form = ExcelForm()
        else:
            messages.success(request, f"Импорт завершён. Обновлено отметок: {count}.")
            return redirect("journal-offering", offering.pk)
    elif request.method == "POST" and form.is_valid():
        try:
            rows, token = journal_excel.preview(user, offering, selected, form.cleaned_data["upload"])
            context.update(preview_rows=rows, token=token)
        except ValidationError as error:
            form.add_error("upload", error)
    context["form"] = form
    return render(request, "campus/excel.html", context)


urlpatterns = [path("journal/stream/<int:offering_id>/excel/", workbook, name="journal-excel")]
