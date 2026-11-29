"""Time-windowed purchase ballots. No pricing, trades or Board-vote writes."""
import re
from datetime import datetime, date
from zoneinfo import ZoneInfo
from sqlalchemy import case, func
from sqlalchemy.orm import joinedload
from ..extensions import db
from ..models import (Analysis, Company, CompanyTickerMapping, Vote, SystemSettings,
                      PurchaseRecommendation as Proposal, PurchaseRecommendationVote as Ballot,
                      PurchaseRecommendationAttachment as Attachment,
                      PurchaseRecommendationComment as Comment,
                      analysis_analysts)

MODES = ('board', 'approved', 'any')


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
    return proposal.withdrawn_at is None and proposal.expires_at > (now or datetime.utcnow())


def local_time(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=ZoneInfo('UTC'))
    return value.astimezone(ZoneInfo('Europe/Prague')).strftime('%d.%m.%Y %H:%M')


def proposal_rows(user_id, history=False, page=1, now=None):
    now = now or datetime.utcnow()
    counts = db.session.query(Ballot.recommendation_id,
        func.sum(case((Ballot.vote.is_(True), 1), else_=0)).label('yes'),
        func.sum(case((Ballot.vote.is_(False), 1), else_=0)).label('no')).group_by(Ballot.recommendation_id).subquery()
    mine = db.session.query(Ballot.recommendation_id, Ballot.vote).filter(Ballot.user_id == user_id).subquery()
    files = db.session.query(Attachment.recommendation_id,func.count(Attachment.id).label('count')).group_by(Attachment.recommendation_id).subquery()
    query = db.session.query(Proposal, func.coalesce(counts.c.yes, 0), func.coalesce(counts.c.no, 0), mine.c.vote,
                             func.coalesce(files.c.count,0)).outerjoin(
        counts, counts.c.recommendation_id == Proposal.id).outerjoin(mine, mine.c.recommendation_id == Proposal.id).outerjoin(
        files, files.c.recommendation_id == Proposal.id)
    condition = (Proposal.withdrawn_at.is_(None)) & (Proposal.expires_at > now)
    if history:
        query = query.filter(~condition).order_by(func.coalesce(Proposal.withdrawn_at, Proposal.expires_at).desc(), Proposal.id.desc())
    else:
        query = query.filter(condition).order_by(func.coalesce(counts.c.yes, 0).desc(), Proposal.expires_at, Proposal.id)
    total = query.count()
    rows = query.options(joinedload(Proposal.analysis).joinedload(Analysis.company), joinedload(Proposal.company),
                         joinedload(Proposal.author)).offset((page-1)*25).limit(25).all()
    ids = [p.id for p, *_ in rows]
    files = {}
    for a in Attachment.query.filter(Attachment.recommendation_id.in_(ids)).order_by(Attachment.created_at).all() if ids else []:
        files.setdefault(a.recommendation_id, []).append(a)
    own = analyst_authors([p for p, *_ in rows])
    comments = comments_for(ids)
    result = []
    for p, yes, no, mine_vote, file_count in rows:
        by_analyst = (p.analysis_id, p.author_id) in own
        result.append(dict(proposal=p, yes=yes, no=no, mine=mine_vote, expires_local=local_time(p.expires_at),
                           created_local=local_time(p.created_at), attachment_count=file_count,
                           attachments=files.get(p.id, []), days_left=days_left(p, now),
                           comments=comments.get(p.id, []),
                           by_analyst=by_analyst,
                           opportunity=opportunity_reason(p, by_analyst) if p.is_opportunity else None))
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
    analysis_ids = {p.analysis_id for p in proposals}
    if not analysis_ids:
        return set()
    return {(aid, uid) for aid, uid in db.session.query(
        analysis_analysts.c.analysis_id, analysis_analysts.c.user_id).filter(
        analysis_analysts.c.analysis_id.in_(analysis_ids), analysis_analysts.c.role == 'analyst')}
