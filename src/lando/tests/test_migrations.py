from io import StringIO

import pytest
from django.core.management import call_command
from django.db.migrations.loader import MigrationLoader
from django.test import override_settings


def test_no_migration_conflicts():
    """Test that each app's migration graph has exactly one leaf node."""
    # `connection=None` skips the DB. `MIGRATION_MODULES={}` defeats
    # `pytest-django`'s `--no-migrations` patch, which would otherwise
    # hide every migration from the loader once `django_db_setup` runs.
    with override_settings(MIGRATION_MODULES={}):
        loader = MigrationLoader(connection=None, ignore_no_migrations=True)
        conflicts = loader.detect_conflicts()

    assert not conflicts, (
        "Conflicting migrations detected (multiple leaf nodes per app): "
        f"{conflicts}. Check any new migration files that may need to be "
        "regenerated."
    )


@pytest.mark.django_db
def test_no_unmade_migrations():
    """Test that lando makemigrations will not generate any new migrations."""
    out = StringIO()
    with override_settings(MIGRATION_MODULES={}):
        try:
            call_command("makemigrations", "--check", stdout=out)
        except SystemExit:
            pass
    assert out.getvalue().strip() == "No changes detected", (
        "Unmade migrations detected. Run lando makemigrations."
    )
