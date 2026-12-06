"""
Row Level Security on every table (Postgres / Supabase only).

Supabase publishes every table in the `public` schema through its own REST API (PostgREST), reachable
with the project's anon key. This app never uses that API: the frontend only talks to Django, and Django
checks who may see what. So every table gets RLS switched on with NO policies, which makes that API
return nothing and refuse every write, while Django keeps full access because it connects as the role
that owns the tables (RLS does not apply to a table's owner unless FORCE is used, and it isn't).

It runs after every `migrate` (post_migrate, wired in apps.py), so tables added by future migrations are
covered too. It is idempotent and does nothing on SQLite (local development and the test suite).
"""
from django.db import connections

FIND_TABLES_WITHOUT_RLS = """
    SELECT c.relname
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = current_schema() AND c.relkind IN ('r', 'p') AND NOT c.relrowsecurity
    ORDER BY c.relname
"""


def enable_rls_on_all_tables(using='default'):
    """Switch RLS on for every table in the current schema that has it off. Returns their names."""
    conn = connections[using]
    if conn.vendor != 'postgresql':
        return []
    with conn.cursor() as cursor:
        cursor.execute(FIND_TABLES_WITHOUT_RLS)
        names = [row[0] for row in cursor.fetchall()]
        for name in names:
            cursor.execute(f'ALTER TABLE {conn.ops.quote_name(name)} ENABLE ROW LEVEL SECURITY')
    return names


def enable_rls_after_migrate(sender, using='default', verbosity=1, **kwargs):
    names = enable_rls_on_all_tables(using)
    if names and verbosity:
        print(f'  Row Level Security switched on for {len(names)} table(s) (no policies: Django only).')
