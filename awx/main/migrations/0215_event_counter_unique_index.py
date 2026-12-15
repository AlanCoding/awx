"""Unique (<parent fk>, job_created, counter) indexes on the partitioned event tables.

Adoption can stream one receptor work unit twice, so the callback receiver relies on these
indexes to refuse an event that is already stored. This covers all five partitioned event
models -- JobEvent, ProjectUpdateEvent, InventoryUpdateEvent, AdHocCommandEvent, and
SystemJobEvent. The same conversion is applied to each, so it is generated in a loop over
EVENT_TABLES.

The unique index has the same columns as the old non-unique (<fk>, job_created, counter)
index, so it replaces it. The goal on PostgreSQL is:

  * partitions that exist at upgrade time keep the old non-unique index, so reading the
    stdout of a pre-upgrade job is as fast as before;
  * partitions created after the upgrade get only the new unique index;
  * no index is built, and no event row is read, during the upgrade.

Each partition's copy of the old index is attached to the parent's index, and Postgres can
neither drop nor detach one copy by itself: dropping the parent's index drops every copy. So,
per table:

  1. DETACH PARTITION ... CONCURRENTLY every partition. Its copy of the old index becomes a
     standalone index, and Postgres adds a validated CHECK constraint holding its bounds.
  2. DROP the old index on the parent. No partition is attached, so no copy goes with it.
  3. ATTACH each partition again. The CHECK constraint implies the partition bounds, so
     Postgres does not scan the partition, and the parent has no index left to build on it.
  4. CREATE UNIQUE INDEX ... ON ONLY the parent. It is instant and leaves the existing
     partitions alone, which may hold duplicate rows from before; every partition attached
     afterwards gets it. Postgres reports the parent index as invalid until cleanup has
     dropped every partition that predates it. job_created is the partition key, so a
     duplicate can never span partitions.

DETACH ... CONCURRENTLY cannot run inside a transaction, so this migration is not atomic.
Between steps 1 and 3 the events of a detached partition are not visible through the parent
table; the controller is down while it migrates, so nothing reads them. If the migration is
interrupted, running it again finishes the job: step 1 finalizes a pending detach, and step 3
reattaches every <table>_YYYYMMDD_HH table it finds detached, taking the bounds from the
CHECK constraint that DETACH left on it.

A database that ran an earlier version of this migration already has the unique index ON ONLY
the parent, attached to the partitions created since. It is dropped first; those partitions
still have the old index, so they keep it like every other existing partition.

In model state, the unique index is a UniqueConstraint with positional F() expressions (not
fields=), so Django manages it as CREATE UNIQUE INDEX / DROP INDEX rather than ALTER TABLE
ADD/DROP CONSTRAINT, and the old Index is removed. Both are in SeparateDatabaseAndState because
the DDL above is not what Django would emit.

SQLite executes no SQL for the unique index and only drops the old index (which earlier table
rewrites may already have dropped). SQL Server drops the old index and gets no unique index;
enforcing uniqueness there is deferred to AAP-105956.
"""

import re

from django.db import migrations, models

from ._vendor_aware import dbawaremigrations

# (table, foreign-key column, existing non-unique counter index to remove).
# The model name, FK field name, and new index name are all derived from these below.
EVENT_TABLES = (
    ('main_jobevent', 'job_id', 'main_jobeve_job_id_51c382_idx'),
    ('main_projectupdateevent', 'project_update_id', 'main_projec_project_69559a_idx'),
    ('main_inventoryupdateevent', 'inventory_update_id', 'main_invent_invento_364dcb_idx'),
    ('main_adhoccommandevent', 'ad_hoc_command_id', 'main_adhocc_ad_hoc__a57777_idx'),
    ('main_systemjobevent', 'system_job_id', 'main_system_system__73537a_idx'),
)

_CHECK_BOUNDS = re.compile(r"job_created >= '([^']+)'::timestamp with time zone\) AND \(job_created < '([^']+)'::timestamp with time zone\)")


