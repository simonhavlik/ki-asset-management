"""
Main blueprint for public pages.

This module handles all public-facing routes including the landing page,
about page, and legal pages (privacy, terms).

Routes:
    /           : Landing page with team info and performance highlights
    /about      : About the club and platform
    /privacy    : Privacy policy
    /terms      : Terms of service
    /wall       : Public ideas wall
"""

from flask import Blueprint, render_template, redirect, url_for, current_app, request, flash, abort
from flask_login import current_user, login_required
from datetime import datetime, date, timedelta
from sqlalchemy import func

from ..extensions import db
from ..models import Analysis, Vote, PerformanceCalculation, User, CsvUpload, Idea, IdeaComment, BlogPost
from ..utils.performance import get_vote_counts_for_analyses
from ..security import rate_limit, InputValidator, sanitize_input

# Create blueprint for main routes
main_bp = Blueprint('main', __name__, template_folder='../templates/main')


def get_benchmark_price_on_date(ticker, target_date):
    """Get cached benchmark price on or before target_date."""
    from ..models import BenchmarkPrice
    price = BenchmarkPrice.query.filter(
        BenchmarkPrice.ticker == ticker,
        BenchmarkPrice.date <= target_date
    ).order_by(BenchmarkPrice.date.desc()).first()
    return float(price.close_price) if price else None


def get_benchmark_return(ticker: str, days: int = 365) -> float:
    """
    Get benchmark return using cached BenchmarkPrice data.
    Falls back to approximate calculation if no cached data.
    Uses same logic as Board page.
    
    Args:
        ticker: ETF ticker (e.g., 'SPY', 'VT', 'EEMS')
        days: Number of days to look back
        
    Returns:
        Percentage return over the period
    """
    try:
        end_date = date.today()
        start_date = end_date - timedelta(days=days)
        
        # Get start and end prices from cache (same as Board page)
        start_price = get_benchmark_price_on_date(ticker, start_date)
        end_price = get_benchmark_price_on_date(ticker, end_date)
        
        if start_price and end_price:
            return ((end_price - start_price) / start_price) * 100
    except Exception as e:
        current_app.logger.warning(f"Error getting cached benchmark for {ticker}: {e}")
    
    # Fallback to approximate calculation
    annual_returns = {'SPY': 10.0, 'VT': 9.0, 'EEMS': 7.0}
    annual = annual_returns.get(ticker, 8.0)
    years = days / 365.0
    return ((1 + annual/100) ** years - 1) * 100


def get_portfolio_1yr_return():
    """
    Calculate portfolio 1-year return using cached PerformanceCalculation data.
    No live API calls - uses pre-calculated returns from database.
    """
    from ..models import Vote
    
    try:
        # Optimized: Fetch vote counts in single query instead of N+1
        all_watchlist = Analysis.query.filter_by(status='On Watchlist').all()
        analysis_ids = [a.id for a in all_watchlist]
        vote_counts = get_vote_counts_for_analyses(analysis_ids)
        
        # Get Board-approved positions (votes_yes > votes_no)
        approved_analysis_ids = [a.id for a in all_watchlist if vote_counts.get(a.id, {'yes': 0, 'no': 0})['yes'] > vote_counts.get(a.id, {'yes': 0, 'no': 0})['no']]
        
        if not approved_analysis_ids:
            return None
        
        # Use cached PerformanceCalculation data (no live API calls)
        total_return = 0.0
        count = 0
        
        for analysis_id in approved_analysis_ids:
            perf = PerformanceCalculation.query.filter_by(
                analysis_id=analysis_id
            ).order_by(PerformanceCalculation.calculation_date.desc()).first()
            
            if perf:
                total_return += float(perf.return_pct)
                count += 1
        
        if count > 0:
            return round(total_return / count, 2)
        return None
    except Exception as e:
        current_app.logger.warning(f"Error calculating portfolio return: {e}")
        return None


