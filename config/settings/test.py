"""
Settings for the test suite only (pytest.ini and `manage.py test` use these). Never used by the dev server or Render.

  - A fast password hasher: the tests create hundreds of users, and the real hasher (PBKDF2, ~1 million rounds)
    is deliberately slow. MD5 is unsafe for real passwords, which is why it lives only here.
  - A fixed signing key of 64 bytes, so JWTs in the tests are signed with a key of the length HS256 needs
    (at least 32 bytes) whatever .env holds.
"""
import os

from .dev import *  # noqa: F401,F403

PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']

SECRET_KEY = 'test-only-not-secret-5c1f0e9a7b3d4c2e8f6a1b0d9c7e5f3a2b4d6e8f0a1c3e5'

# Never the DATABASE_URL from .env: that may be the real database (Supabase), and the test runner creates
# and drops its own database next to it. SQLite (in memory) by default; TEST_DATABASE_URL runs the suite
# against a local Postgres instead, e.g. TEST_DATABASE_URL=postgres://postgres@127.0.0.1:54329/garden
if os.environ.get('TEST_DATABASE_URL'):
    DATABASES = {'default': database_from_url(os.environ['TEST_DATABASE_URL'], persistent=False)}
else:
    DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': BASE_DIR / 'db.sqlite3'}}
