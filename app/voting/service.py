"""Time-windowed stock decision ballots (Buy / Watchlist / Not interested) + legacy For / Against."""
import re
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
from sqlalchemy import case, func
from sqlalchemy.orm import joinedload
from ..extensions import db
from ..models import (
    Analysis, Company, CompanyTickerMapping, Vote, SystemSettings,
    PurchaseRecommendation as Proposal, PurchaseRecommendationVote as Ballot,
    PurchaseRecommendationAttachment as Attachment,
    PurchaseRecommendationComment as Comment,
    VotingCaptureBatch, VotingUnassignedVote,
    analysis_analysts,
)

MODES = ('board', 'approved', 'any')
PRAGUE_TZ = ZoneInfo('Europe/Prague')


def prague_today():
    return datetime.now(PRAGUE_TZ).date()


def eligibility_mode():
    mode = SystemSettings.get('purchase_voting_eligibility', 'board')
    return mode if mode in MODES else 'board'


def eligible_analyses(mode=None, author_id=None):
    mode = mode or eligibility_mode()
    board = db.session.query(Vote.analysis_id,
        func.sum(case((Vote.vote.is_(True), 1), else_=0)).label('yes'),
        func.sum(case((Vote.vote.is_(False), 1), else_=0)).label('no')).group_by(Vote.analysis_id).subquery()
    other = db.session.query(CompanyTickerMapping.id).filter(
        CompanyTickerMapping.company_name == Company.name,
        CompanyTickerMapping.is_other_event.is_(True)).exists()
    query = db.session.query(Analysis, func.coalesce(board.c.yes, 0), func.coalesce(board.c.no, 0)).join(
        Company, Company.id == Analysis.company_id).outerjoin(board, board.c.analysis_id == Analysis.id).filter(
        Analysis.analysis_date <= date.today(), ~other)
    if mode != 'any':
        query = query.filter(Analysis.status.in_(['On Watchlist', 'Portfolio']))
    if mode == 'board':
        query = query.filter(func.coalesce(board.c.yes, 0) > func.coalesce(board.c.no, 0))
    if author_id is not None:
        query = query.join(analysis_analysts, analysis_analysts.c.analysis_id == Analysis.id).filter(
            analysis_analysts.c.user_id == author_id, analysis_analysts.c.role == 'analyst')
    return query.options(joinedload(Analysis.company)).order_by(Company.name, Analysis.analysis_date.desc()).all()


def featured_meeting_analyses(today=None, lookahead_days=14):
    """Scheduled Notion analyses for today (preferred) or the next upcoming meeting date.

    Returns a list of dicts ready for the glowing prefilled 'Start vote' CTA.
    """
    today = today or prague_today()
    other = db.session.query(CompanyTickerMapping.id).filter(
        CompanyTickerMapping.company_name == Company.name,
        CompanyTickerMapping.is_other_event.is_(True)).exists()
    base = (
        Analysis.query.join(Company, Company.id == Analysis.company_id)
        .options(joinedload(Analysis.company))
        .filter(~other, Analysis.status != 'Other')
    )
    today_rows = base.filter(Analysis.analysis_date == today).order_by(Analysis.id.asc()).all()
    if today_rows:
        chosen = today_rows
        is_today = True
    else:
        upcoming = (
            base.filter(
                Analysis.analysis_date > today,
                Analysis.analysis_date <= today + timedelta(days=lookahead_days),
            )
            .order_by(Analysis.analysis_date.asc(), Analysis.id.asc())
            .all()
        )
        if upcoming:
            nearest_date = upcoming[0].analysis_date
            chosen = [a for a in upcoming if a.analysis_date == nearest_date]
            is_today = False
        else:
            # Fallback: most recent analysis within the last 7 days if none scheduled ahead
            recent = (
                base.filter(
                    Analysis.analysis_date <= today,
                    Analysis.analysis_date >= today - timedelta(days=7),
                )
                .order_by(Analysis.analysis_date.desc(), Analysis.id.desc())
                .all()
            )
            if not recent:
                return []
            latest_date = recent[0].analysis_date
            chosen = [a for a in recent if a.analysis_date == latest_date]
            is_today = (latest_date == today)

    now = datetime.utcnow()
    active_by_company = {}
    for p in Proposal.query.filter(
        Proposal.withdrawn_at.is_(None),
        Proposal.closed_at.is_(None),
        Proposal.expires_at > now,
    ).all():
        cid = p.company_id or (p.analysis.company_id if p.analysis else None)
        if cid:
            active_by_company[cid] = p.id

    out = []
    for a in chosen:
        analysts = [u.full_name or u.email.split('@')[0] for u in a.analysts_list]
        out.append({
            'analysis_id': a.id,
            'company_id': a.company_id,
            'company_name': a.company.name,
            'ticker': a.company.ticker_symbol or '',
            'analysis_date': a.analysis_date,
            'date_label': a.analysis_date.strftime('%d.%m.%Y'),
            'status': a.status,
            'analysts': analysts,
            'is_today': is_today,
            'days_until': (a.analysis_date - today).days,
            'active_proposal_id': active_by_company.get(a.company_id),
        })
    return out