def get_dashboard_stats(purchased_only=False):
    """
    Get dashboard statistics for the main page.
    
    Returns:
        dict: Statistics including:
            - total_users: Number of analysts/users
            - total_analyses: Total number of analyses
            - approved_analyses: Number of 'On Watchlist' analyses
            - portfolio_positions: Number of Board-approved positions (votes_yes > votes_no)
            - portfolio_return: Average 1-year return of Board portfolio (for fair benchmark comparison)
            - portfolio_return_inception: Average return since inception
            - portfolio_updated: Date of last portfolio calculation
            - total_meetings: Total unique meeting dates
            - benchmark_spy: S&P 500 1-year return
            - benchmark_ftse: FTSE All-World 1-year return
            - benchmark_eems: Emerging Markets 1-year return
    """
    try:
        # Get total users count (analysts)
        total_users = User.query.count()
        
        # Get total analyses count
        total_analyses = Analysis.query.count()
        
        # Get approved analyses count (On Watchlist + Portfolio)
        approved_analyses = Analysis.query.filter(
            Analysis.status.in_(['On Watchlist', 'Portfolio'])
        ).count()
        
        # Get total meetings - count unique analysis dates (each date = one meeting)
        total_meetings = db.session.query(func.count(func.distinct(Analysis.analysis_date))).scalar() or 0
        
        approved_analysis_ids = []
        entry_date_map = {}
        earliest_date = None
        if purchased_only:
            from ..models import PortfolioPurchase
            purchases = PortfolioPurchase.query.all()
            approved_analysis_ids = list({p.analysis_id for p in purchases})
            for p in purchases:
                if p.purchase_date:
                    entry_date_map[p.analysis_id] = p.purchase_date
            earliest_date = min((p.purchase_date for p in purchases if p.purchase_date), default=None)
        else:
            all_watchlist = Analysis.query.filter(
                Analysis.status.in_(['On Watchlist', 'Portfolio'])
            ).all()
            vote_counts = get_vote_counts_for_analyses([a.id for a in all_watchlist])
            for analysis in all_watchlist:
                votes = vote_counts.get(analysis.id, {'yes': 0, 'no': 0})
                if votes['yes'] > votes['no']:
                    approved_analysis_ids.append(analysis.id)
                    if analysis.analysis_date:
                        entry_date_map[analysis.id] = analysis.analysis_date
                    if earliest_date is None or (analysis.analysis_date and analysis.analysis_date < earliest_date):
                        earliest_date = analysis.analysis_date

        portfolio_positions = len(approved_analysis_ids)
        
        # Calculate since-inception return AND apples-to-apples matched-window benchmark returns
        portfolio_return = None
        portfolio_return_inception = None
        portfolio_updated = None
        days_since_inception = 365  # default to 1 year
        matched_windows = []
        
        if approved_analysis_ids:
            total_return = 0.0
            count = 0
            latest_date = None
            
            for analysis_id in approved_analysis_ids:
                perf = PerformanceCalculation.query.filter_by(
                    analysis_id=analysis_id
                ).order_by(PerformanceCalculation.calculation_date.desc()).first()
                
                if perf:
                    total_return += float(perf.return_pct)
                    count += 1
                    if latest_date is None or perf.calculation_date > latest_date:
                        latest_date = perf.calculation_date
                    ed = entry_date_map.get(analysis_id)
                    if ed and perf.calculation_date:
                        matched_windows.append((ed, perf.calculation_date))
            
            if count > 0:
                portfolio_return_inception = round(total_return / count, 2)
                portfolio_return = portfolio_return_inception
                portfolio_updated = latest_date
                
                if earliest_date:
                    days_since_inception = (date.today() - earliest_date).days
        
        def _matched_bm(ticker):
            if matched_windows:
                from ..models import BenchmarkPrice
                arr = [(r.date, float(r.close_price)) for r in BenchmarkPrice.query.filter_by(
                    ticker=ticker
                ).order_by(BenchmarkPrice.date.asc()).all()]
                vals = []
                for start_dt, end_dt in matched_windows:
                    sp = next((p for d, p in arr if d >= start_dt), None)
                    ep = next((p for d, p in reversed(arr) if d <= end_dt), None)
                    if sp and ep and sp > 0:
                        vals.append(((ep - sp) / sp) * 100.0)
                if vals:
                    return sum(vals) / len(vals)
            return get_benchmark_return(ticker, days_since_inception)

        benchmark_spy = _matched_bm('SPY')
        benchmark_ftse = _matched_bm('VT')
        benchmark_eems = _matched_bm('EEMS')
        
        # Calculate portfolio risk metrics from the actual monthly time series
        portfolio_metrics = calculate_portfolio_metrics(
            approved_analysis_ids,
            portfolio_return,
            purchased_only=purchased_only,
            benchmark_spy=benchmark_spy,
            days_since_inception=days_since_inception,
        )
        alpha_eems = (
            round(portfolio_return - benchmark_eems, 2)
            if (portfolio_return is not None and benchmark_eems is not None)
            else None
        )
        
        return {
            'total_users': total_users,
            'total_analyses': total_analyses,
            'approved_analyses': approved_analyses,
            'portfolio_positions': portfolio_positions,
            'total_meetings': total_meetings,
            'portfolio_return': portfolio_return,
            'portfolio_return_inception': portfolio_return_inception,
            'portfolio_updated': portfolio_updated,
            'benchmark_spy': round(benchmark_spy, 2),
            'benchmark_ftse': round(benchmark_ftse, 2),
            'benchmark_eems': round(benchmark_eems, 2),
            'alpha_eems': alpha_eems,
            **portfolio_metrics
        }
    except Exception:
        # Only the central publisher calls this; retain the previous snapshot
        # when the data source fails instead of publishing fabricated defaults.
        raise


