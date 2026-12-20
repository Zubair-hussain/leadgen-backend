"""Pick the database at start-up: the main one, or the backup when Neon has cut the main one off.

Neon's free plan refuses every connection once a project uses its monthly compute or data allowance
("Your account or project has exceeded the quota"). When that happens and DATABASE_URL_BACKUP is set, the app
starts on the backup instead. Only a quota or limit refusal switches; a network blip does not, so the two
databases are never both written to because of a timeout. The next cold start checks again, so the app goes back
to the main database by itself once Neon restores it.
"""
import logging

logger = logging.getLogger(__name__)

QUOTA_WORDS = ('exceeded the quota', 'quota exceeded', 'compute time quota', 'data transfer quota',
               'project size limit', 'exceeded the compute', 'exceeded the data transfer')


def is_quota_error(message):
    text = str(message).lower()
    return any(word in text for word in QUOTA_WORDS)


def main_is_cut_off(config, connect=None):
    """True only when the main database answers with a quota or limit refusal."""
    if connect is None:
        import psycopg2  # pylint: disable=import-outside-toplevel
        connect = psycopg2.connect
    options = dict(config.get('OPTIONS') or {})
    options['connect_timeout'] = 5
    try:
        conn = connect(dbname=config['NAME'], user=config['USER'], password=config['PASSWORD'], host=config['HOST'],
                       port=config['PORT'], **options)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        if is_quota_error(exc):
            logger.error('Main database refused with a quota error; using the backup database')
            return True
        return False
    conn.close()
    return False