def past_analyses_catalog(limit=250):
    """Past & scheduled analyses (newest first) so admins can start votes on past stocks in 1 click."""
    other = db.session.query(CompanyTickerMapping.id).filter(
        CompanyTickerMapping.company_name == Company.name,
        CompanyTickerMapping.is_other_event.is_(True)).exists()
    rows = (
        Analysis.query.join(Company, Company.id == Analysis.company_id)
        .options(joinedload(Analysis.company))
        .filter(~other, Analysis.status != 'Other')
        .order_by(Analysis.analysis_date.desc(), Analysis.id.desc())
        .limit(limit)
        .all()
    )
    now = datetime.utcnow()
    active_by_company = {}
    for p in Proposal.query.filter(
        Proposal.withdrawn_at.is_(None),
        Proposal.closed_at.is_(None),
        Proposal.expires_at > now,
    ).all():
        cid = p.company_id or (p.analysis.company_id if p.analysis else None)
        if cid:
            active_by_company[cid] = p.id

    out = []
    for a in rows:
        out.append({
            'analysis_id': a.id,
            'company_id': a.company_id,
            'company_name': a.company.name,
            'ticker': a.company.ticker_symbol or '',
            'analysis_date': a.analysis_date,
            'date_label': a.analysis_date.strftime('%d.%m.%Y'),
            'status': a.status,
            'tally': analyst_vote_counts(a.comment),
            'active_proposal_id': active_by_company.get(a.company_id),
        })
    return out


def board_counts(analysis_id):
    """Board for/against on one analysis (0/0 when it has none or there is no analysis)."""
    if analysis_id is None:
        return 0, 0
    yes, no = db.session.query(func.sum(case((Vote.vote.is_(True), 1), else_=0)),
                               func.sum(case((Vote.vote.is_(False), 1), else_=0))).filter(
        Vote.analysis_id == analysis_id).one()
    return int(yes or 0), int(no or 0)


def opportunity_target(name):
    """Resolve a typed company to (company, latest analysis); (None, None) when the club has neither."""
    clean = ' '.join((name or '').split())
    company = Company.query.filter(func.lower(Company.name) == clean.lower()).order_by(Company.id).first()
    if company is None:
        return None, None
    analysis = Analysis.query.filter_by(company_id=company.id).order_by(
        Analysis.analysis_date.desc().nullslast(), Analysis.id.desc()).first()
    return company, analysis


def opportunity_companies():
    """Names offered as suggestions in the opportunity form."""
    return [name for name, in db.session.query(Company.name).join(
        Analysis, Analysis.company_id == Company.id).distinct().order_by(Company.name).all()]


TICKER_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9.\-:]{0,14}$')


def suggestion_choices():
    """Every analysed company for the composer, watchlist/portfolio first: (name, ticker, status)."""
    rows = db.session.query(Company.name, Company.ticker_symbol, Analysis.status, Analysis.analysis_date).join(
        Analysis, Analysis.company_id == Company.id).order_by(Company.name, Analysis.analysis_date.desc()).all()
    latest = {}
    for name, ticker, status, _ in rows:
        latest.setdefault(name, (name, ticker, status))
    watch = [r for r in latest.values() if r[2] in ('On Watchlist', 'Portfolio')]
    rest = [r for r in latest.values() if r[2] not in ('On Watchlist', 'Portfolio')]
    return watch, rest


