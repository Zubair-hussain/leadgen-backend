"""Sends the lead archive to the second database (DATABASE_URL_2) and keeps everything else on the first.

The two databases are not mirrors: the main one holds live work, the archive holds copies of finished leads.
Without DATABASE_URL_2 the archive table simply lives in the main database.
"""
from django.conf import settings


def _is_archive(app_label, model_name):
    return app_label == 'outreach' and model_name == 'leadarchive'


class ArchiveRouter:
    def _db(self, model):
        return settings.ARCHIVE_DB if _is_archive(model._meta.app_label, model._meta.model_name) else None  # pylint: disable=protected-access

    def db_for_read(self, model, **hints):  # pylint: disable=unused-argument
        return self._db(model)

    def db_for_write(self, model, **hints):  # pylint: disable=unused-argument
        return self._db(model)

    def allow_relation(self, obj1, obj2, **hints):  # pylint: disable=unused-argument
        return None

    def allow_migrate(self, db, app_label, model_name=None, **hints):  # pylint: disable=unused-argument
        if _is_archive(app_label, model_name):
            return db == settings.ARCHIVE_DB
        if db == 'archive':
            return False
        return None
