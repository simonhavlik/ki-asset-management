from flask import Blueprint, render_template, redirect, url_for, flash, request, current_app, send_file, session, jsonify, abort
from flask_login import login_required, current_user
from flask_wtf.csrf import validate_csrf
from werkzeug.utils import secure_filename
import os
import io
import csv
import logging
import secrets
from datetime import datetime, date, timedelta
from decimal import Decimal
from sqlalchemy import desc, func
from sqlalchemy.orm import joinedload, selectinload

from ..extensions import db
from ..models import User, ActivityLog, CsvUpload, Analysis, Company, PerformanceCalculation, AnalystMapping, CompanyTickerMapping, Vote, PortfolioPurchase, PortfolioPurchaseCosts, Idea, IdeaComment, BenchmarkPrice, StockPrice, analysis_analysts, CompanySectorCache, SystemSettings
from .forms import UserEditForm, CreateUserForm, CsvUploadForm, AnalystMappingForm, CompanyTickerForm, SitePartnersForm, PublicPortfolioForm, MaintenanceScheduleForm, PortfolioCostsForm
from ..utils.site_content import get_partners, get_public_portfolio_mode
from ..utils.company_fundamentals import fundamentals_context
from ..utils.csv_import import CsvImporter
from ..utils.performance import PerformanceCalculator, get_vote_counts_for_analyses
from ..utils.email_normalization import normalize_email
from ..email_service import send_password_setup_email
from ..auth.utils import create_password_reset_token
from ..logging_config import describe_series, log_operation

logger = logging.getLogger(__name__)

admin_bp = Blueprint('admin', __name__, template_folder='../templates/admin')

# Helper decorator for admin-only routes
def admin_required(f):
    from functools import wraps
    @wraps(f)
    @login_required
    def decorated_function(*args, **kwargs):
        if not current_user.is_admin:
            flash('Admin access required.', 'danger')
            return redirect(url_for('main.index'))
        return f(*args, **kwargs)
    return decorated_function


def get_portfolio_performance(purchased_only=False):
    """
    Calculate portfolio performance using cached data only (no live API calls).
    
    Args:
        purchased_only: If True, only include purchased stocks. If False, include all approved.
        
    Returns:
        Dict with portfolio performance data
    """
    # Get analyses to include
    if purchased_only:
        purchases = PortfolioPurchase.query.all()
        analysis_ids = [p.analysis_id for p in purchases]
        analyses = Analysis.query.filter(Analysis.id.in_(analysis_ids)).all() if analysis_ids else []
        # Map analysis_id to purchase_date for correct earliest date calculation
        purchase_dates = {p.analysis_id: p.purchase_date for p in purchases}
    else:
        # Optimized: Fetch vote counts in single query instead of N+1
        all_watchlist = Analysis.query.filter(Analysis.status.in_(['On Watchlist', 'Portfolio'])).all()
        analysis_ids = [a.id for a in all_watchlist]
        vote_counts = get_vote_counts_for_analyses(analysis_ids)
        analyses = [a for a in all_watchlist if vote_counts.get(a.id, {'yes': 0, 'no': 0})['yes'] > vote_counts.get(a.id, {'yes': 0, 'no': 0})['no']]
        purchase_dates = {}
    
    if not analyses:
        logger.warning(
            "board.performance: no analyses to include (purchased_only=%s) - "
            "expected Board-approved analyses (yes>no votes) or PortfolioPurchase rows",
            purchased_only,
        )
        return None
    
    # Calculate portfolio returns from cached PerformanceCalculation
    total_return = 0.0
    count = 0
    earliest_date = None
    
    for analysis in analyses:
        perf = PerformanceCalculation.query.filter_by(analysis_id=analysis.id).order_by(desc(PerformanceCalculation.calculation_date)).first()
        if perf:
            total_return += float(perf.return_pct)
            count += 1
            # Use purchase_date if available, otherwise analysis_date
            entry_date = purchase_dates.get(analysis.id, analysis.analysis_date) if purchased_only else analysis.analysis_date
            if earliest_date is None or entry_date < earliest_date:
                earliest_date = entry_date
    
    if count == 0:
        logger.warning(
            "board.performance: %d analyses selected but NONE have a "
            "PerformanceCalculation row -> stats will be blank (purchased_only=%s)",
            len(analyses),
            purchased_only,
        )
        return None
    
    avg_return = total_return / count
    
    # Calculate days since inception for annualized return
    days = (date.today() - earliest_date).days if earliest_date else 365
    if days > 0:
        annualized = ((1 + avg_return / 100) ** (365 / days) - 1) * 100
    else:
        annualized = avg_return
    
    # Use fallback benchmark values (approximate historical returns)
    # In production, these should be updated by a background job
    benchmark_data = _get_cached_benchmark_returns(days)
    
    logger.info(
        "board.performance: purchased_only=%s positions=%d avg_return=%.2f%% "
        "annualized=%.2f%% start=%s days=%d",
        purchased_only,
        count,
        avg_return,
        annualized,
        earliest_date,
        days,
    )
    
    return {
        'num_positions': count,
        'total_return': round(avg_return, 2),
        'annualized_return': round(annualized, 2),
        'start_date': earliest_date.isoformat() if earliest_date else None,
        'benchmark_spy': benchmark_data['SPY'],
        'benchmark_ftse': benchmark_data['VT'],
        'benchmark_eems': benchmark_data['EEMS'],
    }


def get_benchmark_price_on_date(ticker, target_date):
    """Get cached benchmark price on or before target_date."""
    price = BenchmarkPrice.query.filter(
        BenchmarkPrice.ticker == ticker,
        BenchmarkPrice.date <= target_date
    ).order_by(BenchmarkPrice.date.desc()).first()
    return float(price.close_price) if price else None


def get_cached_benchmark_return(ticker, days):
    """
    Calculate benchmark return using cached BenchmarkPrice data.
    Falls back to approximate calculation if no cached data.
    """
    try:
        end_date = date.today()
        start_date = end_date - timedelta(days=days)
        
        # Get start and end prices from cache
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


def _get_cached_benchmark_returns(days):
    """
    Get all benchmark returns using cached data or fallback approximations.
    """
    return {
        'SPY': round(get_cached_benchmark_return('SPY', days), 2),
        'VT': round(get_cached_benchmark_return('VT', days), 2),
        'EEMS': round(get_cached_benchmark_return('EEMS', days), 2)
    }


