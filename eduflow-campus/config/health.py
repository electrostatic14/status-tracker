from django.db import DatabaseError, connections
from django.http import HttpResponse
from django.views.decorators.http import require_safe


@require_safe
def health(request):
    try:
        with connections["default"].cursor() as cursor:
            cursor.execute("SELECT 1")
    except DatabaseError:
        return HttpResponse("unavailable\n", status=503, content_type="text/plain")
    return HttpResponse("ok\n", content_type="text/plain")