def calculate_portfolio_metrics(approved_analysis_ids, portfolio_return,
                                purchased_only=False, benchmark_spy=None,
                                days_since_inception=365):
    """
    Calculate portfolio risk metrics from the monthly portfolio time series.

    Uses time-series monthly returns (compoundable peak-to-trough drawdown,
    annualised monthly volatility, covariance/variance beta vs SPY, and actual
    excess return over SPY) instead of cross-sectional position dispersion.
    """
    try:
        import math

        if not approved_analysis_ids:
            return {
                'max_drawdown': None,
                'volatility': None,
                'beta': None,
                'alpha_spy': None,
                'sharpe_ratio': None,
                'win_rate': None
            }

        winning_positions = 0
        total_positions = 0
        for analysis_id in approved_analysis_ids:
            perf = PerformanceCalculation.query.filter_by(
                analysis_id=analysis_id
            ).order_by(PerformanceCalculation.calculation_date.desc()).first()
            if perf and perf.return_pct is not None:
                total_positions += 1
                if float(perf.return_pct) > 0:
                    winning_positions += 1

        if total_positions == 0:
            return {
                'max_drawdown': None,
                'volatility': None,
                'beta': None,
                'alpha_spy': None,
                'sharpe_ratio': None,
                'win_rate': None
            }

        win_rate = (winning_positions / total_positions) * 100

        # Build time-series risk metrics from the monthly portfolio series
        max_drawdown = None
        volatility = None
        beta = None
        sharpe_ratio = None

        try:
            from ..admin.routes import get_portfolio_series
            series = get_portfolio_series(purchased_only=purchased_only, years=None)
        except Exception:
            series = None

        port_vals = (series or {}).get('portfolio_series') or []
        spy_vals = (series or {}).get('spy_series') or []

        # Strip leading placeholder zeros before the first active priced position
        first_active = next((i for i, v in enumerate(port_vals) if v != 0), None)
        if first_active is not None:
            start_idx = max(0, first_active - 1)
            p_curve = [1.0 + float(v) / 100.0 for v in port_vals[start_idx:]]
            s_curve = [1.0 + float(v) / 100.0 for v in spy_vals[start_idx:]] if len(spy_vals) == len(port_vals) else []

            # Peak-to-trough max drawdown in %
            peak = p_curve[0]
            mdd = 0.0
            for val in p_curve:
                if val > peak:
                    peak = val
                if peak > 0:
                    dd = ((peak - val) / peak) * 100.0
                    if dd > mdd:
                        mdd = dd
            max_drawdown = mdd

            # Monthly percentage returns for volatility, Sharpe, and beta
            p_rets = [((p_curve[i] / p_curve[i - 1]) - 1.0) * 100.0
                      for i in range(1, len(p_curve)) if p_curve[i - 1] > 0]
            if len(p_rets) >= 2:
                mean_p = sum(p_rets) / len(p_rets)
                var_p = sum((r - mean_p) ** 2 for r in p_rets) / (len(p_rets) - 1)
                volatility = math.sqrt(var_p) * math.sqrt(12)

                if volatility and volatility > 0 and portfolio_return is not None:
                    years = max((days_since_inception or 365) / 365.0, 0.25)
                    if portfolio_return > -100:
                        ann_ret = ((1.0 + portfolio_return / 100.0) ** (1.0 / years) - 1.0) * 100.0
                    else:
                        ann_ret = portfolio_return
                    sharpe_ratio = (ann_ret - 3.0) / volatility

            if len(s_curve) == len(p_curve) and len(p_rets) >= 3:
                s_rets = [((s_curve[i] / s_curve[i - 1]) - 1.0) * 100.0
                          for i in range(1, len(s_curve)) if s_curve[i - 1] > 0]
                if len(s_rets) == len(p_rets):
                    mean_p = sum(p_rets) / len(p_rets)
                    mean_s = sum(s_rets) / len(s_rets)
                    var_s = sum((r - mean_s) ** 2 for r in s_rets) / (len(s_rets) - 1)
                    if var_s > 0:
                        cov = sum((p - mean_p) * (s - mean_s) for p, s in zip(p_rets, s_rets)) / (len(p_rets) - 1)
                        beta = cov / var_s

        alpha_spy = (
            (portfolio_return - benchmark_spy)
            if (portfolio_return is not None and benchmark_spy is not None)
            else None
        )

        return {
            'max_drawdown': round(max_drawdown, 2) if max_drawdown is not None else None,
            'volatility': round(volatility, 2) if volatility is not None else None,
            'beta': round(beta, 2) if beta is not None else None,
            'alpha_spy': round(alpha_spy, 2) if alpha_spy is not None else None,
            'sharpe_ratio': round(sharpe_ratio, 2) if sharpe_ratio is not None else None,
            'win_rate': round(win_rate, 1) if win_rate is not None else None
        }

    except Exception as e:
        current_app.logger.warning(f"Error calculating portfolio metrics: {e}")
        return {
            'max_drawdown': None,
            'volatility': None,
            'beta': None,
            'alpha_spy': None,
            'sharpe_ratio': None,
            'win_rate': None
        }