def get_portfolio_series(purchased_only=False, years=1):
    """
    Get portfolio time series data for charting using cached data only.
    
    Calculates the actual portfolio performance as an equal-weighted portfolio
    where each stock contributes from its entry date (analysis_date or purchase_date).
    
    The portfolio line shows:
    - From first stock entry: That stock's performance
    - From second stock entry: Average of both stocks' performances
    - From third stock entry: Average of all three, etc.
    
    Args:
        purchased_only: If True, only include purchased stocks
        years: Number of years to look back (1 for 1-year chart, 0 or None for inception)
        
    Returns:
        Dict with dates and series for portfolio and benchmarks
    """
    import pandas as pd
    from datetime import date, timedelta
    from ..models import StockPrice
    
    # Get analyses with their entry dates
    if purchased_only:
        purchases = PortfolioPurchase.query.all()
        analysis_ids = [p.analysis_id for p in purchases]
        analyses = Analysis.query.filter(Analysis.id.in_(analysis_ids)).all() if analysis_ids else []
        # Map analysis_id to purchase_date
        purchase_dates = {p.analysis_id: p.purchase_date for p in purchases}
    else:
        # Optimized: Fetch vote counts in single query instead of N+1
        all_watchlist = Analysis.query.filter(Analysis.status.in_(['On Watchlist', 'Portfolio'])).all()
        analysis_ids = [a.id for a in all_watchlist]
        vote_counts = get_vote_counts_for_analyses(analysis_ids)
        analyses = [a for a in all_watchlist if vote_counts.get(a.id, {'yes': 0, 'no': 0})['yes'] > vote_counts.get(a.id, {'yes': 0, 'no': 0})['no']]
        purchase_dates = {}
    
    if not analyses:
        logger.warning(
            "board.series: no analyses to chart (purchased_only=%s, years=%s) - "
            "expected Board-approved analyses (yes>no votes) or PortfolioPurchase rows",
            purchased_only,
            years,
        )
        return None
    
    # Get entry date for each analysis (purchase_date if available, else analysis_date)
    analysis_entries = []
    for analysis in analyses:
        entry_date = purchase_dates.get(analysis.id, analysis.analysis_date)
        analysis_entries.append({
            'analysis': analysis,
            'entry_date': entry_date
        })
    
    # Sort by entry date
    analysis_entries.sort(key=lambda x: x['entry_date'])
    
    logger.debug(
        "board.series: purchased_only=%s years=%s candidates=%d "
        "first_entry=%s last_entry=%s",
        purchased_only,
        years,
        len(analysis_entries),
        analysis_entries[0]['entry_date'],
        analysis_entries[-1]['entry_date'],
    )
    
    # Determine date range
    # When years is specified, use fixed date range from today (not based on earliest entry)
    # This ensures benchmark comparisons are consistent across views
    end_date = date.today()
    if years:
        start_date = end_date - timedelta(days=365*years)
        # Filter entries to only those within the date range
        analysis_entries = [e for e in analysis_entries if e['entry_date'] >= start_date]
        if not analysis_entries:
            # This is the common cause of an empty Board "1 Year" chart: the
            # portfolio holds positions, but none of them entered in the window.
            logger.warning(
                "board.series: no entries within the last %s year(s) "
                "(window starts %s, purchased_only=%s) - returning None so the "
                "frontend must render the remaining charts independently",
                years,
                start_date,
                purchased_only,
            )
            return None
    else:
        # Inception - from earliest entry
        start_date = analysis_entries[0]['entry_date']
    
    # Create monthly date points, always ending at end_date so the current month is reflected
    dates = list(pd.date_range(start=start_date, end=end_date, freq='MS'))
    if len(dates) < 3:
        dates = list(pd.date_range(start=start_date, end=end_date, periods=6))
    if dates and dates[-1].date() < end_date:
        dates.append(pd.Timestamp(end_date))
    dates = pd.DatetimeIndex(dates)
    
    # Preload benchmark series once for matched-window apples-to-apples comparison
    from collections import defaultdict as _dd
    bm_cache = _dd(list)
    for bp in BenchmarkPrice.query.filter(
        BenchmarkPrice.ticker.in_(['SPY', 'VT', 'EEMS'])
    ).order_by(BenchmarkPrice.date.asc()).all():
        bm_cache[bp.ticker].append((bp.date, float(bp.close_price)))

    def _bm_price(ticker, target_dt, forward_fallback=False):
        arr = bm_cache.get(ticker)
        if not arr:
            return None
        px = next((p for dt, p in reversed(arr) if dt <= target_dt), None)
        if px is None and forward_fallback:
            px = next((p for dt, p in arr if dt >= target_dt), None)
        return px

    portfolio_series = []
    spy_series = []
    vt_series = []
    eems_series = []
    date_labels = []
    points_without_data = 0
    
    for d in dates:
        date_str = d.strftime('%Y-%m-%d')
        date_labels.append(date_str)
        current_date = d.date()
        
        # Get all stocks that have entered the portfolio by this date
        active_entries = [e for e in analysis_entries if e['entry_date'] <= current_date]
        
        if not active_entries:
            portfolio_series.append(0)
            spy_series.append(0)
            vt_series.append(0)
            eems_series.append(0)
            continue
        
        # Calculate equal-weighted average return of all active stocks AND matched-window benchmarks
        total_return = 0.0
        count = 0
        bm_totals = {'SPY': 0.0, 'VT': 0.0, 'EEMS': 0.0}
        bm_counts = {'SPY': 0, 'VT': 0, 'EEMS': 0}
        
        for entry in active_entries:
            analysis = entry['analysis']
            entry_date = entry['entry_date']
            company = Company.query.get(analysis.company_id)
            
            if not company or not company.ticker_symbol:
                continue
            
            # Get price on or before entry_date, falling back to first price on/after entry_date
            entry_price = StockPrice.query.filter(
                StockPrice.company_id == company.id,
                StockPrice.date <= entry_date
            ).order_by(StockPrice.date.desc()).first()
            if entry_price is None:
                entry_price = StockPrice.query.filter(
                    StockPrice.company_id == company.id,
                    StockPrice.date >= entry_date,
                    StockPrice.date <= current_date
                ).order_by(StockPrice.date.asc()).first()
            
            # Get price at current chart date
            current_price = StockPrice.query.filter(
                StockPrice.company_id == company.id,
                StockPrice.date <= current_date
            ).order_by(StockPrice.date.desc()).first()
            
            if entry_price and current_price and float(entry_price.close_price) > 0:
                ret = ((float(current_price.close_price) - float(entry_price.close_price)) / 
                       float(entry_price.close_price)) * 100
                total_return += ret
                count += 1
                eff_entry = entry_price.date
                for bt in ('SPY', 'VT', 'EEMS'):
                    bp0 = _bm_price(bt, eff_entry, forward_fallback=True)
                    bp1 = _bm_price(bt, current_date, forward_fallback=False)
                    if bp0 and bp1 and bp0 > 0:
                        bm_totals[bt] += ((bp1 - bp0) / bp0) * 100.0
                        bm_counts[bt] += 1
        
        if count > 0:
            avg_return = total_return / count
            portfolio_series.append(round(avg_return, 2))
            spy_series.append(round(bm_totals['SPY'] / bm_counts['SPY'], 2) if bm_counts['SPY'] else 0)
            vt_series.append(round(bm_totals['VT'] / bm_counts['VT'], 2) if bm_counts['VT'] else 0)
            eems_series.append(round(bm_totals['EEMS'] / bm_counts['EEMS'], 2) if bm_counts['EEMS'] else 0)
        else:
            portfolio_series.append(0)
            spy_series.append(0)
            vt_series.append(0)
            eems_series.append(0)
            points_without_data += 1
    
    if portfolio_series and points_without_data == len(portfolio_series):
        # Series built, but every point is a placeholder zero. Almost always
        # means StockPrice (or Company.ticker_symbol) is empty for the selected
        # companies, so the chart renders as a flat line with no meaning.
        logger.warning(
            "board.series: all %d chart points lack price data "
            "(purchased_only=%s, years=%s) - check StockPrice rows and "
            "Company.ticker_symbol for the selected companies",
            len(portfolio_series),
            purchased_only,
            years,
        )
    
    # Fall back to standard cumulative benchmark series if matched cache had no benchmark rows
    if not any(bm_cache.values()):
        spy_series = _get_benchmark_series_from_cache(dates, 'SPY')
        vt_series = _get_benchmark_series_from_cache(dates, 'VT')
        eems_series = _get_benchmark_series_from_cache(dates, 'EEMS')
    
    result = {
        'dates': date_labels,
        'portfolio_series': portfolio_series,
        'spy_series': spy_series,
        'vt_series': vt_series,
        'eems_series': eems_series,
    }
    
    logger.info(
        "board.series: purchased_only=%s years=%s built %s "
        "(range %s..%s, active entries %d)",
        purchased_only,
        years,
        describe_series(
            result, ('dates', 'portfolio_series', 'spy_series', 'vt_series', 'eems_series')
        ),
        start_date,
        end_date,
        len(analysis_entries),
    )
    
    return result


def _get_benchmark_series_from_cache(dates, ticker):
    """
    Get benchmark return series from cached BenchmarkPrice data.
    Falls back to synthetic data if cache is empty.
    
    All benchmarks are normalized to start at 0% on the first chart date.
    Uses simple linear extrapolation for missing data to avoid compounding errors.
    """
    series = []
    
    if len(dates) == 0:
        return series
    
    # Normalize dates to date objects
    normalized_dates = []
    for d in dates:
        if hasattr(d, 'date') and callable(getattr(d, 'date')):
            normalized_dates.append(d.date())
        else:
            normalized_dates.append(d)
    
    first_date = normalized_dates[0]
    last_date = normalized_dates[-1]
    
    # Get the base price for the first chart date (or closest available before it)
    base_price = get_benchmark_price_on_date(ticker, first_date)
    base_price_date = first_date
    
    # If no price on first date, try to find the earliest available price after it
    if base_price is None:
        bp = BenchmarkPrice.query.filter(
            BenchmarkPrice.ticker == ticker,
            BenchmarkPrice.date >= first_date
        ).order_by(BenchmarkPrice.date.asc()).first()
        if bp:
            base_price = float(bp.close_price)
            base_price_date = bp.date
    
    # If still no base price, use approximate synthetic data
    if base_price is None:
        logger.warning(
            "benchmark.series: no BenchmarkPrice rows for %s on/before %s - "
            "falling back to SYNTHETIC data; the %s line on the chart is NOT real "
            "market data (run /admin/update-benchmarks to populate)",
            ticker,
            first_date,
            ticker,
        )
        approx_prices = {'SPY': 400.0, 'VT': 100.0, 'EEMS': 50.0}
        base_price = approx_prices.get(ticker, 100.0)
        
        # Generate simple synthetic series based on annual return (no compounding)
        annual = {'SPY': 10.0, 'VT': 9.0, 'EEMS': 7.0}.get(ticker, 8.0)
        for i, current_date in enumerate(normalized_dates):
            days_from_start = (current_date - first_date).days
            ret = (annual / 365.0) * days_from_start
            series.append(round(ret, 2))
        return series
    
    # Get all available prices for this ticker up to the last date
    all_prices = {}
    for bp in BenchmarkPrice.query.filter(
        BenchmarkPrice.ticker == ticker,
        BenchmarkPrice.date <= last_date
    ).all():
        all_prices[bp.date] = float(bp.close_price)
    
    if not all_prices:
        # No prices at all - return flat line
        logger.warning(
            "benchmark.series: %s has prices before %s but none up to %s - "
            "returning a flat zero line",
            ticker,
            first_date,
            last_date,
        )
        return [0.0] * len(normalized_dates)
    
    # Build series with proper lookup for missing dates
    for i, current_date in enumerate(normalized_dates):
        if current_date in all_prices:
            # Use actual price
            price = all_prices[current_date]
            ret = ((price - base_price) / base_price) * 100
            series.append(round(ret, 2))
        else:
            # Find the most recent price before this date
            most_recent_price = None
            for d, p in sorted(all_prices.items()):
                if d <= current_date:
                    most_recent_price = p
                else:
                    break
            
            if most_recent_price is not None:
                # Use the most recent known price
                ret = ((most_recent_price - base_price) / base_price) * 100
                series.append(round(ret, 2))
            else:
                # No data yet - use base price (0% return)
                series.append(0.0)
    
    return series


@admin_bp.route('/')
@admin_required
def dashboard():
    """Admin dashboard - redirects to analyst dashboard which includes admin data."""
    # Redirect to the analyst dashboard which now includes admin functionality
    return redirect(url_for('analyst.dashboard'))


@admin_bp.route('/users')
@admin_required
def users():
    """List all users."""
    page = request.args.get('page', 1, type=int)
    per_page = 50
    
    users_query = User.query.order_by(User.created_at.desc())
    pagination = users_query.paginate(page=page, per_page=per_page)
    
    return render_template('admin/users.html', pagination=pagination)


@admin_bp.route('/users/<int:user_id>/edit', methods=['GET', 'POST'])
@admin_required
def edit_user(user_id):
    """Edit a user."""
    user = User.query.get_or_404(user_id)
    form = UserEditForm(obj=user)
    
    if form.validate_on_submit():
        user.email = form.email.data
        user.full_name = form.full_name.data
        user.is_admin = form.is_admin.data
        
        # Only update is_active if admin explicitly checks/unchecks it
        if form.is_active.data != user.is_active:
            user.is_active = form.is_active.data
        
        if form.password.data:
            user.set_password(form.password.data)
        
        if form.send_setup_email.data:
            user.is_active = False
            user.email_verified = False
            token = create_password_reset_token(user, token_type='registration')
            send_password_setup_email(user, token)
            flash(f'Password setup email sent to {user.email}.', 'success')
        
        db.session.commit()
        flash(f'User {user.email} updated.', 'success')
        return redirect(url_for('admin.users'))
    
    return render_template('admin/edit_user.html', form=form, user=user)


