"""Regression tests for benchmark persistence, Portfolio status handling, and series dates."""
from datetime import date
import pandas as pd
import pytest

from app import create_app
from app.extensions import db


@pytest.fixture()
def app():
    application = create_app()
    with application.app_context():
        db.create_all()
        yield application


def test_full_recalc_persists_benchmark_prices(app, monkeypatch):
    from app.models import BenchmarkPrice
    from app.utils import full_recalc

    sample_df = pd.DataFrame([
        {'Date': date(2026, 12, 23), 'close_price': 735.0},
        {'Date': date(2026, 12, 24), 'close_price': 740.23},
    ])

    with app.app_context():
        BenchmarkPrice.query.filter(
            BenchmarkPrice.ticker == 'SPY',
            BenchmarkPrice.date >= date(2026, 12, 20),
        ).delete()
        db.session.commit()

        monkeypatch.setattr('app.utils.yahooquery_helper.fetch_benchmark_prices',
                            lambda ticker, start, end: sample_df if ticker == 'SPY' else pd.DataFrame())
        monkeypatch.setattr('app.utils.unified_calculator.recalculate_all_unified',
                            lambda force=False: {})
        monkeypatch.setattr('app.utils.neon_cache.warm_public_caches', lambda *a, **k: [])
        monkeypatch.setattr(full_recalc, '_warm_dashboards', lambda *a, **k: None)
        monkeypatch.setattr('app.utils.company_fundamentals.refresh_fundamentals',
                            lambda progress=None: {'updated': 0, 'fresh': 0, 'failed': 0})

        full_recalc._run_full_recalculation('manual')

        rows = (BenchmarkPrice.query.filter_by(ticker='SPY')
                .order_by(BenchmarkPrice.date.asc()).all())
        dates = [r.date for r in rows]
        assert date(2026, 12, 23) in dates
        assert date(2026, 12, 24) in dates


def test_unified_calculator_includes_portfolio_status_and_monotonic_dates(app):
    from app.models import Analysis, Company, PerformanceCalculation, StockPrice
    from app.utils.unified_calculator import UnifiedDataCalculator

    with app.app_context():
        comp = Company(name='Test Portfolio Co', ticker_symbol='TSTPF')
        db.session.add(comp)
        db.session.flush()
        analysis = Analysis(company_id=comp.id, analysis_date=date(2025, 3, 31), status='Portfolio')
        db.session.add(analysis)
        db.session.flush()
        db.session.add(StockPrice(company_id=comp.id, date=date(2025, 3, 31), close_price=100.0))
        db.session.add(StockPrice(company_id=comp.id, date=date(2025, 6, 30), close_price=115.0))
        db.session.add(PerformanceCalculation(
            analysis_id=analysis.id, calculation_date=date(2025, 6, 30),
            price_at_analysis=100.0, price_current=115.0, return_pct=15.0,
        ))
        db.session.commit()

        calc = UnifiedDataCalculator()
        items = calc._get_all_analyses_with_companies()
        ids = [i['analysis_id'] for i in items]
        assert analysis.id in ids

        perf_map = {analysis.id: {'return_pct': 15.0, 'annualized_return': 15.0}}
        calc._unified_data = calc._build_unified_dataset(items, perf_map)
        assert analysis.id in calc._get_analysis_ids_for_view('all_approved')
        assert analysis.id in calc._get_analysis_ids_for_view('approved_neutral')

        series = calc._calculate_series_for_analyses([analysis.id], years=None, method='incremental')
        assert series is not None
        dates = series['dates']
        assert dates == sorted(dates), f'Non-monotonic dates: {dates[:5]}'
        assert len(dates) == len(set(dates)), f'Duplicate dates: {dates[:5]}'


def test_notion_reconcile_prunes_orphans_and_preserves_protected(app):
    from app.models import Analysis, Company, PortfolioPurchase
    from app.utils.notion_import import _reconcile_notion_snapshot

    with app.app_context():
        c1 = Company(name='Keep Co', ticker_symbol='KEEP')
        c2 = Company(name='Removed Co', ticker_symbol='RMVD')
        c3 = Company(name='Purchased Orphan', ticker_symbol='PURC')
        db.session.add_all([c1, c2, c3])
        db.session.flush()

        a1 = Analysis(company_id=c1.id, analysis_date=date(2026, 11, 2), status='On Watchlist')
        a1_dup = Analysis(company_id=c1.id, analysis_date=date(2026, 11, 2), status='To Be Announced')
        a2 = Analysis(company_id=c2.id, analysis_date=date(2026, 11, 9), status='To Be Announced')
        a3 = Analysis(company_id=c3.id, analysis_date=date(2026, 11, 16), status='Portfolio')
        db.session.add_all([a1, a1_dup, a2, a3])
        db.session.flush()
        db.session.add(PortfolioPurchase(analysis_id=a3.id, purchase_date=date(2026, 11, 16), added_by=1))
        db.session.commit()

        # Build snapshot containing Keep Co (plus other existing rows so >=50% guard passes)
        existing_rows = (db.session.query(Analysis, Company)
                         .join(Company, Analysis.company_id == Company.id).all())
        lines = ['Company,Date,Status']
        for a, c in existing_rows:
            if a.id in (a2.id, a3.id, a1_dup.id):
                continue
            lines.append(f'"{c.name}",{a.analysis_date.isoformat()},{a.status}')
        csv_text = '\n'.join(lines) + '\n'

        pruned = _reconcile_notion_snapshot(csv_text)
        assert pruned == 2
        assert db.session.get(Analysis, a1.id) is not None
        assert db.session.get(Analysis, a1_dup.id) is None
        assert db.session.get(Analysis, a2.id) is None
        assert db.session.get(Analysis, a3.id) is not None

