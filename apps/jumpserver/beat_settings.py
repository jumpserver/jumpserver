"""Database scheduler only. The sibling worker owns the task registry."""
from .settings import *

INSTALLED_APPS = ['django_celery_beat']
CELERY_IMPORTS = ()
MIDDLEWARE = []
TEMPLATES = []