@admin_bp.route('/users/create', methods=['GET', 'POST'])
@admin_required
def create_user():
    """Create a new user."""
    form = CreateUserForm()
    
    if form.validate_on_submit():
        normalized_email = normalize_email(form.email.data)
        user = User(
            email=normalized_email,
            full_name=form.full_name.data,
            is_admin=form.is_admin.data,
            is_active=not form.send_setup_email.data,
            email_verified=False
        )
        
        if form.send_setup_email.data:
            db.session.add(user)
            db.session.commit()
            token = create_password_reset_token(user, token_type='registration')
            send_password_setup_email(user, token)
            flash(f'User {user.email} created. A password setup email has been sent.', 'success')
        else:
            temp_password = secrets.token_urlsafe(16)
            user.set_password(temp_password)
            db.session.add(user)
            db.session.commit()
            flash(f'User {user.email} created. Temporary password: {temp_password}', 'success')
        
        return redirect(url_for('admin.users'))
    
    return render_template('admin/create_user.html', form=form)


@admin_bp.route('/users/<int:user_id>/toggle', methods=['POST'])
@admin_required
def toggle_user(user_id):
    """Toggle user active status."""
    user = User.query.get_or_404(user_id)
    user.is_active = not user.is_active
    db.session.commit()
    flash(f'User {user.email} {"activated" if user.is_active else "deactivated"}.', 'success')
    return redirect(url_for('admin.users'))


@admin_bp.route('/club-portfolio/upload', methods=['POST'])
@admin_required
def club_portfolio_upload():
    """Import the standard portfolio workbook (.xlsx) as the holdings snapshot for its date."""
    from ..utils.club_portfolio import ImportError_, import_snapshot, parse_workbook
    file = request.files.get('workbook')
    back = url_for('analyst.overview', _anchor='club-holdings')
    if not file or not file.filename.lower().endswith('.xlsx'):
        flash('Choose the portfolio workbook (.xlsx).', 'warning')
        return redirect(back)
    try:
        parsed = parse_workbook(file.stream)
        summary = import_snapshot(parsed, secure_filename(file.filename), current_user.id)
    except ImportError_ as exc:
        db.session.rollback()
        flash(f'Portfolio not imported: {exc}', 'danger')
        return redirect(back)
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Club portfolio import failed')
        flash('Portfolio not imported: unexpected error, see logs.', 'danger')
        return redirect(back)
    db.session.add(ActivityLog(user_id=current_user.id, action='club_portfolio_import',
                               details=f"{summary['as_of']} {summary['positions']} positions"))
    db.session.commit()
    parts = [f"Portfolio as of {summary['as_of'].strftime('%d.%m.%Y')} "
             f"{'replaced' if summary['replaced'] else 'imported'}: {summary['positions']} positions, "
             f"cash {summary['cash']:,.0f} CZK."]
    if summary['previous']:
        parts.append(f"Since {summary['previous'].strftime('%d.%m.%Y')}: new {', '.join(summary['new']) or '–'}; "
                     f"sold {', '.join(summary['closed']) or '–'}; changed {', '.join(summary['changed']) or '–'}.")
    if summary['costs_filled']:
        parts.append('Purchase prices filled: ' + ', '.join(summary['costs_filled']) + '.')
    if summary['unmatched']:
        parts.append('Not linked to a club company: ' + ', '.join(summary['unmatched']) + '.')
    flash(' '.join(parts), 'success')
    return redirect(url_for('analyst.overview', as_of=summary['as_of'].isoformat(), _anchor='club-holdings'))


@admin_bp.route('/users/<int:user_id>/hot-emails', methods=['POST'])
@admin_required
def toggle_hot_emails(user_id):
    """Hot-stock proposal emails on/off for one member."""
    user = User.query.get_or_404(user_id)
    user.hot_stock_emails = not user.hot_stock_emails
    db.session.add(ActivityLog(user_id=current_user.id, action='hot_stock_emails',
                               details=f'{user.email}: {"on" if user.hot_stock_emails else "off"}'))
    db.session.commit()
    flash(f'Hot stock emails {"on" if user.hot_stock_emails else "off"} for {user.email}.', 'success')
    return redirect(url_for('admin.users', page=request.args.get('page', 1, type=int)))


@admin_bp.route('/upload-csv', methods=['GET', 'POST'])
@admin_required
def upload_csv():
    """Upload and process a CSV file. Invalidates all caches on successful import."""
    from ..utils.neon_cache import invalidate_all_public_cache
    
    form = CsvUploadForm()
    
    # Get last import summary from session
    last_import = session.pop('last_import_summary', None)
    
    if form.validate_on_submit():
        filename = secure_filename(form.csv_file.data.filename)
        content = form.csv_file.data.read().decode('utf-8')
        try:
            importer = CsvImporter(
                csv_content=content,
                filename=filename,
                uploaded_by=current_user.id
            )
            stats = importer.process()
            
            # Store summary in session for display
            session['last_import_summary'] = {
                'filename': filename,
                'created': stats.get('created', 0),
                'updated': stats.get('updated', 0),
                'skipped': stats.get('skipped', 0),
                'errors': len(stats.get('errors', [])),
                'ticker_resolutions': stats.get('ticker_resolutions', {})
            }
            
            if stats['success']:
                flash(f'CSV processed: {stats["created"]} created, {stats["updated"]} updated, {stats["skipped"]} skipped.', 'success')
                if stats['errors']:
                    flash(f'Errors: {len(stats["errors"])}. Check logs for details.', 'warning')
                
                # Invalidate all caches after successful import
                try:
                    invalidate_all_public_cache()
                    flash('Caches invalidated. Data will refresh on next page load.', 'info')
                except Exception as e:
                    current_app.logger.warning(f"Failed to invalidate caches: {e}")
            else:
                flash(f'Import failed: {stats.get("error", "Unknown error")}', 'danger')
                if stats.get('errors'):
                    for error in stats['errors'][:5]:  # Show first 5 errors
                        flash(error, 'warning')
            
            return redirect(url_for('admin.upload_csv'))
        except Exception as e:
            flash(f'Import failed: {str(e)}', 'danger')
            current_app.logger.exception('CSV import error')
    
    # List previous uploads
    uploads = CsvUpload.query.order_by(desc(CsvUpload.uploaded_at)).limit(20).all()
    return render_template('admin/upload_csv.html', form=form, uploads=uploads, last_import=last_import)


@admin_bp.route('/performance')
@login_required
def performance():
    """View performance of all analysts."""
    filter_param = request.args.get('filter', 'approved_only')
    annualized = request.args.get('annualized', 'false').lower() == 'true'
    # Backward compatibility: if 'status' param is provided, map to filter
    status_param = request.args.get('status')
    if status_param and filter_param == 'approved_only':
        # Map old status to appropriate filter
        if status_param == 'On Watchlist':
            filter_param = 'approved_only'
        elif status_param == 'Neutral':
            filter_param = 'neutral_approved'
        else:
            filter_param = 'all_stock'  # fallback
    calculator = PerformanceCalculator()
    analyst_performance = calculator.get_all_analysts_performance(status_filter=filter_param, annualized=annualized)
    # Aggregate overall stats
    total_analyses = sum(p['num_analyses'] for p in analyst_performance)
    avg_returns = [p['avg_return'] for p in analyst_performance if p['avg_return'] is not None]
    overall_avg = sum(avg_returns) / len(avg_returns) if avg_returns else None
    companies = [company for analysis, perf, company in
                 calculator.get_analyst_analysis_performance(None, filter_param)]
    return render_template('admin/performance.html', 
                         analyst_performance=analyst_performance,
                         total_analyses=total_analyses,
                         avg_return=overall_avg,
                         current_filter=filter_param,
                         annualized=annualized,
                         **fundamentals_context(companies))


@admin_bp.route('/recalculate-performance', methods=['POST'])
@admin_required
def recalculate_performance():
    """Trigger recalculation of all performance metrics with progress."""
    calculator = PerformanceCalculator()
    stats = calculator.recalculate_all()
    flash(f'Performance recalculated: {stats["calculated"]} analyses processed, {stats["skipped_no_ticker"]} missing ticker, {stats["skipped_no_price"]} missing price, {stats["skipped_other_event"]} other events.', 'success')
    return redirect(url_for('admin.performance'))


@admin_bp.route('/analyst-mappings')
@admin_required
def analyst_mappings():
    """Manage analyst name to user mappings."""
    form = AnalystMappingForm()
    
    # Get all mappings with user info.
    # NOTE: this used to be `db.session.query(AnalystMapping, User).join(User)`,
    # which yields Row tuples. The template accesses mapping.user / mapping.id, so
    # it raised "'sqlalchemy.engine.row.Row object' has no attribute 'user'" (500).
    # Query the ORM entity instead - AnalystMapping.user is a relationship.
    mappings = AnalystMapping.query.join(
        User, AnalystMapping.user_id == User.id
    ).order_by(AnalystMapping.analyst_name).all()
    
    # Get unmapped analyst names from analyses using safe ORM queries
    # instead of raw SQL to prevent SQL injection
    from sqlalchemy import distinct
    
    # Get all analyst names from analyses table
    analyst_names = db.session.query(distinct(analysis_analysts.c.user_id)).all()
    
    # Get mapped analyst names
    mapped_names = db.session.query(AnalystMapping.analyst_name).all()
    mapped_names_set = {m[0] for m in mapped_names}
    
    # Get unmapped analyst names by comparing with User table
    # Find users who are analysts but not in analyst_mappings
    unmapped_users = db.session.query(User).outerjoin(
        AnalystMapping, User.id == AnalystMapping.user_id
    ).filter(AnalystMapping.id.is_(None)).filter(
        User.full_name.isnot(None)
    ).order_by(User.full_name).all()
    
    # Create list of unmapped analyst names
    unmapped = []
    for user in unmapped_users:
        if user.full_name and user.full_name not in mapped_names_set:
            unmapped.append((user.full_name,))
    
    return render_template('admin/analyst_mappings.html', 
                         mappings=mappings, 
                         unmapped=unmapped,
                         form=form)


