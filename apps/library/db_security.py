"""
Row Level Security on every table (Postgres / Supabase only).

Supabase publishes every table in the `public` schema through its own REST API (PostgREST), reachable
with the project's anon key. This app never uses that API: the frontend only talks to Django, and Django
checks who may see what. So every table gets RLS switched on with NO policies, which makes that API
return nothing and refuse every write, while Django keeps full access because it connects as the role
that owns the tables (RLS does not apply to a table's owner unless FORCE is used, and it isn't).

It runs after every `migrate` (post_migrate, wired in apps.py), so tables added by future migrations are
covered too. It is idempotent and does nothing on SQLite (local development and the test suite).

Supabase also lets its API roles (anon, authenticated, service_role) hold TRUNCATE / TRIGGER / REFERENCES /
MAINTAIN on every table the `postgres` role creates (a default privilege of new projects). They can't read
anything, but TRUNCATE ignores RLS, so after every migrate those rights are revoked from existing tables
and from the defaults for future ones. Only roles that exist are touched (plain Postgres has none of them).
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


SUPABASE_API_ROLES = ('anon', 'authenticated', 'service_role')


def revoke_api_role_privileges(using='default'):
    """Take every table right away from Supabase's API roles (now and for future tables). Returns the roles."""
    conn = connections[using]
    if conn.vendor != 'postgresql':
        return []
    with conn.cursor() as cursor:
        cursor.execute('SELECT rolname FROM pg_roles WHERE rolname = ANY(%s) ORDER BY rolname', [list(SUPABASE_API_ROLES)])
        roles = [row[0] for row in cursor.fetchall()]
        if roles:
            who = ', '.join(conn.ops.quote_name(r) for r in roles)
            schema = conn.ops.quote_name(conn.settings_dict.get('OPTIONS', {}).get('schema') or 'public')
            cursor.execute(f'REVOKE ALL ON ALL TABLES IN SCHEMA {schema} FROM {who}')
            cursor.execute(f'REVOKE ALL ON ALL SEQUENCES IN SCHEMA {schema} FROM {who}')
            cursor.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA {schema} REVOKE ALL ON TABLES FROM {who}')
            cursor.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA {schema} REVOKE ALL ON SEQUENCES FROM {who}')
    return roles


def enable_rls_after_migrate(sender, using='default', verbosity=1, **kwargs):
    names = enable_rls_on_all_tables(using)
    if names and verbosity:
        print(f'  Row Level Security switched on for {len(names)} table(s) (no policies: Django only).')
    roles = revoke_api_role_privileges(using)
    if roles and verbosity >= 2:
        print(f'  Table rights revoked from {", ".join(roles)}.')