SCREEN_METRICS = [
    # key, label, kind ('pct' = fraction shown as %, 'x' = multiple, 'num'), better ('low'/'high')
    ('return_since', 'Return since analysis', 'pct_points', 'high'),
    ('upside', 'Upside to target', 'pct', 'high'),
    ('forwardPE', 'P/E fwd', 'x', 'low'),
    ('priceToSalesTrailing12Months', 'P/S', 'x', 'low'),
    ('enterpriseToEbitda', 'EV/EBITDA', 'x', 'low'),
    ('fcfYield', 'FCF yield', 'pct', 'high'),
    ('revenueGrowth', 'Revenue growth', 'pct', 'high'),
    ('returnOnEquity', 'ROE', 'pct', 'high'),
    ('operatingMargins', 'Op. margin', 'pct', 'high'),
    ('52WeekChange', '52w change', 'pct', 'high'),
    ('dividendYield', 'Div. yield', 'pct', 'high'),
    ('beta', 'Beta', 'num', 'low'),
]


def screener_rows():
    """Watchlist/portfolio companies with stored metrics. One DB read each; no network."""
    from ..models import PerformanceCalculation
    from ..utils.company_fundamentals import fundamentals_context
    latest = {}
    for analysis in Analysis.query.options(joinedload(Analysis.company)).filter(
            Analysis.analysis_date <= date.today()).order_by(Analysis.analysis_date.desc(), Analysis.id.desc()).all():
        latest.setdefault(analysis.company_id, analysis)
    watched = {cid: a for cid, a in latest.items() if a.status in ('On Watchlist', 'Portfolio')}
    if not watched:
        return []
    returns = {}
    for calc in PerformanceCalculation.query.filter(PerformanceCalculation.analysis_id.in_(
            [a.id for a in watched.values()])).order_by(PerformanceCalculation.calculation_date).all():
        returns[calc.analysis_id] = float(calc.return_pct)
    try:
        stats = {r['company'].id: r for r in fundamentals_context([a.company for a in watched.values()])['fundamentals']}
    except Exception:
        stats = {}
    rows = []
    for cid, analysis in watched.items():
        info = stats.get(cid, {})
        numeric = dict(info.get('numeric') or {})
        price, target = numeric.get('regularMarketPrice'), numeric.get('targetMeanPrice')
        numeric['upside'] = (target / price - 1) if price and target else None
        numeric['return_since'] = returns.get(analysis.id)
        rows.append(dict(name=analysis.company.name, ticker=analysis.company.ticker_symbol or '',
                         status=analysis.status, date=analysis.analysis_date,
                         sector=info.get('sector') or getattr(analysis.company, 'sector', None) or '',
                         metrics={key: numeric.get(key) for key, *_ in SCREEN_METRICS}))
    return sorted(rows, key=lambda r: r['name'].lower())


def resolve_suggestion(text):
    """Typed company name or ticker -> (company or None, display name, ticker or None)."""
    clean = ' '.join((text or '').split())
    match = re.fullmatch(r'(.+?)\s*(?:\((\S+)\)|·\s*(\S+))', clean)
    candidates = [clean] + ([match[1]] if match else [])
    for value in candidates:
        company = Company.query.filter(func.lower(Company.name) == value.lower()).order_by(Company.id).first()
        if company:
            return company, company.name, company.ticker_symbol
    ticker = (match[2] or match[3]) if match else clean
    if ticker and TICKER_RE.match(ticker):
        company = Company.query.filter(func.upper(Company.ticker_symbol) == ticker.upper()).order_by(Company.id).first()
        if company:
            return company, company.name, company.ticker_symbol
    if match:
        return None, match[1], (match[2] or match[3]).upper()
    if TICKER_RE.match(clean) and ' ' not in clean and len(clean) <= 8:
        return None, clean.upper(), clean.upper()
    return None, clean, None


def opportunity_reason(proposal, by_analyst):
    if proposal.analysis_id is None:
        return 'opportunity_new'
    if not by_analyst:
        return 'opportunity_foreign'
    return 'opportunity_unvoted'