@admin_bp.route('/analyst-mappings/create', methods=['POST'])
@admin_required
def create_analyst_mapping():
    """Create a new analyst mapping."""
    form = AnalystMappingForm()
    if form.validate_on_submit():
        # Check if user exists
        user = User.query.filter_by(email=form.email.data).first()
        if not user:
            # Create placeholder user
            normalized = normalize_email(form.analyst_name.data)
            email = f"{normalized}@klubinvestoru.com"
            user = User(
                email=email,
                full_name=form.analyst_name.data,
                is_active=False
            )
            db.session.add(user)
            db.session.flush()
        
        mapping = AnalystMapping(
            analyst_name=form.analyst_name.data,
            user_id=user.id
        )
        db.session.add(mapping)
        db.session.commit()
        
        flash(f'Mapping created for {form.analyst_name.data}.', 'success')
    else:
        flash('Failed to create mapping.', 'danger')
    
    return redirect(url_for('admin.analyst_mappings'))


@admin_bp.route('/analyst-mappings/<int:mapping_id>/delete', methods=['POST'])
@admin_required
def delete_analyst_mapping(mapping_id):
    """Delete an analyst mapping."""
    mapping = AnalystMapping.query.get_or_404(mapping_id)
    db.session.delete(mapping)
    db.session.commit()
    flash('Mapping deleted.', 'success')
    return redirect(url_for('admin.analyst_mappings'))


@admin_bp.route('/company-tickers')
@admin_required
def company_tickers():
    """Manage company ticker mappings."""
    query = db.session.query(Company, func.max(Analysis.analysis_date).label('latest_date'),
                             func.count(Analysis.id).label('analysis_count')).outerjoin(Analysis).group_by(Company.id)
    term = request.args.get('q', '').strip()[:150]
    if term:
        query = query.filter((Company.name.ilike('%' + term + '%')) | (Company.ticker_symbol.ilike('%' + term + '%')))
    ascending = request.args.get('order') == 'oldest'
    query = query.order_by((func.max(Analysis.analysis_date).asc() if ascending else func.max(Analysis.analysis_date).desc()).nullslast(), Company.id)
    mappings = {m.company_name: m for m in CompanyTickerMapping.query.all()}
    from ..utils.ticker_resolver import is_update_event
    dates = {}
    for cid, analysis_date in db.session.query(Analysis.company_id, Analysis.analysis_date).order_by(Analysis.analysis_date.desc()).all():
        dates.setdefault(cid, []).append(analysis_date)
    rows = []
    for company, latest, count in query.all():
        mapping = mappings.get(company.name)
        other = bool(mapping and mapping.is_other_event)
        rows.append(dict(company=company, date=latest, count=count, mapping=mapping,
                         kind='other' if other else 'missing' if not company.ticker_symbol else 'analysis', dates=dates.get(company.id, []),
                         auto_candidate=not other and (not company.ticker_symbol or (is_update_event(company.name) and (not mapping or mapping.source != 'manual')))))
    total = len(rows)
    counts = {kind: sum(r['kind'] == kind for r in rows) for kind in ('analysis','other','missing')}
    counts['analysis'] += counts['missing']
    kind = request.args.get('kind', 'all')
    if kind in counts:
        rows = [row for row in rows if (row['kind'] != 'other' if kind == 'analysis' else row['kind'] == kind)]
    return render_template('admin/company_tickers.html', rows=rows, counts=counts,
                           total=total, term=term, kind=kind, ascending=ascending)


def _ticker_return():
    target = request.form.get('return_to', '')
    base = url_for('admin.company_tickers')
    return redirect(target if target == base or target.startswith(base + '?') else base)


@admin_bp.route('/company-tickers/company/<int:company_id>/kind', methods=['POST'])
@admin_required
def set_company_kind(company_id):
    company = Company.query.get_or_404(company_id)
    kind = request.form.get('kind')
    if kind not in ('analysis', 'other'):
        abort(400)
    mapping = CompanyTickerMapping.query.filter_by(company_name=company.name).first()
    if mapping is None:
        mapping = CompanyTickerMapping(company_name=company.name, ticker_symbol=company.ticker_symbol)
        db.session.add(mapping)
    mapping.is_other_event, mapping.source, mapping.last_updated = kind == 'other', 'manual', datetime.utcnow()
    company.ticker_symbol = None if kind == 'other' else mapping.ticker_symbol
    db.session.commit()
    return _ticker_return()


@admin_bp.route('/company-tickers/company/<int:company_id>/set', methods=['POST'])
@admin_required
def set_company_ticker(company_id):
    """Set or update a company's ticker symbol."""
    import re
    company = Company.query.get_or_404(company_id)
    ticker = request.form.get('ticker_symbol', '').strip().upper()
    if not re.fullmatch(r'[A-Z0-9^][A-Z0-9.^=/-]{0,49}', ticker):
        abort(400)
    mapping = CompanyTickerMapping.query.filter_by(company_name=company.name).first()
    if mapping is None:
        mapping = CompanyTickerMapping(company_name=company.name)
        db.session.add(mapping)
    mapping.ticker_symbol, mapping.is_other_event = ticker, False
    mapping.source, mapping.last_updated = 'manual', datetime.utcnow()
    company.ticker_symbol = ticker
    db.session.commit()
    return _ticker_return()


@admin_bp.route('/company-tickers/deepseek', methods=['POST'])
@admin_required
def deepseek_missing_tickers():
    """Attempt to extract tickers for all missing companies with price validation."""
    from ..utils.ticker_resolver import resolve_ticker, set_cached_ticker
    
    from ..utils.ticker_resolver import is_update_event
    missing_companies = [c for c in Company.query.all() if not c.ticker_symbol or is_update_event(c.name)]
    
    stats = {
        'total': len(missing_companies),
        'resolved': 0,
        'other': 0,
        'failed': 0,
        'errors': []
    }
    
    for company in missing_companies:
        try:
            ticker, is_other, source = resolve_ticker(company.name)
            
            if is_other:
                # Mark as Other event
                company.ticker_symbol = None
                stats['other'] += 1
            elif ticker:
                # Valid ticker with price data found
                company.ticker_symbol = ticker
                stats['resolved'] += 1
            else:
                # Could not resolve
                stats['failed'] += 1
                
        except Exception as e:
            stats['errors'].append(f"{company.name}: {str(e)}")
            stats['failed'] += 1
            current_app.logger.exception(f"Error resolving ticker for {company.name}")
    
    db.session.commit()
    
    flash(f'Ticker resolution completed: {stats["resolved"]} resolved, {stats["other"]} marked as Other, {stats["failed"]} failed.', 'success')
    if stats['errors']:
        flash(f'Errors: {len(stats["errors"])}', 'warning')
    
    return redirect(url_for('admin.company_tickers'))


@admin_bp.route('/company-tickers/mapping/<int:mapping_id>/toggle-other', methods=['POST'])
@admin_required
def toggle_other_mapping(mapping_id):
    """Toggle is_other_event flag for a mapping."""
    mapping = CompanyTickerMapping.query.get_or_404(mapping_id)
    mapping.is_other_event = not mapping.is_other_event
    db.session.commit()
    if mapping.is_other_event:
        flash(f'{mapping.company_name} moved to Other Events.', 'success')
    else:
        flash(f'{mapping.company_name} moved back to ticker mappings.', 'success')
    return redirect(url_for('admin.company_tickers'))


@admin_bp.route('/company-tickers/company/<int:company_id>/mark-other', methods=['POST'])
@admin_required
def mark_company_other(company_id):
    """Create a mapping marked as other event for a company (missing ticker)."""
    company = Company.query.get_or_404(company_id)
    # Check if mapping already exists
    mapping = CompanyTickerMapping.query.filter_by(company_name=company.name).first()
    if mapping:
        mapping.is_other_event = True
    else:
        mapping = CompanyTickerMapping(
            company_name=company.name,
            ticker_symbol=None,
            source='manual',
            is_other_event=True
        )
        db.session.add(mapping)
    db.session.commit()
    flash(f'{company.name} moved to Other Events.', 'success')
    return redirect(url_for('admin.company_tickers'))


@admin_bp.route('/export-csv')
@login_required
def export_csv():
    """Export analyst performance as CSV."""
    calculator = PerformanceCalculator()
    data = calculator.get_all_analysts_performance(
        status_filter=request.args.get('filter', 'approved_only'),
        annualized=request.args.get('annualized', 'false').lower() == 'true')
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['Analyst Name', 'Analyses Count', 'Avg Return %', 'Median Return %', 'Win Rate %', 'Best Return %', 'Worst Return %'])
    for row in data:
        writer.writerow([
            row['analyst_name'],
            row['num_analyses'],
            row['avg_return'],
            row['median_return'],
            row['win_rate'],
            row['best_return'],
            row['worst_return']
        ])
    output.seek(0)
    return send_file(
        io.BytesIO(output.getvalue().encode()),
        mimetype='text/csv',
        as_attachment=True,
        download_name=f'analyst_performance_{datetime.now().strftime("%Y%m%d")}.csv'
    )


@admin_bp.route('/export-board-csv')
@admin_required
def export_board_csv():
    """Export board voting data as CSV."""
    analyses = Analysis.query.filter_by(status='On Watchlist').order_by(Analysis.analysis_date.desc()).all()
    
    # Optimized: Fetch all vote counts in single query instead of N+1
    analysis_ids = [a.id for a in analyses]
    vote_counts = get_vote_counts_for_analyses(analysis_ids)
    
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['Company', 'Ticker', 'Analysis Date', 'Analysts', 'Votes Yes', 'Votes No', 'Status'])
    
    for analysis in analyses:
        vote_data = vote_counts.get(analysis.id, {'yes': 0, 'no': 0})
        votes_yes = vote_data['yes']
        votes_no = vote_data['no']
        status = 'Purchased' if votes_yes > votes_no else 'Rejected' if votes_no > votes_yes else 'Tie'
        
        writer.writerow([
            analysis.company.name,
            analysis.company.ticker_symbol or '',
            analysis.analysis_date.strftime('%Y-%m-%d'),
            ', '.join([a.full_name or a.email for a in analysis.analysts]),
            votes_yes,
            votes_no,
            status
        ])
    
    output.seek(0)
    return send_file(
        io.BytesIO(output.getvalue().encode()),
        mimetype='text/csv',
        as_attachment=True,
        download_name=f'board_votes_{datetime.now().strftime("%Y%m%d")}.csv'
    )


