"""
Settings for the test suite only (pytest.ini and `manage.py test` use these). Never used by the dev server or Render.

  - A fast password hasher: the tests create hundreds of users, and the real hasher (PBKDF2, ~1 million rounds)
    is deliberately slow. MD5 is unsafe for real passwords, which is why it lives only here.
  - A fixed signing key of 64 bytes, so JWTs in the tests are signed with a key of the length HS256 needs
    (at least 32 bytes) whatever .env holds.
"""
from .dev import *  # noqa: F401,F403

PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']

SECRET_KEY = 'test-only-not-secret-5c1f0e9a7b3d4c2e8f6a1b0d9c7e5f3a2b4d6e8f0a1c3e5'
