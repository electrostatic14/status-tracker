"""Settings for a Django deployment behind a trusted HTTPS proxy."""
from .settings import *

if DEBUG or len(SECRET_KEY) < 50:
    raise ImproperlyConfigured("Для публикации отключите отладку и задайте случайный DJANGO_SECRET_KEY.")
if not os.environ.get("DJANGO_ALLOWED_HOSTS") or any("*" in host for host in ALLOWED_HOSTS):
    raise ImproperlyConfigured("Укажите точные имена хостов в DJANGO_ALLOWED_HOSTS.")

MIDDLEWARE = [
    MIDDLEWARE[0],
    "whitenoise.middleware.WhiteNoiseMiddleware",
    *MIDDLEWARE[1:],
]
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}
SECURE_REDIRECT_EXEMPT = [r"^healthz/$"]
