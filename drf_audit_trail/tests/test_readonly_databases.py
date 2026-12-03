from contextlib import contextmanager
from unittest import mock

from django.core.management import CommandError, call_command
from django.db.utils import DatabaseError
from django.test import SimpleTestCase, override_settings

from drf_audit_trail import readonly_triggers
from drf_audit_trail.database_router import DRFAuditTrail
from drf_audit_trail.pg_audit_models import signals as pg_audit_signals
from drf_audit_trail.pg_audit_models.management.commands import (
    sync_pg_audit_triggers as sync_command,
)
from drf_audit_trail.readonly_triggers import sync_readonly_triggers
from drf_audit_trail.settings import get_readonly_databases, is_readonly_database


MODEL_SPECS = (("drf_audit_trail", "RequestAuditEvent"),)
READONLY_ALIAS = "legacy_readonly"
REQUEST_AUDIT_TABLE = "drf_audit_trail_requestauditevent"


class FakeCursor:
    def __init__(self, error=None):
        self.error = error
        self.executed = []

    def execute(self, sql, params=None):
        if self.error is not None:
            raise self.error
        self.executed.append(sql)


class FakeConnection:
    def __init__(self, table_names=(), error=None, vendor="postgresql"):
        self.vendor = vendor
        self.alias = "default"
        self.introspection = mock.Mock(table_names=mock.Mock(return_value=table_names))
        self.ops = mock.Mock(quote_name=lambda name: f'"{name}"')
        self.cursor_object = FakeCursor(error=error)

    @contextmanager
    def cursor(self):
        yield self.cursor_object


class ReadonlyDatabasesSettingTestCase(SimpleTestCase):
    def test_no_database_should_be_readonly_by_default(self):
        self.assertEqual(get_readonly_databases(), ())
        self.assertFalse(is_readonly_database("default"))

    @override_settings(DRF_AUDIT_TRAIL_READONLY_DATABASES=[READONLY_ALIAS])
    def test_listed_alias_should_be_readonly(self):
        self.assertTrue(is_readonly_database(READONLY_ALIAS))
        self.assertFalse(is_readonly_database("default"))
        self.assertFalse(is_readonly_database(None))

    @override_settings(DRF_AUDIT_TRAIL_READONLY_DATABASES=READONLY_ALIAS)
    def test_single_string_should_be_accepted(self):
        self.assertEqual(get_readonly_databases(), (READONLY_ALIAS,))
        self.assertTrue(is_readonly_database(READONLY_ALIAS))


@override_settings(DRF_AUDIT_TRAIL_READONLY_DATABASES=[READONLY_ALIAS])
class ReadonlyDatabaseProtectTriggersTestCase(SimpleTestCase):
    def test_protect_trigger_sync_should_not_touch_a_readonly_database(self):
        connections = mock.MagicMock()

        with mock.patch.object(readonly_triggers, "connections", connections):
            status = sync_readonly_triggers(MODEL_SPECS, using=READONLY_ALIAS)

        self.assertIsNone(status)
        connections.__getitem__.assert_not_called()


@override_settings(DRF_AUDIT_TRAIL_READONLY_DATABASES=[READONLY_ALIAS])
class ReadonlyDatabasePgAuditTestCase(SimpleTestCase):
    def test_database_should_never_be_reported_as_ready(self):
        self.assertFalse(pg_audit_signals.is_pg_audit_database_ready(READONLY_ALIAS))

    def test_sync_should_not_run_ddl_on_a_readonly_database(self):
        connection = mock.MagicMock()
        connection.vendor = "postgresql"

        with mock.patch.object(
            pg_audit_signals, "connections", {READONLY_ALIAS: connection}
        ):
            with mock.patch.object(
                pg_audit_signals, "get_pg_audit_trigger_status"
            ) as get_status:
                with self.assertLogs(pg_audit_signals.logger, level="WARNING") as logs:
                    pg_audit_signals.sync_pg_audit_triggers(using=READONLY_ALIAS)

        connection.cursor.assert_not_called()
        get_status.assert_called_once()
        self.assertIn("DRF_AUDIT_TRAIL_READONLY_DATABASES", logs.output[0])

    def test_startup_sync_should_skip_a_readonly_database(self):
        with mock.patch.object(
            pg_audit_signals, "is_pg_audit_database_ready"
        ) as is_ready:
            status = pg_audit_signals.sync_pg_audit_triggers_on_start(
                using=READONLY_ALIAS
            )

        self.assertIsNone(status)
        is_ready.assert_not_called()

    def test_post_migrate_hook_should_skip_a_readonly_database(self):
        connections = mock.MagicMock()

        with mock.patch.object(pg_audit_signals, "connections", connections):
            with mock.patch.object(pg_audit_signals, "sync_pg_audit_triggers") as sync:
                pg_audit_signals.run_custom_post_migrate_hook(
                    sender=None, using=READONLY_ALIAS
                )

        sync.assert_not_called()
        connections.__getitem__.assert_not_called()

    def test_router_should_not_allow_migrations_on_a_readonly_database(self):
        router = DRFAuditTrail()

        self.assertIs(router.allow_migrate(READONLY_ALIAS, "pg_audit_models"), False)
        self.assertIs(router.allow_migrate(READONLY_ALIAS, "drf_audit_trail"), False)
        self.assertIs(router.allow_migrate(READONLY_ALIAS, "core"), False)

    def test_command_should_fail_explaining_the_database_is_readonly(self):
        status = {
            "database_alias": READONLY_ALIAS,
            "database_vendor": "postgresql",
            "audited_tables": (),
            "triggered_tables": (),
            "missing_tables": (),
            "readonly_database": True,
        }

        # The command binds the function at import time, so the name is patched
        # in the command module rather than in the signals module.
        with mock.patch.object(
            sync_command, "sync_pg_audit_triggers", return_value=status
        ):
            with self.assertRaisesMessage(
                CommandError, "DRF_AUDIT_TRAIL_READONLY_DATABASES"
            ):
                call_command("sync_pg_audit_triggers", database=READONLY_ALIAS)


class WritableDatabaseTestCase(SimpleTestCase):
    """A database that is not declared read-only keeps the normal behaviour."""

    def test_protect_triggers_should_be_created(self):
        connection = FakeConnection(table_names=(REQUEST_AUDIT_TABLE,))

        with mock.patch.object(
            readonly_triggers, "connections", {"default": connection}
        ):
            status = sync_readonly_triggers(MODEL_SPECS)

        self.assertEqual(status["protected_tables"], (REQUEST_AUDIT_TABLE,))
        # One CREATE FUNCTION plus a DROP/CREATE pair per protected operation.
        self.assertEqual(len(connection.cursor_object.executed), 5)

    def test_sync_should_not_fail_when_the_database_refuses_the_ddl(self):
        connection = FakeConnection(
            table_names=(REQUEST_AUDIT_TABLE,),
            error=DatabaseError("permission denied for table"),
        )

        with mock.patch.object(
            readonly_triggers, "connections", {"default": connection}
        ):
            with self.assertLogs(readonly_triggers.logger, level="WARNING") as logs:
                status = sync_readonly_triggers(MODEL_SPECS)

        self.assertIsNone(status)
        self.assertIn("permission denied for table", logs.output[0])
        self.assertIn("DRF_AUDIT_TRAIL_READONLY_DATABASES", logs.output[0])