def get_portfolio_chart_data(method='incremental'):
    """
    Get portfolio performance chart data for the main page hero section.
    Shows all approved (board-approved) positions since inception.
    
    Uses incremental equal-weight rebalancing by default for realistic
    portfolio simulation, or simple equal-weighting if specified.
    
    Args:
        method: 'incremental' (default) or 'equal' - calculation method
    
    Returns:
        Dict with dates and portfolio/benchmark series or None if no data
    """
    from ..models import Vote
    from ..utils.presentation_export import generate_portfolio_chart_series
    
    try:
        # Optimized: Fetch vote counts in single query instead of N+1
        all_watchlist = Analysis.query.filter_by(status='On Watchlist').all()
        analysis_ids_all = [a.id for a in all_watchlist]
        vote_counts = get_vote_counts_for_analyses(analysis_ids_all)
        
        # Get Board-approved analyses (votes_yes > votes_no)
        analyses = [a for a in all_watchlist if vote_counts.get(a.id, {'yes': 0, 'no': 0})['yes'] > vote_counts.get(a.id, {'yes': 0, 'no': 0})['no']]
        
        if not analyses:
            return None
        
        # Get analysis IDs
        analysis_ids = [a.id for a in analyses]
        
        # Use centralized function with selected method
        series_data = generate_portfolio_chart_series(analysis_ids, years=None, method=method)
        
        if not series_data or not series_data.get('dates'):
            return None
        
        # Get benchmark series
        import pandas as pd
        dates = pd.to_datetime(series_data['dates'])
        earliest_date = analyses[0].analysis_date
        
        spy_series = []
        vt_series = []
        eems_series = []
        
        for d in dates:
            current_date = d.date()
            spy_series.append(_get_benchmark_return_for_date('SPY', earliest_date, current_date))
            vt_series.append(_get_benchmark_return_for_date('VT', earliest_date, current_date))
            eems_series.append(_get_benchmark_return_for_date('EEMS', earliest_date, current_date))
        
        return {
            'dates': series_data['dates'],
            'portfolio_series': series_data['values'],
            'spy_series': spy_series,
            'vt_series': vt_series,
            'eems_series': eems_series,
            'method': method
        }
    except Exception as e:
        current_app.logger.warning(f"Error generating portfolio chart data: {e}")
        raise