def analyst_vote_counts(comment):
    """Read the club tally imported from Notion: for, neutral, against, absent."""
    text = (comment or '').strip()
    current = re.fullmatch(r'(\d+)\s*[-–]\s*\d+\s*[-–]\s*(\d+)\s*[-–]\s*\d+', text)
    if current:
        return int(current[1]), int(current[2])
    older = re.fullmatch(
        r'(\d+)\s+pro\s*[-–]\s*\d+\s+neu(?:trálně)?\s*[-–]\s*(\d+)\s+proti',
        text, re.IGNORECASE,
    )
    return (int(older[1]), int(older[2])) if older else None


def active(proposal, now=None):
    return (
        proposal.withdrawn_at is None
        and proposal.closed_at is None
        and proposal.expires_at > (now or datetime.utcnow())
    )


def local_time(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=ZoneInfo('UTC'))
    return value.astimezone(PRAGUE_TZ).strftime('%d.%m.%Y %H:%M')


def proposal_rows(user_id, history=False, page=1, now=None, only_id=None):
    """One page of list rows, or (only_id) the single row the detail page reuses."""
    now = now or datetime.utcnow()
    counts = db.session.query(
        Ballot.recommendation_id,
        func.sum(case((Ballot.vote.is_(True), 1), else_=0)).label('yes'),
        func.sum(case((Ballot.vote.is_(False), 1), else_=0)).label('no'),
        func.sum(case((Ballot.choice == 'buy', 1), else_=0)).label('buy'),
        func.sum(case((Ballot.choice == 'watchlist', 1), else_=0)).label('watchlist'),
        func.sum(case((Ballot.choice == 'not_interested', 1), else_=0)).label('not_interested'),
        func.sum(case((Ballot.choice == 'neutral', 1), else_=0)).label('neutral'),
    ).group_by(Ballot.recommendation_id).subquery()

    unassigned = db.session.query(
        VotingUnassignedVote.recommendation_id,
        func.sum(case((VotingUnassignedVote.choice == 'buy', 1), else_=0)).label('u_buy'),
        func.sum(case((VotingUnassignedVote.choice == 'watchlist', 1), else_=0)).label('u_watchlist'),
        func.sum(case((VotingUnassignedVote.choice == 'not_interested', 1), else_=0)).label('u_not_interested'),
        func.sum(case((VotingUnassignedVote.choice == 'neutral', 1), else_=0)).label('u_neutral'),
        func.count(VotingUnassignedVote.id).label('u_total'),
        func.sum(case((VotingUnassignedVote.status == 'flagged', 1), else_=0)).label('u_flagged'),
    ).filter(VotingUnassignedVote.status != 'resolved').group_by(VotingUnassignedVote.recommendation_id).subquery()

    mine = db.session.query(
        Ballot.recommendation_id, Ballot.vote, Ballot.choice
    ).filter(Ballot.user_id == user_id).subquery()

    files_q = db.session.query(
        Attachment.recommendation_id, func.count(Attachment.id).label('count')
    ).group_by(Attachment.recommendation_id).subquery()

    buy_sort = func.coalesce(counts.c.buy, 0) + func.coalesce(unassigned.c.u_buy, 0) + func.coalesce(counts.c.yes, 0)

    query = db.session.query(
        Proposal,
        func.coalesce(counts.c.yes, 0),
        func.coalesce(counts.c.no, 0),
        func.coalesce(counts.c.buy, 0) + func.coalesce(unassigned.c.u_buy, 0),
        func.coalesce(counts.c.watchlist, 0) + func.coalesce(unassigned.c.u_watchlist, 0),
        func.coalesce(counts.c.not_interested, 0) + func.coalesce(unassigned.c.u_not_interested, 0),
        func.coalesce(counts.c.neutral, 0) + func.coalesce(unassigned.c.u_neutral, 0),
        func.coalesce(unassigned.c.u_total, 0),
        func.coalesce(unassigned.c.u_flagged, 0),
        mine.c.vote,
        mine.c.choice,
        func.coalesce(files_q.c.count, 0),
    ).outerjoin(
        counts, counts.c.recommendation_id == Proposal.id
    ).outerjoin(
        unassigned, unassigned.c.recommendation_id == Proposal.id
    ).outerjoin(
        mine, mine.c.recommendation_id == Proposal.id
    ).outerjoin(
        files_q, files_q.c.recommendation_id == Proposal.id
    )

    condition = (Proposal.withdrawn_at.is_(None)) & (Proposal.closed_at.is_(None)) & (Proposal.expires_at > now)
    if only_id is not None:
        query = query.filter(Proposal.id == only_id)
    elif history:
        query = query.filter(~condition).order_by(
            func.coalesce(Proposal.closed_at, Proposal.withdrawn_at, Proposal.expires_at).desc(),
            Proposal.id.desc(),
        )
    else:
        query = query.filter(condition).order_by(
            Proposal.created_at.desc(),
            buy_sort.desc(),
            Proposal.expires_at,
            Proposal.id,
        )

    total = query.count()
    rows = query.options(
        joinedload(Proposal.analysis).joinedload(Analysis.company),
        joinedload(Proposal.company),
        joinedload(Proposal.author),
    ).offset((page - 1) * 25).limit(25).all()

    ids = [p.id for p, *_ in rows]
    files = {}
    for a in Attachment.query.filter(Attachment.recommendation_id.in_(ids)).order_by(Attachment.created_at).all() if ids else []:
        files.setdefault(a.recommendation_id, []).append(a)
    own = analyst_authors([p for p, *_ in rows])
    comments = comments_for(ids)
    processing_ids = set()
    if ids:
        processing_ids = {
            rid for (rid,) in db.session.query(VotingCaptureBatch.recommendation_id).filter(
                VotingCaptureBatch.recommendation_id.in_(ids),
                VotingCaptureBatch.status == 'processing',
            ).distinct().all()
        }

    result = []
    for (p, yes, no, buy, watchlist, not_interested, neutral, u_total, u_flagged,
         mine_vote, mine_choice, file_count) in rows:
        by_analyst = (p.analysis_id, p.author_id) in own
        eff_mine = mine_choice or ('buy' if mine_vote is True else ('not_interested' if mine_vote is False else None))
        result.append(dict(
            proposal=p,
            is_legacy=p.is_legacy,
            yes=yes,
            no=no,
            buy=buy,
            watchlist=watchlist,
            not_interested=not_interested,
            neutral=neutral,
            unassigned_count=u_total,
            flagged_count=u_flagged,
            mine=mine_vote,
            mine_choice=eff_mine,
            expires_local=local_time(p.expires_at),
            created_local=local_time(p.created_at),
            closed_local=local_time(p.closed_at) if p.closed_at else None,
            attachment_count=file_count,
            attachments=files.get(p.id, []),
            days_left=days_left(p, now),
            comments=comments.get(p.id, []),
            by_analyst=by_analyst,
            opportunity=opportunity_reason(p, by_analyst) if p.is_opportunity else None,
            processing=p.id in processing_ids,
        ))
    return result, total


def comments_for(ids):
    """{recommendation_id: [comments, oldest first]} in one query."""
    result = {}
    if ids:
        for c in Comment.query.options(joinedload(Comment.author)).filter(
                Comment.recommendation_id.in_(ids)).order_by(Comment.created_at, Comment.id).all():
            result.setdefault(c.recommendation_id, []).append(c)
    return result


def days_left(proposal, now=None):
    """Whole days until expiry, rounded up so 'expires today' still reads as 1."""
    if not active(proposal, now):
        return 0
    remaining = proposal.expires_at - (now or datetime.utcnow())
    return remaining.days + (1 if remaining.seconds or remaining.microseconds else 0)


def analyst_authors(proposals):
    """(analysis_id, user_id) pairs where the proposer is one of the analysis' own analysts."""
    analysis_ids = {p.analysis_id for p in proposals if p.analysis_id is not None}
    if not analysis_ids:
        return set()
    return {(aid, uid) for aid, uid in db.session.query(
        analysis_analysts.c.analysis_id, analysis_analysts.c.user_id).filter(
        analysis_analysts.c.analysis_id.in_(analysis_ids), analysis_analysts.c.role == 'analyst')}
