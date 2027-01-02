"""Import the Notion "Analysis Schedule" database into the app.

One code path shared by three callers:
  * ``flask notion-import`` (manual, from a shell)
  * the Admin "Download from Notion" button (app/admin/routes.py)
  * the autonomous daily job in app/scheduler.py

Notion is a read-only source: this pulls the database, maps its properties to
the CSV columns CsvImporter expects, and imports - it never writes back to
Notion. Re-running is safe: unchanged rows are detected and left alone.
"""

import logging
from datetime import datetime

logger = logging.getLogger(__name__)


def notion_credentials():
    """Return (api_key, database_id) from the environment, then SystemSettings.

    The environment wins because that is where Render sets it; SystemSettings is
    the admin-UI fallback used when the row is present in the database.
    """
    import os
    from ..models import SystemSettings

    api_key = (os.environ.get('NOTION_API_KEY', '')
               or SystemSettings.get('notion_api_key', ''))
    database_id = (os.environ.get('NOTION_DATABASE_ID', '')
                   or SystemSettings.get('notion_database_id', ''))
    return api_key, database_id


import threading
_import_lock = threading.Lock()


def run_notion_import(uploaded_by=None, run_type='manual'):
    """One import across scheduler/manual requests and overlapping deployments."""
    from ..extensions import db
    connection = None
    acquired = False
    if not _import_lock.acquire(blocking=False):
        return {'success': False, 'busy': True, 'error': 'An import is already running'}
    try:
        if db.engine.dialect.name == 'postgresql':
            connection = db.engine.raw_connection()
            cursor = connection.cursor()
            cursor.execute('SELECT pg_try_advisory_lock(%s)', (0x6B696E6F74696F6E,))
            acquired = bool(cursor.fetchone()[0])
            cursor.close()
            connection.commit()
            if not acquired:
                return {'success': False, 'busy': True, 'error': 'An import is already running'}
        return _recorded_notion_import(uploaded_by, run_type)
    finally:
        if connection is not None:
            try:
                if acquired:
                    cursor = connection.cursor()
                    cursor.execute('SELECT pg_advisory_unlock(%s)', (0x6B696E6F74696F6E,))
                    cursor.close()
                    connection.commit()
            finally:
                connection.close()
        _import_lock.release()


def _recorded_notion_import(uploaded_by=None, run_type='manual'):
    from ..extensions import db
    from ..models import MaintenanceRun
    run = MaintenanceRun(job='notion', run_type=run_type, status='running')
    db.session.add(run)
    db.session.commit()
    try:
        stats = _import_notion(uploaded_by)
        run.status = 'completed' if stats.get('success') else 'failed'
        run.details = stats
        run.error = stats.get('error')
        return stats
    except Exception as exc:
        db.session.rollback()
        run.status, run.error = 'failed', str(exc)
        raise
    finally:
        run.completed_at = datetime.utcnow()
        db.session.commit()