@admin_bp.route('/activity')
@admin_required
def activity():
    """View activity logs."""
    page = request.args.get('page', 1, type=int)
    per_page = 50
    
    logs = ActivityLog.query.order_by(ActivityLog.timestamp.desc()).paginate(
        page=page, per_page=per_page
    )
    
    return render_template('admin/activity.html', logs=logs)


@admin_bp.route('/debug-performance')
@admin_required
def debug_performance():
    """Debug page for performance calculations.
    
    Excludes companies marked as 'Other' events since those should not be
    included in performance calculations.
    """
    # Get all stock analyses (exclude 'Other' events)
    analyses = Analysis.query.filter(Analysis.status.in_(['On Watchlist', 'Neutral', 'Refused'])).all()
    
    # Categorize issues
    missing_ticker = []
    missing_price = []
    missing_perf = []
    
    for analysis in analyses:
        company = Company.query.get(analysis.company_id)
        if not company:
            continue
        
        # Check if this company is marked as Other event - skip entirely if so
        mapping = CompanyTickerMapping.query.filter_by(company_name=company.name).first()
        if mapping and mapping.is_other_event:
            continue  # Skip companies marked as Other events
            
        # Check for missing ticker
        if not company.ticker_symbol:
            missing_ticker.append((analysis, company))
            continue
        
        # Check for missing price data
        price_at_analysis = StockPrice.query.filter(
            StockPrice.company_id == company.id,
            StockPrice.date <= analysis.analysis_date
        ).order_by(StockPrice.date.desc()).first()
        
        current_price = StockPrice.query.filter(
            StockPrice.company_id == company.id
        ).order_by(StockPrice.date.desc()).first()
        
        if not price_at_analysis:
            missing_price.append((analysis, company, 'missing_price_at_date'))
        elif not current_price:
            missing_price.append((analysis, company, 'missing_current_price'))
        
        # Check for missing performance calculation
        perf = PerformanceCalculation.query.filter_by(analysis_id=analysis.id).first()
        if not perf:
            missing_perf.append((analysis, company, 'no_calculation'))
    
    # Build stats
    stats = {
        'total_analyses': len(analyses),
        'missing_ticker_count': len(missing_ticker),
        'missing_price_count': len(missing_price),
        'missing_perf_count': len(missing_perf)
    }
    
    return render_template('admin/debug_performance.html',
                         stats=stats,
                         missing_ticker=missing_ticker,
                         missing_price=missing_price,
                         missing_perf=missing_perf)


@admin_bp.route('/board')
@login_required
@admin_required
def board():
    """Board voting interface for portfolio decisions."""
    # Get analyses ready for Board vote (On Watchlist status)
    # Exclude analyses for companies marked as Other events
    analyses = (Analysis.query.filter_by(status='On Watchlist')
                .join(Company, Analysis.company_id == Company.id)
                .outerjoin(CompanyTickerMapping, Company.name == CompanyTickerMapping.company_name)
                .filter(CompanyTickerMapping.is_other_event.is_not(True))
                .options(joinedload(Analysis.company), selectinload(Analysis.votes))
                .order_by(Analysis.analysis_date.desc()).all())

    analysis_ids = [analysis.id for analysis in analyses]
    analyst_names = {}
    if analysis_ids:
        assignments = (db.session.query(analysis_analysts.c.analysis_id, User.full_name, User.email)
                       .join(User, User.id == analysis_analysts.c.user_id)
                       .filter(analysis_analysts.c.analysis_id.in_(analysis_ids))
                       .distinct().order_by(User.full_name, User.email))
        for analysis_id, full_name, email in assignments:
            analyst_names.setdefault(analysis_id, []).append(full_name or email)
    user_votes = {analysis.id for analysis in analyses
                  if any(vote.user_id == current_user.id for vote in analysis.votes)}
    
    # Get portfolio purchases
    purchases = PortfolioPurchase.query.options(
        joinedload(PortfolioPurchase.analysis).joinedload(Analysis.company),
        joinedload(PortfolioPurchase.costs),
    ).order_by(PortfolioPurchase.purchase_date.desc(), PortfolioPurchase.id.desc()).all()
    purchased_ids = {p.analysis_id for p in purchases}
    purchase_quotes = {
        item['company'].id: item
        for item in fundamentals_context([p.analysis.company for p in purchases])['fundamentals']
        if item['numeric']['regularMarketPrice'] is not None
    }
    
    # Use cached portfolio calculations for better performance
    from ..utils.neon_cache import (
        get_cached_board_portfolio_performance,
        get_cached_board_portfolio_series,
        get_last_recalculation_time
    )
    
    # Get portfolio performance (cached)
    portfolio_performance = get_cached_board_portfolio_performance(purchased_only=False)
    
    # Get portfolio time series data (cached)
    portfolio_series_all = get_cached_board_portfolio_series(purchased_only=False, years=None)
    portfolio_series_1y = get_cached_board_portfolio_series(purchased_only=False, years=1)
    
    # Get purchased portfolio data (cached)
    purchased_performance = get_cached_board_portfolio_performance(purchased_only=True)
    purchased_series_all = get_cached_board_portfolio_series(purchased_only=True, years=None)
    purchased_series_1y = get_cached_board_portfolio_series(purchased_only=True, years=1)
    
    # Get last recalculation time
    last_recalc = get_last_recalculation_time()
    
    # Single line that answers "why is the Board chart empty?" - it records the
    # shape of every payload handed to admin/board.html. The frontend requires
    # BOTH seriesAll and series1y for a view to draw anything at all.
    logger.info(
        "board.page: analyses=%d purchases=%d | approved(perf=%s, all=%s, 1y=%s) "
        "purchased(perf=%s, all=%s, 1y=%s)",
        len(analyses),
        len(purchases),
        'set' if portfolio_performance else 'NONE',
        describe_series(portfolio_series_all,
                        ('dates', 'portfolio_series', 'spy_series', 'vt_series', 'eems_series')),
        describe_series(portfolio_series_1y,
                        ('dates', 'portfolio_series')),
        'set' if purchased_performance else 'NONE',
        describe_series(purchased_series_all, ('dates', 'portfolio_series')),
        describe_series(purchased_series_1y, ('dates', 'portfolio_series')),
    )
    if portfolio_series_all is None or portfolio_series_1y is None:
        # Each chart renders independently, so a missing series means that single
        # chart shows a placeholder rather than the whole page going blank.
        missing = [
            name
            for name, value in (
                ("inception", portfolio_series_all),
                ("1-year", portfolio_series_1y),
            )
            if value is None
        ]
        logger.warning(
            "board.page: approved view is missing the %s series - those charts will "
            "show a placeholder. The 1-year series only contains analyses whose entry "
            "date falls inside the last 365 days.",
            " and ".join(missing),
        )
    
    return render_template('admin/board.html',
                         analyses=analyses,
                         user_votes=user_votes,
                         analyst_names=analyst_names,
                         purchases=purchases,
                         purchased_ids=purchased_ids,
                         purchase_by_analysis={p.analysis_id: p for p in purchases},
                         purchase_quotes=purchase_quotes,
                         portfolio_performance=portfolio_performance,
                         portfolio_series_all=portfolio_series_all,
                         portfolio_series_1y=portfolio_series_1y,
                         purchased_performance=purchased_performance,
                         purchased_series_all=purchased_series_all,
                         purchased_series_1y=purchased_series_1y,
                         last_recalc=last_recalc,
                         costs_form=PortfolioCostsForm(),
                         costs_notice=request.args.get('costs'),
                         public_portfolio_form=PublicPortfolioForm(mode=get_public_portfolio_mode()))


@admin_bp.route('/board/public-portfolio', methods=['POST'])
@admin_required
def public_portfolio():
    form = PublicPortfolioForm()
    if not form.validate_on_submit():
        abort(400)
    if form.mode.data == 'purchased':
        from ..models import CalculationSnapshot
        # Switching never starts work or mixes approved and purchased results.
        if not CalculationSnapshot.query.filter_by(
                key='get_cached_purchased_main_stats:{}').first():
            flash('Nejprve spusťte centrální aktualizaci portfolia. / Run the central portfolio update first.', 'warning')
            return redirect(url_for('admin.board'))
    SystemSettings.set('site_public_portfolio_mode', form.mode.data)
    return redirect(url_for('admin.board'))


@admin_bp.route('/board/vote/<int:analysis_id>', methods=['POST'])
@admin_required
def board_vote(analysis_id):
    """Cast a vote on an analysis."""
    vote_value = request.form.get('vote') == 'yes'
    
    # Check if vote exists
    vote = Vote.query.filter_by(analysis_id=analysis_id, user_id=current_user.id).first()
    if vote:
        vote.vote = vote_value
    else:
        vote = Vote(
            analysis_id=analysis_id,
            user_id=current_user.id,
            vote=vote_value
        )
        db.session.add(vote)
    
    db.session.commit()
    flash('Vote recorded.', 'success')
    return redirect(url_for('admin.board'))


@admin_bp.route('/board/cast-vote/<int:analysis_id>', methods=['POST'])
@admin_required
def cast_vote(analysis_id):
    """Cast a vote (alternative endpoint)."""
    return board_vote(analysis_id)