def _get_benchmark_return_for_date(ticker: str, start_date: date, end_date: date) -> float:
    """Get benchmark return from start_date to end_date."""
    from ..models import BenchmarkPrice
    
    try:
        start_price = BenchmarkPrice.query.filter(
            BenchmarkPrice.ticker == ticker,
            BenchmarkPrice.date <= start_date
        ).order_by(BenchmarkPrice.date.desc()).first()
        
        end_price = BenchmarkPrice.query.filter(
            BenchmarkPrice.ticker == ticker,
            BenchmarkPrice.date <= end_date
        ).order_by(BenchmarkPrice.date.desc()).first()
        
        if start_price and end_price:
            return round(((float(end_price.close_price) - float(start_price.close_price)) / 
                         float(start_price.close_price)) * 100, 2)
    except Exception:
        pass
    
    # Fallback: calculate approximate return based on days
    days = (end_date - start_date).days
    annual_returns = {'SPY': 10.0, 'VT': 9.0, 'EEMS': 7.0}
    annual = annual_returns.get(ticker, 8.0)
    years = days / 365.0
    return round(((1 + annual/100) ** years - 1) * 100, 2)


@main_bp.route('/')
def index():
    """
    Landing page - Premium public homepage.
    
    This page is now displayed to all visitors including authenticated users.
    Uses aggressive caching to minimize Neon DB compute unit usage.
    
    Returns:
        Rendered index.html template with cached stats
    """
    # Use cached data to avoid DB calls (Neon optimization)
    from ..utils.neon_cache import (
        get_cached_main_stats,
        get_cached_purchased_main_stats,
        get_cached_board_portfolio_series,
        get_cached_growth_timeline,
        get_cached_top_sectors,
        get_cached_regional_alpha,
        get_cached_halfyear_momentum,
        get_cached_featured_research
    )
    
    from ..utils.site_content import get_public_portfolio_mode
    public_portfolio_mode = get_public_portfolio_mode()
    purchased = public_portfolio_mode == 'purchased'
    stats = get_cached_purchased_main_stats() if purchased else get_cached_main_stats()
    chart_data = get_cached_board_portfolio_series(purchased_only=purchased, years=None)
    growth_data = get_cached_growth_timeline()
    top_sectors = get_cached_top_sectors()
    regional_alpha = get_cached_regional_alpha()
    halfyear_momentum = get_cached_halfyear_momentum()
    featured_research = get_cached_featured_research(limit=6)
    from ..utils.site_content import get_partners, get_market_tape
    partners = get_partners()
    market_tape = get_market_tape()
    
    return render_template('main/index.html', 
                         stats=stats, 
                         chart_data=chart_data,
                         growth_data=growth_data,
                         top_sectors=top_sectors,
                         regional_alpha=regional_alpha,
                         halfyear_momentum=halfyear_momentum,
                         featured_research=featured_research, partners=partners,
                         market_tape=market_tape, public_portfolio_mode=public_portfolio_mode)


@main_bp.route('/about')
def about():
    """
    About page - Detailed information about the platform.
    
    Returns:
        Rendered about.html template
    """
    return render_template('main/about.html')


@main_bp.route('/privacy')
def privacy():
    """
    Privacy policy page.
    
    Returns:
        Rendered privacy.html template
    """
    return render_template('main/privacy.html')


@main_bp.route('/terms')
def terms():
    """
    Terms of service page.

    Returns:
        Rendered terms.html template
    """
    return render_template('main/terms.html')


@main_bp.route('/methodology')
def methodology():
    """
    Calculation methodology page.

    Provides detailed documentation of all mathematical formulas and
    calculation methods used in the platform.

    Returns:
        Rendered methodology.html template
    """
    return render_template('main/methodology.html')


@main_bp.route('/health')
def health_check():
    """
    Health check endpoint for monitoring services (e.g., UptimeRobot).
    Returns 200 OK without hitting the database to save Neon CU-hours.
    
    Returns:
        JSON with status and timestamp
    """
    from datetime import datetime
    return {
        'status': 'healthy',
        'timestamp': datetime.utcnow().isoformat(),
        'neon_optimize': True
    }
