"""Unique (<parent fk>, job_created, counter) indexes on the partitioned event tables.

Adoption can stream one receptor work unit twice, so the callback receiver relies on these
indexes to refuse an event that is already stored. This covers all five partitioned event
models -- JobEvent, ProjectUpdateEvent, InventoryUpdateEvent, AdHocCommandEvent, and
SystemJobEvent. The same conversion is applied to each, so it is generated in a loop over
EVENT_TABLES.

The unique index has the same columns as the old non-unique (<fk>, job_created, counter)
index, so it replaces it. On PostgreSQL, partitions that exist at upgrade time keep the old
index, so reading the events of a pre-upgrade job by counter stays fast; partitions created
afterwards get only the unique index; and no index is built and no event row is read. Each
partition's copy of the old index is attached to the parent's index, and dropping the parent's
index drops every copy, so per table:

  1. Detach every partition, CONCURRENTLY. Its copy of the old index becomes a standalone
     index, and Postgres adds a validated CHECK constraint matching its bounds.
  2. RemoveIndex the old index. With no partition attached, no copy goes with it.
  3. Attach the partitions again. The CHECK constraint implies their bounds, so Postgres does
     not scan them, and the parent has no index left to build on them.
  4. CREATE UNIQUE INDEX ... ON ONLY the parent. It is instant and leaves the existing
     partitions alone, which may hold duplicate rows; every partition attached afterwards gets
     it. That is why it comes after step 3: attaching a partition builds every index of the
     parent on it. Postgres reports the parent index as invalid until cleanup has dropped every partition
     that predates it. job_created is the partition key, so a duplicate can never span
     partitions. In model state it is a UniqueConstraint with positional F() expressions, so
     Django manages it as CREATE/DROP INDEX; SeparateDatabaseAndState adds the ONLY keyword,
     which is the one difference from the DDL Django would emit.

DETACH ... CONCURRENTLY cannot run in a transaction, so this migration is not atomic. While a
partition is detached its events are not visible through the parent table; the controller is
down while it migrates. Running the migration again finishes an interrupted run: a table
that already has its unique index is done and skipped (attaching would build the unique index
on its old partitions), step 1 finalizes a pending detach, step 2 is DROP INDEX IF EXISTS, and
step 3 attaches every <table>_YYYYMMDD_HH table that is not attached, with the hour its name
gives, as create_partition does.

Reversed, RemoveIndex creates the old index on the parent, which adopts each partition's
standalone copy and builds it only on partitions created since.

SQLite executes no SQL for steps 1, 3 and 4. SQL Server drops the old index and gets no unique
index; enforcing uniqueness there is deferred to AAP-105956.
"""

import re
from datetime import datetime, timedelta, timezone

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


def _attached_partitions(schema_editor, table):
    """{name: detach pending} of every partition attached to table."""
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            'SELECT c.relname, i.inhdetachpending FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid WHERE i.inhparent = %s::regclass',
            [table],
        )
        return dict(cursor.fetchall())


def _is_done(schema_editor, table, uniq_name):
    """Whether an earlier, interrupted run already finished table."""
    with schema_editor.connection.cursor() as cursor:
        return uniq_name in schema_editor.connection.introspection.get_constraints(cursor, table)


def _detach_partitions(table, uniq_name):
    def detach(apps, schema_editor):
        if _is_done(schema_editor, table, uniq_name):
            return
        for name, pending in _attached_partitions(schema_editor, table).items():
            mode = 'FINALIZE' if pending else 'CONCURRENTLY'
            schema_editor.execute(f'ALTER TABLE {schema_editor.quote_name(table)} DETACH PARTITION {schema_editor.quote_name(name)} {mode}')

    return detach


def _attach_partitions(table, uniq_name):
    def attach(apps, schema_editor):
        if _is_done(schema_editor, table, uniq_name):
            return
        attached = _attached_partitions(schema_editor, table)
        with schema_editor.connection.cursor() as cursor:
            names = schema_editor.connection.introspection.table_names(cursor)
        for name in names:
            hour = re.fullmatch(rf'{table}_(\d{{8}}_\d{{2}})', name)
            if hour is None or name in attached:
                continue
            start = datetime.strptime(hour[1], '%Y%m%d_%H').replace(tzinfo=timezone.utc)
            schema_editor.execute(
                f'ALTER TABLE {schema_editor.quote_name(table)} ATTACH PARTITION {schema_editor.quote_name(name)} FOR VALUES FROM (%s) TO (%s)',
                [start, start + timedelta(hours=1)],
            )

    return attach


def _table_operations(table, fk_column, old_index):
    model_name = table.removeprefix('main_')
    fk_field = fk_column.removesuffix('_id')
    uniq_name = f'{table}_counter_uniq'
    return [
        dbawaremigrations.RunPython(_detach_partitions(table, uniq_name), migrations.RunPython.noop, sqlite_code=migrations.RunPython.noop),
        dbawaremigrations.RemoveIndex(model_name=model_name, name=old_index),
        dbawaremigrations.RunPython(_attach_partitions(table, uniq_name), migrations.RunPython.noop, sqlite_code=migrations.RunPython.noop),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                dbawaremigrations.RunSQL(
                    sql=f'CREATE UNIQUE INDEX IF NOT EXISTS "{uniq_name}" ON ONLY "{table}" ("{fk_column}", "job_created", "counter")',
                    reverse_sql=f'DROP INDEX IF EXISTS "{uniq_name}"',
                    sqlite_sql=dbawaremigrations.RunSQL.noop,
                    sqlite_reverse_sql=dbawaremigrations.RunSQL.noop,
                ),
            ],
            state_operations=[
                migrations.AddConstraint(
                    model_name=model_name,
                    constraint=models.UniqueConstraint(models.F(fk_field), models.F('job_created'), models.F('counter'), name=uniq_name),
                ),
            ],
        ),
    ]


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('main', '0214_instance_departed_at'),
    ]

    operations = [op for row in EVENT_TABLES for op in _table_operations(*row)]