@admin_bp.route('/board/purchase/<int:analysis_id>', methods=['POST'])
@admin_required
def board_purchase(analysis_id):
    """Mark an analysis as purchased for the portfolio."""
    # Get purchase date from form or use current date
    purchase_date_str = request.form.get('purchase_date')
    if purchase_date_str:
        purchase_date = datetime.strptime(purchase_date_str, '%Y-%m-%d').date()
    else:
        purchase_date = datetime.now().date()
    
    # Check if purchase already exists
    existing = PortfolioPurchase.query.filter_by(analysis_id=analysis_id).first()
    if existing:
        existing.purchase_date = purchase_date
        existing.added_by = current_user.id
    else:
        purchase = PortfolioPurchase(
            analysis_id=analysis_id,
            purchase_date=purchase_date,
            added_by=current_user.id
        )
        db.session.add(purchase)
    
    # Also update the analysis.purchase_date field for convenience
    analysis = Analysis.query.get_or_404(analysis_id)
    analysis.purchase_date = purchase_date
    analysis.is_in_portfolio = True
    
    db.session.commit()
    flash('Added to portfolio.', 'success')
    return redirect(url_for('admin.board'))


@admin_bp.route('/board/update-purchase-date/<int:analysis_id>', methods=['POST'])
@admin_required
def update_purchase_date(analysis_id):
    """Update purchase date for an analysis."""
    purchase_date = request.form.get('purchase_date')
    if purchase_date:
        purchase = PortfolioPurchase.query.filter_by(analysis_id=analysis_id).first()
        if purchase:
            purchase.purchase_date = datetime.strptime(purchase_date, '%Y-%m-%d').date()
            db.session.commit()
            flash('Purchase date updated.', 'success')
    return redirect(url_for('admin.board'))


@admin_bp.post('/board/purchases/<int:purchase_id>/costs')
@admin_required
def update_purchase_costs(purchase_id):
    """Record broker amounts for an existing position without touching performance data."""
    purchase = PortfolioPurchase.query.filter_by(id=purchase_id).with_for_update().first_or_404()
    form = PortfolioCostsForm()
    target = {'_anchor': f'purchase-{purchase_id}'}
    if not form.validate_on_submit():
        return redirect(url_for('admin.board', costs='invalid', **target), code=303)
    unit_price = Decimal(form.unit_price.data.replace(',', '.')) if form.unit_price.data else None
    ancillary = Decimal(form.ancillary_costs.data.replace(',', '.')) if form.ancillary_costs.data else None
    price_currency = form.price_currency.data or None
    costs_currency = form.costs_currency.data or None
    if ((unit_price is None) != (price_currency is None)
            or (ancillary is None) != (costs_currency is None)
            or unit_price == 0):
        return redirect(url_for('admin.board', costs='invalid', **target), code=303)

    costs = purchase.costs
    if costs is None:
        costs = PortfolioPurchaseCosts()
        purchase.costs = costs
    costs.unit_price, costs.price_currency = unit_price, price_currency
    costs.ancillary_costs, costs.costs_currency = ancillary, costs_currency
    db.session.commit()
    return redirect(url_for('admin.board', costs='saved', **target), code=303)


@admin_bp.route('/board/remove/<int:analysis_id>', methods=['POST'])
@admin_required
def remove_from_board(analysis_id):
    """Remove an analysis from the board."""
    # Delete all votes for this analysis
    Vote.query.filter_by(analysis_id=analysis_id).delete()
    db.session.commit()
    flash('Analysis removed from board.', 'success')
    return redirect(url_for('admin.board'))


@admin_bp.route('/board/remove-purchase/<int:analysis_id>', methods=['POST'])
@admin_required
def remove_purchase(analysis_id):
    """Remove purchase status from an analysis."""
    # Delete the portfolio purchase
    purchase = PortfolioPurchase.query.filter_by(analysis_id=analysis_id).first()
    if purchase:
        db.session.delete(purchase)
    
    # Update analysis
    analysis = Analysis.query.get_or_404(analysis_id)
    analysis.is_in_portfolio = False
    analysis.purchase_date = None
    
    db.session.commit()
    flash('Purchase removed.', 'success')
    return redirect(url_for('admin.board'))


@admin_bp.route('/board/remove-vote/<int:analysis_id>', methods=['POST'])
@admin_required
def remove_vote(analysis_id):
    """Remove current user's vote from an analysis."""
    vote = Vote.query.filter_by(analysis_id=analysis_id, user_id=current_user.id).first()
    if vote:
        db.session.delete(vote)
        db.session.commit()
        flash('Vote removed.', 'success')
    return redirect(url_for('admin.board'))


@admin_bp.route('/board/calculate-performance', methods=['POST'])
@admin_required
def calculate_portfolio_performance():
    """Calculate and update portfolio performance with full cache refresh."""
    from ..utils.neon_cache import admin_manual_recalculation
    
    try:
        # Run full recalculation with cache clearing and warming
        results = admin_manual_recalculation()
        
        if results['errors']:
            flash(f'Recalculation completed with {len(results["errors"])} errors. Check logs for details.', 'warning')
        else:
            flash(f'Performance recalculated: {results["performance_calculated"]} analyses. '
                  f'Caches refreshed: {", ".join(results["caches_warmed"])}. '
                  f'Time: {results["elapsed_seconds"]:.1f}s', 'success')
    except Exception as e:
        flash(f'Recalculation failed: {str(e)}', 'danger')
    
    return redirect(url_for('admin.board'))


@admin_bp.route('/refresh-all-caches', methods=['POST'])
@admin_required
def refresh_all_caches():
    """Refresh all caches without recalculating performance."""
    from ..utils.neon_cache import invalidate_all_public_cache, invalidate_board_cache, warm_public_caches
    from ..utils.overview_cache import invalidate_cache as invalidate_overview_cache
    
    try:
        # Do NOT clear the overview rows here. This endpoint has no way to
        # recompute them (that is the Refresh data job), so deleting them only
        # blanked the overview until some background refresh happened to finish.
        invalidate_all_public_cache()
        invalidate_board_cache()

        # Warm caches
        warmed = warm_public_caches()

        flash(f'Public caches cleared and warmed: {", ".join(warmed)}. Overview data is '
              'untouched - use Refresh data to recompute it.', 'success')
    except Exception as e:
        flash(f'Cache refresh failed: {str(e)}', 'danger')
    
    return redirect(request.referrer or url_for('admin.dashboard'))


@admin_bp.route('/analyst/<int:analyst_id>')
@login_required
def analyst_details(analyst_id):
    """View detailed performance for a specific analyst."""
    from ..utils.performance import PerformanceCalculator
    
    # Allow users to view their own details, or admins to view any
    if not current_user.is_admin and current_user.id != analyst_id:
        flash('You can only view your own performance details.', 'warning')
        return redirect(url_for('analyst.dashboard'))
    
    user = User.query.get_or_404(analyst_id)
    
    calculator = PerformanceCalculator()
    
    # Get filter params
    current_filter = request.args.get('filter', 'approved_only')
    annualized = request.args.get('annualized', 'false').lower() == 'true'
    
    # Summary, per-analysis bars, cumulative charts and rows share one selection.
    analyses_with_perf = calculator.get_analyst_analysis_performance(analyst_id, current_filter)
    perf_data = calculator.summarize_analyst_performance(analyses_with_perf, annualized)
    analysis_returns = {analysis.id: calculator.analysis_return(analysis, perf, annualized)
                        for analysis, perf, company in analyses_with_perf}
    analyses_chart_data = [dict(label=company.name, return_pct=analysis_returns[analysis.id],
                                date=analysis.analysis_date.isoformat())
                           for analysis, perf, company in analyses_with_perf]
    
    # Build analyst dict matching template expectations
    analyst_dict = {
        'analyst_id': user.id,
        'analyst_name': user.full_name or user.email.split('@')[0],
        'num_analyses': perf_data.get('num_analyses', 0),
        'avg_return': perf_data.get('avg_return'),
        'median_return': perf_data.get('median_return'),
        'win_rate': perf_data.get('win_rate'),
        'best_return': perf_data.get('best_return'),
        'worst_return': perf_data.get('worst_return')
    }
    
    # Build time series data for charts (similar to Board page)
    series_all = _build_analyst_series(analyses_with_perf, years=None)  # Inception
    series_1y = _build_analyst_series(analyses_with_perf, years=1)     # 1 year
    
    logger.info(
        "analyst.page: analyst_id=%s filter=%s analyses_with_perf=%d | "
        "series_all=%s series_1y=%s",
        analyst_id,
        current_filter,
        len(analyses_with_perf),
        describe_series(series_all, ('dates', 'analyst_series')),
        describe_series(series_1y, ('dates', 'analyst_series')),
    )
    
    return render_template('admin/analyst_details.html',
                         analyst=analyst_dict,
                         analyses=analyses_with_perf,
                         analysis_returns=analysis_returns,
                         analyses_chart_data=analyses_chart_data,
                         series_all=series_all,
                         series_1y=series_1y,
                         current_filter=current_filter,
                         annualized=annualized,
                         **fundamentals_context([company for analysis, perf, company in analyses_with_perf]))


@admin_bp.route('/company/<int:company_id>/fundamentals')
@login_required
def company_fundamentals(company_id):
    """On-demand detail from the central snapshot; never a provider request."""
    company = db.get_or_404(Company, company_id)
    context = fundamentals_context([company])
    return render_template('admin/_fundamentals_detail.html',
                           item=context['fundamentals'][0], **context)


