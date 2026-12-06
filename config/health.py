"""
GET /health — is this server up, and can it reach its database? Render's health check uses it.

200 {"status": "ok", "database": "ok", "engine": "postgresql", "db_ms": 12}
503 {"status": "error", "database": "unavailable"}   (the reason goes to the server log only)

It runs `SELECT 1` and nothing else: no tables, no personal data. The log line names the error but never
the connection string (psycopg's messages carry the host and user, never the password).
"""
import logging
import time

from django.db import connection
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

logger = logging.getLogger(__name__)


@never_cache
@require_GET
def health(request):
    started = time.monotonic()
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
            cursor.fetchone()
    except Exception as exc:   # any failure means "not healthy"; the details stay in the log
        logger.error('Health check: database unavailable: %s: %s', type(exc).__name__, str(exc)[:300])
        return JsonResponse({'status': 'error', 'database': 'unavailable'}, status=503)
    return JsonResponse({
        'status': 'ok',
        'database': 'ok',
        'engine': connection.vendor,
        'db_ms': round((time.monotonic() - started) * 1000),
    })