def _attached_partitions(cursor, table):
    """(name, detach pending) of every partition attached to table."""
    cursor.execute(
        'SELECT c.relname, i.inhdetachpending FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid WHERE i.inhparent = %s::regclass ORDER BY c.relname',
        [table],
    )
    return cursor.fetchall()


def _detached_partitions(cursor, table):
    """(name, bound clause) of every <table>_YYYYMMDD_HH table that is not attached to table.

    The bound clause comes from the CHECK constraint that DETACH ... CONCURRENTLY left on it;
    a table without one was not detached by this migration and is left alone.
    """
    cursor.execute(
        "SELECT c.relname, pg_get_constraintdef(k.oid) FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_constraint k ON k.conrelid = c.oid AND k.contype = 'c' AND k.convalidated "
        "WHERE n.nspname = current_schema() AND c.relkind = 'r' AND NOT c.relispartition AND c.relname ~ %s "
        "ORDER BY c.relname",
        [f'^{table}_[0-9]{{8}}_[0-9]{{2}}$'],
    )
    found = []
    for name, check in cursor.fetchall():
        bounds = _CHECK_BOUNDS.search(check)
        if bounds:
            found.append((name, f"FOR VALUES FROM ('{bounds[1]}') TO ('{bounds[2]}')"))
    return found


def _swap_counter_index(table, fk_column, old_index, uniq_name):
    """RunPython code that swaps the old index for the unique one on PostgreSQL, and its reverse."""

    def forwards(apps, schema_editor):
        with schema_editor.connection.cursor() as cursor:
            cursor.execute(f'DROP INDEX IF EXISTS "{uniq_name}"')
            for name, pending in _attached_partitions(cursor, table):
                cursor.execute(f'ALTER TABLE "{table}" DETACH PARTITION "{name}" {"FINALIZE" if pending else "CONCURRENTLY"}')
            cursor.execute(f'DROP INDEX IF EXISTS "{old_index}"')
            for name, bound in _detached_partitions(cursor, table):
                cursor.execute(f'ALTER TABLE "{table}" ATTACH PARTITION "{name}" {bound}')
            cursor.execute(f'CREATE UNIQUE INDEX IF NOT EXISTS "{uniq_name}" ON ONLY "{table}" ("{fk_column}", "job_created", "counter")')

    def backwards(apps, schema_editor):
        """Creating the old index on the parent adopts each partition's standalone copy of it, and builds it only on partitions created since."""
        with schema_editor.connection.cursor() as cursor:
            cursor.execute(f'DROP INDEX IF EXISTS "{uniq_name}"')
            cursor.execute(f'CREATE INDEX IF NOT EXISTS "{old_index}" ON "{table}" ("{fk_column}", "job_created", "counter")')

    return forwards, backwards


class _RemoveIndexOffPostgres(dbawaremigrations.RemoveIndex):
    """Django's RemoveIndex everywhere but PostgreSQL, where the swap above drops the old index."""

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if not schema_editor.connection.vendor.startswith('postgres'):
            super().database_forwards(app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if not schema_editor.connection.vendor.startswith('postgres'):
            super().database_backwards(app_label, schema_editor, from_state, to_state)


def _table_operations(table, fk_column, old_index):
    model_name = table.removeprefix('main_')
    fk_field = fk_column.removesuffix('_id')
    uniq_name = f'{table}_counter_uniq'
    forwards, backwards = _swap_counter_index(table, fk_column, old_index, uniq_name)
    return [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                dbawaremigrations.RunPython(forwards, backwards, sqlite_code=migrations.RunPython.noop, sqlite_reverse_code=migrations.RunPython.noop),
                _RemoveIndexOffPostgres(model_name=model_name, name=old_index),
            ],
            state_operations=[
                migrations.AddConstraint(
                    model_name=model_name,
                    constraint=models.UniqueConstraint(models.F(fk_field), models.F('job_created'), models.F('counter'), name=uniq_name),
                ),
                migrations.RemoveIndex(model_name=model_name, name=old_index),
            ],
        ),
    ]


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('main', '0214_instance_departed_at'),
    ]

    operations = [op for row in EVENT_TABLES for op in _table_operations(*row)]