def _build_analyst_series(analyses_with_perf, years=None):
    """
    Build time series data for analyst performance charts.
    
    Calculates the actual portfolio performance as an equal-weighted portfolio
    where each stock contributes from its analysis date.
    
    The line shows:
    - From first stock: That stock's performance
    - From second stock: Average of both stocks' performances
    - From third stock: Average of all three, etc.
    """
    import pandas as pd
    from datetime import date, timedelta
    
    if not analyses_with_perf:
        logger.warning(
            "analyst.series: no analyses with performance data - chart cannot be drawn"
        )
        return None
    
    # Sort by analysis date
    sorted_analyses = sorted(analyses_with_perf, key=lambda x: x[0].analysis_date)
    
    logger.debug(
        "analyst.series: years=%s candidates=%d first=%s last=%s",
        years,
        len(sorted_analyses),
        sorted_analyses[0][0].analysis_date,
        sorted_analyses[-1][0].analysis_date,
    )
    
    # Determine date range
    # When years is specified, use fixed date range from today (not based on earliest analysis)
    # This ensures benchmark comparisons are consistent across views
    end_date = date.today()
    if years:
        start_date = end_date - timedelta(days=365*years)
        # Filter analyses to only those within the date range
        sorted_analyses = [(a, p, c) for a, p, c in sorted_analyses if a.analysis_date >= start_date]
        if not sorted_analyses:
            logger.warning(
                "analyst.series: no analyses within the last %s year(s) "
                "(window starts %s) - returning None",
                years,
                start_date,
            )
            return None
    else:
        # Inception - from earliest analysis
        start_date = sorted_analyses[0][0].analysis_date
    
    # Create monthly date points, always ending at end_date so the current month is reflected
    dates = list(pd.date_range(start=start_date, end=end_date, freq='MS'))
    if len(dates) < 3:
        dates = list(pd.date_range(start=start_date, end=end_date, periods=6))
    if dates and dates[-1].date() < end_date:
        dates.append(pd.Timestamp(end_date))
    dates = pd.DatetimeIndex(dates)
    
    analyst_series = []
    date_labels = []
    
    for d in dates:
        date_str = d.strftime('%Y-%m-%d')
        date_labels.append(date_str)
        current_date = d.date()
        
        # Get all stocks that have been analyzed by this date
        active_analyses = [(a, p, c) for a, p, c in sorted_analyses if a.analysis_date <= current_date]
        
        if not active_analyses:
            analyst_series.append(0)
            continue
        
        # Calculate equal-weighted average return of all active stocks
        # Each stock's return is calculated from its analysis date to current date
        total_ret = 0
        count = 0
        
        for analysis, perf, company in active_analyses:
            # Get price at analysis date
            price_at_analysis = StockPrice.query.filter(
                StockPrice.company_id == company.id,
                StockPrice.date <= analysis.analysis_date
            ).order_by(StockPrice.date.desc()).first()
            
            # Get price at current chart date
            price_current = StockPrice.query.filter(
                StockPrice.company_id == company.id,
                StockPrice.date <= current_date
            ).order_by(StockPrice.date.desc()).first()
            
            if price_at_analysis and price_current and float(price_at_analysis.close_price) > 0:
                ret = ((float(price_current.close_price) - float(price_at_analysis.close_price)) / 
                       float(price_at_analysis.close_price)) * 100
                total_ret += ret
                count += 1
        
        if count > 0:
            avg_return = total_ret / count
            analyst_series.append(round(avg_return, 2))
        else:
            analyst_series.append(0)
    
    # Generate benchmark series
    spy_series = _get_benchmark_series_from_cache(dates, 'SPY')
    vt_series = _get_benchmark_series_from_cache(dates, 'VT')
    eems_series = _get_benchmark_series_from_cache(dates, 'EEMS')
    
    result = {
        'dates': date_labels,
        'analyst_series': analyst_series,
        'spy_series': spy_series,
        'vt_series': vt_series,
        'eems_series': eems_series,
    }
    
    logger.info(
        "analyst.series: years=%s built %s (range %s..%s)",
        years,
        describe_series(
            result, ('dates', 'analyst_series', 'spy_series', 'vt_series', 'eems_series')
        ),
        start_date,
        end_date,
    )
    
    return result


@admin_bp.route('/update-benchmarks', methods=['POST'])
@admin_required
def update_benchmarks():
    """Update cached benchmark prices from Yahoo Finance (incremental)."""
    from ..utils.yahooquery_helper import update_benchmark_prices

    result = update_benchmark_prices()
    updated = result.get('new_records', 0)
    errors = result.get('error_details', [])

    if errors:
        flash(f'Benchmarks updated: {updated} new prices. Errors: {", ".join(errors)}', 'warning')
    else:
        flash(f'Benchmarks updated: {updated} new prices cached.', 'success')

    return redirect(request.referrer or url_for('admin.board'))


# API Routes for AJAX calls

@admin_bp.route('/api/company-tickers/resolve/<int:company_id>', methods=['POST'])
@admin_required
def api_resolve_ticker(company_id):
    """API endpoint to resolve ticker for a single company."""
    from flask import jsonify, request
    from ..utils.ticker_resolver import resolve_ticker
    
    company = Company.query.get_or_404(company_id)
    
    try:
        ticker, is_other, source = resolve_ticker(company.name, force_refresh=True)
        
        if is_other:
            company.ticker_symbol = None
            db.session.commit()
            return jsonify({'success': True, 'ticker': None, 'is_other': True, 'source': source})
        elif ticker:
            # Update company
            company.ticker_symbol = ticker
            db.session.commit()
            return jsonify({'success': True, 'ticker': ticker, 'is_other': False, 'source': source})
        else:
            return jsonify({'success': False, 'error': 'Could not resolve ticker'})
    except Exception as e:
        current_app.logger.error(f"Error resolving ticker for {company.name}: {e}")
        return jsonify({'success': False, 'error': str(e)})


@admin_bp.route('/api/mark-as-other/<int:company_id>', methods=['POST'])
@admin_required
def api_mark_as_other(company_id):
    """Mark a company as 'Other' (non-stock event)."""
    from flask import jsonify
    
    company = Company.query.get_or_404(company_id)
    
    try:
        # Check if mapping exists
        mapping = CompanyTickerMapping.query.filter_by(company_name=company.name).first()
        if mapping:
            mapping.is_other_event = True
            mapping.ticker_symbol = None
        else:
            mapping = CompanyTickerMapping(
                company_name=company.name,
                ticker_symbol=None,
                source='manual',
                is_other_event=True
            )
            db.session.add(mapping)
        
        # Clear company ticker
        company.ticker_symbol = None
        db.session.commit()
        
        return jsonify({'success': True, 'message': f'{company.name} marked as Other'})
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Error marking {company.name} as other: {e}")
        return jsonify({'success': False, 'error': str(e)})


@admin_bp.route('/api/update-ticker/<int:company_id>', methods=['POST'])
@admin_required
def api_update_ticker(company_id):
    """Update ticker symbol for a company manually."""
    from flask import jsonify, request
    
    company = Company.query.get_or_404(company_id)
    
    try:
        data = request.get_json()
        if not data or 'ticker' not in data:
            return jsonify({'success': False, 'error': 'No ticker provided'})
        
        ticker = data['ticker'].strip().upper()
        if not ticker:
            return jsonify({'success': False, 'error': 'Empty ticker'})
        
        # Update company
        company.ticker_symbol = ticker
        
        # Update or create mapping
        mapping = CompanyTickerMapping.query.filter_by(company_name=company.name).first()
        if mapping:
            mapping.ticker_symbol = ticker
            mapping.is_other_event = False
            mapping.source = 'manual'
        else:
            mapping = CompanyTickerMapping(
                company_name=company.name,
                ticker_symbol=ticker,
                source='manual'
            )
            db.session.add(mapping)
        
        db.session.commit()
        return jsonify({'success': True, 'ticker': ticker})
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Error updating ticker for {company.name}: {e}")
        return jsonify({'success': False, 'error': str(e)})


@admin_bp.route('/api/toggle-mapping-other/<int:mapping_id>', methods=['POST'])
@admin_required
def api_toggle_mapping_other(mapping_id):
    """Toggle a mapping as Other event (mark as non-stock)."""
    from flask import jsonify
    
    mapping = CompanyTickerMapping.query.get_or_404(mapping_id)
    
    try:
        # Mark as Other event
        mapping.is_other_event = True
        
        # Also clear the company ticker
        company = Company.query.filter_by(name=mapping.company_name).first()
        if company:
            company.ticker_symbol = None
        
        db.session.commit()
        return jsonify({'success': True, 'message': f'{mapping.company_name} marked as Other'})
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Error marking {mapping.company_name} as other: {e}")
        return jsonify({'success': False, 'error': str(e)})


@admin_bp.route('/api/move-back-from-other/<int:mapping_id>', methods=['POST'])
@admin_required
def api_move_back_from_other(mapping_id):
    """Move a company back from Other events with optional ticker."""
    from flask import jsonify, request
    
    mapping = CompanyTickerMapping.query.get_or_404(mapping_id)
    
    try:
        data = request.get_json() or {}
        ticker = data.get('ticker', '').strip().upper()
        company_id = data.get('company_id')
        
        if ticker:
            # Validate ticker has price data
            from ..utils.yahooquery_helper import fetch_prices
            from datetime import date, timedelta
            
            try:
                end_date = date.today()
                start_date = end_date - timedelta(days=7)
                df = fetch_prices(ticker, start_date, end_date)
                if df.empty:
                    return jsonify({'success': False, 'error': f'No price data available for ticker {ticker}'})
            except Exception as e:
                return jsonify({'success': False, 'error': f'Could not validate ticker {ticker}: {e}'})
            
            # Update mapping with ticker
            mapping.ticker_symbol = ticker
            mapping.is_other_event = False
            mapping.source = 'manual'
            
            # Update company ticker
            company = Company.query.filter_by(name=mapping.company_name).first()
            if company:
                company.ticker_symbol = ticker
            elif company_id:
                company = Company.query.get(company_id)
                if company:
                    company.ticker_symbol = ticker
        else:
            # Just toggle the flag without setting a ticker
            mapping.is_other_event = False
        
        db.session.commit()
        return jsonify({'success': True, 'message': f'{mapping.company_name} moved back', 'ticker': ticker if ticker else None})
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Error moving {mapping.company_name} back: {e}")
        return jsonify({'success': False, 'error': str(e)})


# Comprehensive Export Routes