def _import_notion(uploaded_by=None):
    """Fetch the Notion database and import it into the analyses table.

    Returns the CsvImporter stats dict (``success`` + ``created``/``updated``/
    ``skipped``/``unchanged``/``blank``/``total``/``errors``). It never raises
    for a Notion or transport problem - it logs and returns ``success: False`` -
    so a scheduled caller can record the outcome and carry on.

    Public caches for the cheap, public pages are invalidated when the import
    actually changed something, so new rows show up without waiting for the
    weekly recalculation. The heavy overview/board/dashboard caches are left to
    that recalculation on purpose.
    """
    from .notion_helper import NotionClient, NotionAPIError, build_notion_column_mapping
    from .csv_import import CsvImporter

    api_key, database_id = notion_credentials()
    if not api_key or not database_id:
        logger.warning(
            'Notion import skipped: NOTION_API_KEY/NOTION_DATABASE_ID are not configured'
        )
        return {'success': False, 'error': 'Notion not configured', 'errors': []}

    client = NotionClient(api_key)
    try:
        properties = client.get_database_properties(database_id)
        column_mapping = build_notion_column_mapping(properties)
        resolved = {prop.strip() or prop: col for prop, col in column_mapping.items()}
        logger.info('Notion column mapping: %s', resolved)
        missing = [col for prop, col in column_mapping.items()
                   if prop.startswith('__missing__')]
        if missing:
            logger.warning(
                'Notion has no property for %s - those columns import empty', missing
            )

        csv_content = client.export_database_as_csv(database_id, column_mapping)
        if not csv_content:
            logger.warning('Notion import: the database returned no rows')
            return {'success': True, 'created': 0, 'updated': 0, 'skipped': 0,
                    'unchanged': 0, 'blank': 0, 'total': 0, 'errors': []}

        importer = CsvImporter(
            csv_content=csv_content,
            filename=f'notion_import_{datetime.now().strftime("%Y%m%d_%H%M%S")}.csv',
            uploaded_by=uploaded_by,
        )
        stats = importer.process()

        if not stats.get('success'):
            logger.error('Notion import failed: %s', stats.get('error'))
            return stats

        pruned = 0
        if not (stats.get('errors') or []):
            pruned = _reconcile_notion_snapshot(csv_content)
            stats['pruned'] = pruned

        changed = stats.get('created', 0) + stats.get('updated', 0) + pruned
        # Read-only sync of KI AM members roster + auto-resolution of unassigned votes.
        try:
            from .member_roster import sync_notion_members
            member_stats = sync_notion_members(api_key=api_key)
            stats['members_sync'] = member_stats
            if member_stats.get('success'):
                logger.info(
                    'Notion members sync done: %s total, %s linked, %s new placeholders, %s unassigned resolved',
                    member_stats.get('total', 0), member_stats.get('linked', 0),
                    member_stats.get('created_placeholders', 0), member_stats.get('resolved_votes', 0),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning('Notion members sync skipped due to error: %s', exc)

        logger.info(
            'Notion import done: %s created, %s updated, %s pruned, %s skipped '
            '(%s blank, %s unchanged), %s errors',
            stats.get('created', 0), stats.get('updated', 0), pruned, stats.get('skipped', 0),
            stats.get('blank', 0), stats.get('unchanged', 0),
            len(stats.get('errors') or []),
        )

        if changed:
            _invalidate_public_pages()
        else:
            logger.info('Notion import changed nothing; caches left as-is')
        return stats

    except NotionAPIError as e:
        logger.error('Notion import failed: %s', e)
        return {'success': False, 'error': str(e), 'errors': []}
    except Exception as e:  # noqa: BLE001 - a scheduled job must not crash the worker
        logger.exception('Notion import failed')
        return {'success': False, 'error': str(e), 'errors': []}


def _reconcile_notion_snapshot(csv_content: str) -> int:
    """Remove unreferenced analyses deleted/rescheduled in Notion (read-only mirror).

    Safety rails:
      - Never runs if the Notion snapshot looks truncated (<50% of current DB rows
        when DB has >=10 rows).
      - Never deletes an analysis referenced by PortfolioPurchase, Vote, or
        PurchaseRecommendation.
      - Deduplicates identical (company_name, analysis_date) rows, keeping the
        row with references/comment or lowest ID.
    """
    import csv
    import io
    from collections import defaultdict
    from datetime import date as _date
    from ..extensions import db
    from ..models import (Analysis, Company, PerformanceCalculation,
                          PortfolioPurchase, PurchaseRecommendation, Vote,
                          analysis_analysts)

    def _parse_dt(raw: str):
        s = (raw or '').strip()
        if not s:
            return None
        try:
            return _date.fromisoformat(s[:10])
        except ValueError:
            pass
        for fmt in ('%B %d, %Y', '%b %d, %Y', '%d.%m.%Y', '%m/%d/%Y', '%Y/%m/%d'):
            try:
                return datetime.strptime(s, fmt).date()
            except ValueError:
                continue
        return None

    live_keys = set()
    reader = csv.DictReader(io.StringIO(csv_content))
    for row in reader:
        name = (row.get('Company') or '').strip()
        dt = _parse_dt(row.get('Date') or '')
        if name and dt:
            live_keys.add((name.lower(), dt))

    if not live_keys:
        return 0

    all_rows = (db.session.query(Analysis, Company)
                .join(Company, Analysis.company_id == Company.id)
                .order_by(Analysis.id.asc())
                .all())
    if len(all_rows) >= 2 and len(live_keys) < len(all_rows) * 0.5:
        logger.warning(
            'Skipping Notion prune: live snapshot (%d) is <50%% of DB (%d)',
            len(live_keys), len(all_rows),
        )
        return 0

    protected = set()
    for model in (PortfolioPurchase, Vote, PurchaseRecommendation):
        protected.update(
            aid for (aid,) in db.session.query(model.analysis_id).distinct().all()
            if aid is not None
        )

    by_key = defaultdict(list)
    to_delete = []
    for analysis, company in all_rows:
        key = ((company.name or '').strip().lower(), analysis.analysis_date)
        if key not in live_keys:
            if analysis.id not in protected:
                to_delete.append(analysis)
        else:
            by_key[key].append(analysis)

    for key, dupes in by_key.items():
        if len(dupes) <= 1:
            continue
        # Keep protected or populated comment row first, then lowest id
        dupes.sort(key=lambda a: (0 if a.id in protected else 1,
                                  0 if (a.comment or '').strip() else 1,
                                  a.id))
        for extra in dupes[1:]:
            if extra.id not in protected:
                to_delete.append(extra)

    if not to_delete:
        return 0

    del_ids = [a.id for a in to_delete]
    db.session.execute(
        analysis_analysts.delete().where(analysis_analysts.c.analysis_id.in_(del_ids))
    )
    PerformanceCalculation.query.filter(
        PerformanceCalculation.analysis_id.in_(del_ids)
    ).delete(synchronize_session=False)
    for a in to_delete:
        db.session.delete(a)
    db.session.commit()
    logger.info('Pruned %d orphaned/duplicate analyses absent from Notion: %s',
                len(del_ids), del_ids)
    return len(del_ids)


def _invalidate_public_pages():
    """Drop the cheap public page caches so imported rows are visible.

    Deliberately not ``invalidate_all_public_cache()``: that also bumps the
    dashboard generation, and re-warming every analyst dashboard is exactly the
    cost the weekly recalculation exists to absorb once, not the daily import.
    """
    from .neon_cache import invalidate_main_cache, invalidate_blog_cache, invalidate_wall_cache

    for name, invalidate in (
        ('main', invalidate_main_cache),
        ('blog', invalidate_blog_cache),
        ('wall', invalidate_wall_cache),
    ):
        try:
            invalidate()
        except Exception as e:  # noqa: BLE001
            logger.warning('Could not invalidate %s cache after Notion import: %s', name, e)
