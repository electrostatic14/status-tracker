"""Settings for a Django deployment behind a trusted HTTPS proxy."""
from .settings import *

if DEBUG or len(SECRET_KEY) < 50:
    raise ImproperlyConfigured("Для публикации отключите отладку и задайте случайный DJANGO_SECRET_KEY.")
render_host = os.getenv("RENDER_EXTERNAL_HOSTNAME", "")
configured_hosts = os.getenv("DJANGO_ALLOWED_HOSTS", "")
if render_host and not configured_hosts:
    ALLOWED_HOSTS = [render_host]
if not (configured_hosts or render_host) or any("*" in host for host in ALLOWED_HOSTS):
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