@admin_bp.route('/export/comprehensive')
@login_required
def export_comprehensive():
    """
    Comprehensive Excel export with all analyst data.
    Supports cached downloads or generating fresh data.
    """
    from ..utils.export_helper import (
        generate_comprehensive_export, 
        get_cached_export_info,
        get_sector_cache_info
    )
    
    force_new = request.args.get('fresh', 'false').lower() == 'true'
    
    try:
        data, is_cached, cache_info = generate_comprehensive_export(force_new=force_new)
        
        if is_cached:
            flash(f'Downloaded cached export from {cache_info["age_days"]} days ago.', 'info')
        else:
            flash('Generated fresh export successfully.', 'success')
        
        return send_file(
            io.BytesIO(data),
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=f'analyst_comprehensive_report_{datetime.now().strftime("%Y%m%d_%H%M")}.xlsx'
        )
    except ImportError as e:
        flash('Excel export requires pandas and openpyxl. Please install: pip install pandas openpyxl', 'danger')
        return redirect(request.referrer or url_for('admin.performance'))
    except Exception as e:
        current_app.logger.error(f'Error generating comprehensive export: {e}')
        flash(f'Error generating export: {str(e)}', 'danger')
        return redirect(request.referrer or url_for('admin.performance'))


@admin_bp.route('/export/status')
@login_required
def export_status():
    """Get status of cached exports for AJAX calls."""
    from ..utils.export_helper import get_cached_export_info, get_sector_cache_info
    
    comprehensive_cache = get_cached_export_info('comprehensive')
    sector_cache = get_sector_cache_info()
    
    return {
        'comprehensive': {
            'has_cache': comprehensive_cache is not None,
            'age_days': comprehensive_cache['age_days'] if comprehensive_cache else None,
            'created_at': comprehensive_cache['created_at'].isoformat() if comprehensive_cache else None,
            'is_valid': comprehensive_cache['is_valid'] if comprehensive_cache else False
        },
        'sector': sector_cache
    }


@admin_bp.route('/export/refresh-sectors', methods=['POST'])
@login_required
def refresh_sectors():
    """Trigger sector cache refresh in background."""
    from ..utils.sector_helper import refresh_all_sectors
    
    try:
        stats = refresh_all_sectors()
        flash(f'Sector refresh started: {stats["updated"]} updated, {stats["failed"]} failed.', 'success')
    except Exception as e:
        flash(f'Error refreshing sectors: {str(e)}', 'danger')
    
    return redirect(request.referrer or url_for('analyst.overview'))


@admin_bp.route('/unified-update')
@admin_required
def unified_update():
    """
    Unified Update page - combines CSV upload, ticker mappings, recalculation, and debug tools.
    This is the main update interface for the entire system.
    """
    from ..models import RecalculationLog, CsvUpload, MaintenanceRun
    from ..utils.maintenance import schedule_settings, next_run
    from ..utils.notion_import import notion_credentials
    schedules = []
    for job in ('notion', 'recalc'):
        settings = schedule_settings(job)
        form = MaintenanceScheduleForm(data=dict(settings, job=job))
        schedules.append(dict(job=job, settings=settings, form=form, next_run=next_run(settings)))
    from sqlalchemy import select, literal, union_all
    columns = lambda model, job: select(literal(job).label('job'), model.id.label('id'),
        model.started_at.label('started_at'), model.completed_at.label('completed_at'),
        model.status.label('status'), model.run_type.label('run_type'))
    histories = union_all(columns(RecalculationLog, 'recalc'),
                          columns(MaintenanceRun, 'notion').where(MaintenanceRun.job == 'notion')).subquery()
    query = select(histories)
    history_job = request.args.get('history_job', 'all')
    if history_job in ('notion', 'recalc'):
        query = query.where(histories.c.job == history_job)
    page = max(1, request.args.get('page', 1, type=int))
    history = db.session.execute(query.order_by(histories.c.started_at.desc(), histories.c.id.desc()).offset((page-1)*20).limit(21)).mappings().all()
    imports_page = max(1, request.args.get('imports_page', 1, type=int))
    uploads = CsvUpload.query.order_by(CsvUpload.uploaded_at.desc()).offset((imports_page-1)*20).limit(21).all()
    return render_template('admin/unified_update.html', schedules=schedules,
                           history=history[:20], history_job=history_job, page=page,
                           has_more=len(history)>20, recent_uploads=uploads[:20], imports_page=imports_page, more_uploads=len(uploads)>20,
                           notion_configured=all(notion_credentials()))


@admin_bp.route('/unified-update/settings', methods=['POST'])
@admin_required
def unified_update_settings():
    from ..utils.maintenance import save_schedule
    from ..scheduler import update_scheduler_settings
    form = MaintenanceScheduleForm()
    if not form.validate_on_submit():
        abort(400)
    save_schedule(form.job.data, {key: getattr(form, key).data for key in
                                ('enabled','frequency','day_of_week','hour','minute')})
    update_scheduler_settings()
    return redirect(url_for('admin.unified_update') + '#schedules')


@admin_bp.route('/unified-update/history/<string:job>/<int:run_id>')
@admin_required
def maintenance_run(job, run_id):
    from ..models import MaintenanceRun, RecalculationLog
    if job == 'notion':
        row = MaintenanceRun.query.filter_by(id=run_id, job='notion').first_or_404()
        details = row.details or {}
        error = row.error
    elif job == 'recalc':
        row = RecalculationLog.query.get_or_404(run_id)
        details = dict(row.details or {}, prices_updated=row.prices_updated,
                       calculations_updated=row.calculations_updated, errors_count=row.errors_count)
        error = row.error_message
    else:
        abort(404)
    return render_template('admin/maintenance_run.html', run=row, job=job, details=details, error=error, metadata={key: value for key, value in details.items() if key != 'logs'})


@admin_bp.route('/unified-update/download-notion', methods=['POST'])
@admin_required
def download_notion_csv():
    """Download CSV from Notion and import."""
    from ..utils.notion_import import run_notion_import
    stats = run_notion_import(uploaded_by=current_user.id, run_type='manual')
    return redirect(url_for('admin.unified_update') + '#history')


@admin_bp.route('/unified-update/full-recalc', methods=['POST'])
@admin_required
def full_recalculation():
    """Full system recalculation: prices, performance, all caches, dashboards.

    Delegates to utils.full_recalc so the admin Update panel and the analyst
    "Refresh data" buttons run exactly the same job with the same live progress.
    """
    from ..utils.full_recalc import start_full_recalculation
    from ..analyst.routes import build_refresh_state
    state = build_refresh_state()
    last = state.get('last')
    recent = last and last.get('started_at') and (datetime.utcnow() - datetime.fromisoformat(last['started_at'])) < timedelta(hours=24)
    if recent and not state['running'] and request.form.get('acknowledge_recent') != '1':
        return jsonify(started=False, recent=True, last=last), 409
    started, message = start_full_recalculation(run_type='manual')
    return jsonify(started=started, status='started' if started else 'busy', message=message), (202 if started else 409)


@admin_bp.route('/unified-update/recalculate-progress')
@admin_required
def recalculate_progress():
    """
    SSE endpoint for real-time recalculation progress updates.
    """
    from ..utils.unified_calculator import get_progress
    import json
    import time

    def generate():
        last_status = None
        last_logs_count = 0
        idle_count = 0

        while True:
            progress = get_progress()
            current_status = progress.status
            current_logs = progress.logs

            should_send = (last_status is None or
                          current_status != last_status or
                          len(current_logs) != last_logs_count)

            if should_send:
                data = progress.to_dict()
                yield f"data: {json.dumps(data)}\n\n"

                last_status = current_status
                last_logs_count = len(current_logs)
                idle_count = 0

                if current_status in ['completed', 'error']:
                    time.sleep(2)
                    yield f"data: {json.dumps(progress.to_dict())}\n\n"
                    break
            else:
                idle_count += 1
                if idle_count >= 20:
                    yield f"data: {json.dumps(progress.to_dict())}\n\n"
                    idle_count = 0

            time.sleep(0.5)

    return current_app.response_class(
        generate(),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'Connection': 'keep-alive',
            'X-Accel-Buffering': 'no'
        }
    )


@admin_bp.route('/unified-update/logs')
@admin_required
def recalculation_logs():
    """View recalculation logs."""
    from ..models import RecalculationLog
    
    page = request.args.get('page', 1, type=int)
    per_page = 20
    
    logs = RecalculationLog.query.order_by(
        RecalculationLog.started_at.desc()
    ).paginate(page=page, per_page=per_page, error_out=False)
    
    return render_template('admin/recalculation_logs.html', logs=logs)


@admin_bp.route('/unified-update/ticker-resolver', methods=['POST'])
@admin_required
def resolve_missing_tickers():
    """Resolve all missing tickers using AI/ticker resolver."""
    from ..utils.ticker_resolver import resolve_ticker
    
    from ..utils.ticker_resolver import is_update_event
    missing_companies = [c for c in Company.query.all() if not c.ticker_symbol or is_update_event(c.name)]
    
    stats = {
        'total': len(missing_companies),
        'resolved': 0,
        'other': 0,
        'failed': 0
    }
    
    for company in missing_companies:
        try:
            ticker, is_other, source = resolve_ticker(company.name)
            if is_other:
                company.ticker_symbol = None
                stats['other'] += 1
            elif ticker:
                company.ticker_symbol = ticker
                stats['resolved'] += 1
            else:
                stats['failed'] += 1
        except Exception as e:
            stats['failed'] += 1
            current_app.logger.error(f"Error resolving ticker for {company.name}: {e}")
    
    db.session.commit()
    
    flash(f'Ticker resolution: {stats["resolved"]} resolved, {stats["other"]} marked as Other, {stats["failed"]} failed.', 'success')
    return redirect(url_for('admin.unified_update'))


@admin_bp.route('/site-partners', methods=['GET', 'POST'])
@admin_required
def site_partners():
    """Edit only the public club-partners block; changes are visible immediately."""
    form = SitePartnersForm()
    if request.method == 'GET':
        for partner in get_partners():
            form.partners.append_entry(partner)
    if form.validate_on_submit():
        partners = []
        for entry in form.partners:
            values = {key: (entry[key].data or '').strip()
                      for key in ('name', 'website', 'logo')}
            if not values['name'] and (values['website'] or values['logo']):
                entry.form.name.errors = list(entry.form.name.errors) + ['Enter a partner name.']
                break
            if values['name']:
                partners.append(values)
        else:
            SystemSettings.set('site_partners', partners, value_type='json')
            return redirect(url_for('main.index') + '#partners')
    return render_template('admin/site_partners.html', form=form)
