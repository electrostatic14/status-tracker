from django.conf import settings
from django.utils import translation

from .models import Preference


def campus_language(get_response):
    def middleware(request):
        request.campus_preference = Preference.objects.filter(user=request.user).first() if request.user.is_authenticated else None
        language = request.campus_preference.language if request.campus_preference else settings.LANGUAGE_CODE
        with translation.override(language):
            request.LANGUAGE_CODE = language
            response = get_response(request)
            response.headers.setdefault("Content-Language", language)
            return response

    return middleware
