import os

from .base import *


DEBUG = True

ALLOWED_HOSTS = []

# SQLite by default (DATABASE_PATH picks another file, e.g. one downloaded from the old server).
# Set DATABASE_URL (e.g. postgres://postgres@127.0.0.1:54329/garden) to develop or run the tests against
# Postgres, the database production uses.
if os.environ.get('DATABASE_URL'):
    # Not persistent: the dev server restarts often, and every reload would leave pooler connections open
    DATABASES = {'default': database_from_url(os.environ['DATABASE_URL'], persistent=False)}
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': os.environ.get('DATABASE_PATH') or (BASE_DIR / 'db.sqlite3'),
        }
    }
