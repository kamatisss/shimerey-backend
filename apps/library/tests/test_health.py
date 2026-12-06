"""GET /health: Render's health check (config/health.py) and the database settings helper."""
from unittest.mock import patch

from django.db import OperationalError
from django.test import SimpleTestCase, TestCase

from config.settings.base import database_from_url


class HealthTests(TestCase):
    def test_ok_with_and_without_slash(self):
        for url in ('/health', '/health/'):
            res = self.client.get(url)
            self.assertEqual(res.status_code, 200, url)
            body = res.json()
            self.assertEqual((body['status'], body['database']), ('ok', 'ok'))
            self.assertIn('no-cache', res.headers.get('Cache-Control', ''))

    def test_database_down_is_503_and_hides_the_reason(self):
        secret_ish = 'connection to server at "db.example" failed: password authentication failed for user "postgres.abc"'
        with patch('config.health.connection.cursor', side_effect=OperationalError(secret_ish)), \
                self.assertLogs('config.health', level='ERROR') as logs:
            res = self.client.get('/health')
        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.json(), {'status': 'error', 'database': 'unavailable'})
        self.assertNotIn('postgres.abc', res.content.decode())
        self.assertIn('OperationalError', logs.output[0])   # the reason is in the server log

    def test_only_get(self):
        self.assertEqual(self.client.post('/health').status_code, 405)

    def test_no_sign_in_needed_and_no_data(self):
        body = self.client.get('/health').json()
        self.assertEqual(set(body), {'status', 'database', 'engine', 'db_ms'})


class DatabaseFromUrlTests(SimpleTestCase):
    POOLER = 'postgresql://postgres.abcdefgh:pw@aws-0-ap-southeast-1.pooler.supabase.com:5432/postgres'

    def test_supabase_session_pooler(self):
        db = database_from_url(self.POOLER)
        self.assertEqual(db['ENGINE'], 'django.db.backends.postgresql')
        self.assertEqual((db['HOST'], db['PORT'], db['USER']), ('aws-0-ap-southeast-1.pooler.supabase.com', 5432, 'postgres.abcdefgh'))
        self.assertEqual(db['OPTIONS']['sslmode'], 'require')
        self.assertEqual(db['OPTIONS']['connect_timeout'], 10)
        self.assertEqual(db['CONN_MAX_AGE'], 60)
        self.assertTrue(db['CONN_HEALTH_CHECKS'])

    def test_dev_is_not_persistent(self):
        self.assertEqual(database_from_url(self.POOLER, persistent=False)['CONN_MAX_AGE'], 0)

    def test_local_postgres_without_ssl(self):
        db = database_from_url('postgres://postgres@127.0.0.1:54329/garden')
        self.assertNotIn('sslmode', db['OPTIONS'])


class RowLevelSecurityTests(SimpleTestCase):
    """db_security.py: Postgres only; on SQLite it must do nothing (and never fail)."""

    def test_sqlite_is_left_alone(self):
        from apps.library.db_security import enable_rls_on_all_tables
        self.assertEqual(enable_rls_on_all_tables(), [])

    def test_runs_after_migrate(self):
        from django.db.models.signals import post_migrate
        from apps.library.db_security import enable_rls_after_migrate
        self.assertIn(enable_rls_after_migrate, [r[1]() for r in post_migrate.receivers])


class HealthBehindHttpsRedirectTests(TestCase):
    """Production redirects HTTP to HTTPS; /health must still answer (Render checks it over plain HTTP)."""

    def test_health_is_exempt_but_other_pages_redirect(self):
        from django.test import override_settings
        with override_settings(SECURE_SSL_REDIRECT=True, SECURE_REDIRECT_EXEMPT=[r'^health/?$']):
            self.assertEqual(self.client.get('/health').status_code, 200)
            self.assertEqual(self.client.get('/api/business/').status_code, 301)

    def test_production_settings_exempt_health(self):
        import re
        src = open('config/settings/prod.py', encoding='utf-8').read()
        self.assertIn("SECURE_REDIRECT_EXEMPT = [r'^health/?$']", src)
        self.assertTrue(re.match(r'^health/?$', 'health') and re.match(r'^health/?$', 'health/'))

    def test_api_role_revoke_is_postgres_only(self):
        from apps.library.db_security import revoke_api_role_privileges
        self.assertEqual(revoke_api_role_privileges(), [])
