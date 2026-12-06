from django.apps import AppConfig


class LibraryConfig(AppConfig):
    name = 'apps.library'

    def ready(self):
        # After every migrate on Postgres: RLS on for all tables (db_security.py explains why)
        from django.db.models.signals import post_migrate
        from .db_security import enable_rls_after_migrate
        post_migrate.connect(enable_rls_after_migrate, sender=self, dispatch_uid='library-enable-rls')
