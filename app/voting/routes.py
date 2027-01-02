from datetime import datetime, timedelta
import os
from flask import (
    Blueprint, abort, current_app, jsonify, make_response, redirect,
    render_template, request, send_file, session, url_for,
)
from flask_login import current_user
from sqlalchemy import func
from sqlalchemy.orm import joinedload

from ..extensions import csrf, db
from ..models import (
    ActivityLog, Analysis, Company, SystemSettings, User,
    PurchaseRecommendation as Proposal,
    PurchaseRecommendationVote as Ballot,
    PurchaseRecommendationEvent as Event,
    PurchaseRecommendationAttachment as Attachment,
    PurchaseRecommendationComment as Comment,
    VotingCaptureBatch, VotingExtensionToken, VotingUnassignedVote,
)
from .forms import (
    AttachmentForm, BallotForm, CommentForm, EditRecommendationForm, EligibilityForm,
    ExtendForm, OpportunityForm, RecommendationForm, StartVoteForm, SuggestForm, WithdrawForm,
)
from . import storage
from .rounds import (
    EXPLICIT_CHOICES, apply_meeting_rounds, authenticate_extension_token,
    create_extension_token, decision_counts, ensure_share_token,
    proposal_voter_breakdown, record_member_choice, resolve_unassigned_manual,
)
from .screenshots import start_screenshot_batch_async
from .service import (
    active, analyst_authors, analyst_vote_counts, board_counts, comments_for, days_left,
    eligibility_mode, eligible_analyses, featured_meeting_analyses, local_time,
    opportunity_companies, opportunity_reason, opportunity_target, past_analyses_catalog,
    prague_today, proposal_rows, resolve_suggestion, screener_rows, suggestion_choices,
    SCREEN_METRICS,
)
from ..utils.member_roster import (
    auto_resolve_unassigned_votes, canonical_roster, clean_meet_name,
    match_member, normalize_email, schedule_ai_identity_resolution,
    serialize_roster_for_client, sync_notion_members, upsert_alias,
)

HOT_COOLDOWN = timedelta(hours=1)
PUBLIC_ENDPOINTS = frozenset({
    'voting.unsubscribe',
    'voting.share_view',
    'voting.share_vote',
    'voting.share_state',
})
EXTENSION_ENDPOINTS = frozenset({
    'voting.ext_bootstrap',
    'voting.ext_start',
    'voting.ext_vote_detail',
    'voting.ext_capture',
    'voting.ext_assign',
    'voting.ext_options',
})

voting_bp = Blueprint('voting', __name__)


@voting_bp.app_context_processor
def voting_entry_point():
    def active_proposal_count():
        return Proposal.query.filter(
            Proposal.withdrawn_at.is_(None),
            Proposal.closed_at.is_(None),
            Proposal.expires_at > datetime.utcnow(),
        ).count()
    return dict(active_proposal_count=active_proposal_count, local_time=local_time,
                hot_ready_at=hot_ready_at)


def hot_ready_at(proposal, now=None):
    """None when a hot-stock email can go out now, else the earliest time it can."""
    if proposal.hot_sent_at is None:
        return None
    ready = proposal.hot_sent_at + HOT_COOLDOWN
    return ready if ready > (now or datetime.utcnow()) else None


def _cors_origin():
    origin = request.headers.get('Origin', '')
    if origin.startswith('chrome-extension://') or origin.startswith('moz-extension://') or origin == 'https://meet.google.com':
        return origin
    return None


def _apply_ext_cors(response):
    origin = _cors_origin()
    if origin:
        response.headers['Access-Control-Allow-Origin'] = origin
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Headers'] = 'Authorization, Content-Type'
        response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
        response.headers['Vary'] = 'Origin'
    return response


def _extension_actor():
    """Authenticate an extension API call via Bearer token or an active admin session."""
    token_user = authenticate_extension_token(request.headers.get('Authorization'))
    if token_user is not None:
        return token_user
    if current_user.is_authenticated and current_user.is_active and can_administer():
        return current_user
    return None


@voting_bp.before_request
def require_member():
    if request.endpoint in PUBLIC_ENDPOINTS:
        return None
    if request.endpoint in EXTENSION_ENDPOINTS:
        if request.method == 'OPTIONS':
            return _apply_ext_cors(make_response('', 204))
        return None  # Checked per-endpoint via _extension_actor()
    if not current_user.is_authenticated:
        from ..extensions import login_manager
        return login_manager.unauthorized()
    if not current_user.is_active:
        abort(403)


@voting_bp.after_request
def live_responses(response):
    response.headers['Cache-Control'] = 'no-store'
    if request.endpoint in EXTENSION_ENDPOINTS:
        _apply_ext_cors(response)
    return response


def event(proposal, kind, **details):
    db.session.add(Event(recommendation_id=proposal.id, actor_id=current_user.id, kind=kind, details=details))


def outcome(key, status=303, history=False):
    if status != 303:
        return render_template('voting/error.html', message_key='voting.' + key), status
    return redirect(url_for('voting.history' if history else 'voting.index', notice=key), code=303)


def locked_proposal(proposal_id):
    row = db.session.query(Proposal).filter_by(id=proposal_id).with_for_update().first()
    if row is None:
        abort(404)
    return row


def can_administer():
    return current_user.is_authenticated and current_user.is_admin and not session.get('admin_view_as_user')


def can_edit_proposal(proposal):
    return proposal.author_id == current_user.id or can_administer()


def page_context(history=False):
    page = max(1, request.args.get('page', 1, type=int))
    rows, total = proposal_rows(current_user.id, history, page)
    mode = eligibility_mode()
    approved = eligible_analyses(mode)
    owned = {a.id for a, yes, no in eligible_analyses(mode, current_user.id)}
    proposable = {a.id for a, _, _ in approved} if can_administer() else owned
    now = datetime.utcnow()
    active_companies = {
        cid for cid, in db.session.query(Proposal.company_id).filter(
            Proposal.author_id == current_user.id,
            Proposal.withdrawn_at.is_(None),
            Proposal.closed_at.is_(None),
            Proposal.expires_at > now,
        ).all()
    }
    active_owned = {a.id for a, yes, no in approved if a.company_id in active_companies}
    admin_flag = can_administer()
    featured = featured_meeting_analyses() if not history else []
    past_catalog = past_analyses_catalog(limit=250) if admin_flag else []
    ext_tokens = (
        VotingExtensionToken.query.filter_by(user_id=current_user.id, revoked_at=None)
        .order_by(VotingExtensionToken.created_at.desc())
        .all()
        if admin_flag else []
    )
    return dict(
        rows=rows, total=total, page=page, has_more=page * 25 < total, history=history,
        mode=mode, approved=approved, owned=owned, active_owned=active_owned,
        proposable=proposable, can_administer=admin_flag,
        can_propose=bool(proposable - active_owned),
        featured_analyses=featured,
        past_catalog=past_catalog,
        ext_tokens=ext_tokens,
        csrf_form=WithdrawForm(), create_form=RecommendationForm(),
        start_form=StartVoteForm(),
        opportunity_form=OpportunityForm(), opportunity_names=opportunity_companies(),
        suggest_form=SuggestForm(), suggest_choices=suggestion_choices(),
        screen_rows=screener_rows() if not history else [], screen_metrics=SCREEN_METRICS,
        notice=request.args.get('notice') if request.args.get('notice') in NOTICES else None,
    )


NOTICES = (
    'created', 'voted', 'removed', 'extended', 'renewed', 'withdrawn', 'deleted', 'closed_now',
    'reopened', 'attachment_removed', 'settings_saved', 'hot_sent', 'created_hot', 'renewed_hot',
    'hot_wait', 'hot_closed', 'roster_synced', 'unassigned_resolved',
)


@voting_bp.get('/')
def index():
    return render_template('voting/index.html', **page_context())


@voting_bp.get('/history')
def history():
    return render_template('voting/index.html', **page_context(True))


@voting_bp.get('/approved')
def approved():
    context = page_context()
    tallies = {a.id: analyst_vote_counts(a.comment) for a, _, _ in context['approved']}
    past_all = past_analyses_catalog(limit=250)
    return render_template(
        'voting/index.html',
        approved_view=True,
        analyst_tallies=tallies,
        past_all=past_all,
        **context,
    )


@voting_bp.get('/live')
def live():
    history_flag = request.args.get('history') == '1'
    page = max(1, request.args.get('page', 1, type=int))
    rows, total = proposal_rows(current_user.id, history_flag, page)
    response = jsonify(
        html=render_template(
            'voting/_proposals.html',
            rows=rows, history=history_flag, page=page,
            can_administer=can_administer(), csrf_form=WithdrawForm(),
        ),
        total=total,
    )
    response.headers['Cache-Control'] = 'no-store'
    return response


def _start_decision_vote(
    actor_id: int,
    *,
    analysis_id=None,
    stock_text=None,
    days=14,
    rationale='',
    hot=False,
):
    """Create (or return existing active) 3-option Buy/Watchlist/Not interested vote."""
    days = max(1, min(30, int(days or 14)))
    now = datetime.utcnow()
    analysis = None
    company = None
    opp_name = None
    opp_ticker = None

    if analysis_id:
        analysis = db.session.get(Analysis, int(analysis_id))
        if analysis is None:
            raise ValueError('Analysis not found')
        company = analysis.company
    elif stock_text:
        company, name, ticker = resolve_suggestion(stock_text)
        if not name:
            raise ValueError('Company or ticker is required')
        if company is not None:
            analysis = Analysis.query.filter_by(company_id=company.id).order_by(
                Analysis.analysis_date.desc().nullslast(), Analysis.id.desc()
            ).first()
        else:
            opp_name, opp_ticker = name, ticker
    else:
        raise ValueError('Select a stock or analysis')

    # Return an existing active vote for the same company instead of creating a duplicate!
    if company is not None:
        db.session.query(Company).filter_by(id=company.id).with_for_update().first()
        existing = Proposal.query.filter(
            Proposal.company_id == company.id,
            Proposal.withdrawn_at.is_(None),
            Proposal.closed_at.is_(None),
            Proposal.expires_at > now,
        ).first()
        if existing is not None:
            ensure_share_token(existing)
            db.session.commit()
            return existing, False
    elif opp_name:
        existing = Proposal.query.filter(
            Proposal.company_id.is_(None),
            func.lower(Proposal.opportunity_name) == opp_name.lower(),
            Proposal.withdrawn_at.is_(None),
            Proposal.closed_at.is_(None),
            Proposal.expires_at > now,
        ).first()
        if existing is not None:
            ensure_share_token(existing)
            db.session.commit()
            return existing, False

    yes, no = board_counts(analysis.id if analysis else None)
    p = Proposal(
        analysis_id=analysis.id if analysis else None,
        company_id=company.id if company else None,
        author_id=actor_id,
        kind='analysis' if analysis else 'opportunity',
        voting_format='decision',
        opportunity_name=opp_name,
        opportunity_ticker=opp_ticker,
        created_at=now,
        window_started_at=now,
        expires_at=now + timedelta(days=days),
        meeting_date=analysis.analysis_date if analysis else prague_today(),
        rationale=(rationale or '').strip(),
        eligibility_mode='decision',
        board_yes=yes,
        board_no=no,
    )
    ensure_share_token(p)
    db.session.add(p)
    db.session.flush()
    db.session.add(Event(
        recommendation_id=p.id,
        actor_id=actor_id,
        kind='created',
        details={
            'days': days,
            'expires_at': p.expires_at.isoformat(),
            'voting_format': 'decision',
            'analysis_id': p.analysis_id,
        },
    ))
    db.session.commit()
    if hot and current_user.is_authenticated:
        send_hot(locked_proposal(p.id))
    return p, True


@voting_bp.post('/start')
def start_vote():
    """Admin-only quick-start for today's Notion stock or any past stock."""
    if not can_administer():
        abort(403)
    form = StartVoteForm()
    if not form.validate_on_submit():
        return outcome('invalid', 400)
    try:
        p, created = _start_decision_vote(
            current_user.id,
            analysis_id=form.analysis_id.data,
            stock_text=form.stock.data,
            days=form.days.data or 14,
            rationale=form.rationale.data or '',
            hot=bool(form.hot.data),
        )
    except ValueError:
        return outcome('invalid_opportunity', 400)
    return redirect(
        url_for('voting.detail', proposal_id=p.id, notice='created' if created else None),
        code=303,
    )


@voting_bp.post('/<int:proposal_id>/close')
def close_now(proposal_id):
    """Admin closes an active vote immediately, preserving all votes in History."""
    if not can_administer():
        abort(403)
    if not WithdrawForm().validate_on_submit():
        return outcome('invalid', 400)
    p = locked_proposal(proposal_id)
    if not active(p):
        return outcome('closed', 409)
    p.closed_at = datetime.utcnow()
    event(p, 'closed_now')
    db.session.commit()
    if request.form.get('return_to') == 'detail':
        return redirect(url_for('voting.detail', proposal_id=p.id, notice='closed_now'), code=303)
    return outcome('closed_now', history=True)


@voting_bp.post('/<int:proposal_id>/reopen')
def reopen_vote(proposal_id):
    """Admin reopens a closed/expired decision vote for another 14 days."""
    if not can_administer():
        abort(403)
    if not WithdrawForm().validate_on_submit():
        return outcome('invalid', 400)
    p = locked_proposal(proposal_id)
    now = datetime.utcnow()
    days = max(1, min(30, request.form.get('days', 14, type=int)))
    p.closed_at = None
    p.withdrawn_at = None
    p.window_started_at = now
    p.expires_at = now + timedelta(days=days)
    ensure_share_token(p)
    event(p, 'reopened', days=days, expires_at=p.expires_at.isoformat())
    db.session.commit()
    return redirect(url_for('voting.detail', proposal_id=p.id, notice='reopened'), code=303)


def upload_metadata(file):
    """(metadata, error response) for an optional file on a new proposal."""
    if not file:
        return None, None
    if not storage.configured():
        return None, outcome('attachment_unavailable', 503)
    try:
        return storage.validate_upload(file), None
    except ValueError as exc:
        return None, outcome(str(exc), 400)


@voting_bp.post('/propose')
def propose():
    form = RecommendationForm()
    if not form.validate_on_submit():
        return outcome('invalid', 400)
    metadata, error = upload_metadata(form.file.data)
    if error:
        return error
    return create_analysis_proposal(form.analysis_id.data, form.days.data, form.rationale.data,
                                    form.file.data, metadata)


def create_analysis_proposal(analysis_id, days, rationale, file, metadata, hot=False):
    company_id = db.session.query(Analysis.company_id).filter_by(id=analysis_id).scalar()
    if company_id is None:
        return outcome('not_eligible', 403)
    db.session.query(Company).filter_by(id=company_id).with_for_update().first()
    mode = eligibility_mode()
    author_filter = None if can_administer() else current_user.id
    match = next(((a, yes, no) for a, yes, no in eligible_analyses(mode, author_filter) if a.id == analysis_id), None)
    if match is None:
        return outcome('not_eligible', 403)
    now = datetime.utcnow()
    previous = Proposal.query.filter_by(company_id=company_id, author_id=current_user.id).order_by(
        Proposal.id.desc()
    ).with_for_update().first()
    if previous and active(previous, now):
        return outcome('duplicate', 409)
    analysis, yes, no = match
    if previous and metadata:
        error = attachment_limits(previous.id, metadata)
        if error:
            return outcome(error, 409)
    if previous:
        renew_proposal(previous, days, mode, yes, no, now, rationale, analysis.id, kind='analysis')
        db.session.commit()
        return finish_proposal(previous.id, 'renewed', file, metadata, hot)
    p = Proposal(
        analysis_id=analysis.id, company_id=analysis.company_id, author_id=current_user.id,
        created_at=now, window_started_at=now, expires_at=now + timedelta(days=days),
        rationale=(rationale or '').strip(), eligibility_mode=mode, board_yes=yes, board_no=no,
        voting_format='decision', meeting_date=analysis.analysis_date,
    )
    ensure_share_token(p)
    db.session.add(p)
    db.session.flush()
    event(p, 'created', days=days, expires_at=p.expires_at.isoformat(), eligibility_mode=mode, board_yes=yes, board_no=no)
    db.session.commit()
    return finish_proposal(p.id, 'created', file, metadata, hot)


def finish_proposal(proposal_id, notice, file, metadata, hot=False):
    if hot and send_hot(locked_proposal(proposal_id)):
        notice += '_hot'
    if metadata is None:
        return outcome(notice)
    error, _ = store_attachment(proposal_id, file, metadata)
    return redirect(url_for('voting.detail', proposal_id=proposal_id,
                            notice='proposal_attachment_failed' if error else 'attachment_added',
                            _anchor='attachments'), code=303)


def renew_proposal(p, days, mode, yes, no, now, rationale=None, analysis_id=None, kind=None):
    ballots = Ballot.query.filter_by(recommendation_id=p.id).all()
    event(p, 'renewed', previous_start=p.window_started_at.isoformat(),
          previous_expiry=p.expires_at.isoformat(), previous_rationale=p.rationale,
          previous_mode=p.eligibility_mode, previous_analysis_id=p.analysis_id, previous_board_yes=p.board_yes,
          previous_board_no=p.board_no, carried_yes=sum(1 for v in ballots if v.vote is True),
          carried_no=sum(1 for v in ballots if v.vote is False), expires_at=(now + timedelta(days=days)).isoformat(),
          previous_kind=p.kind)
    p.window_started_at = now
    p.expires_at = now + timedelta(days=days)
    p.withdrawn_at = None
    p.closed_at = None
    p.eligibility_mode = mode
    p.board_yes = yes
    p.board_no = no
    ensure_share_token(p)
    if analysis_id is not None:
        p.analysis_id = analysis_id
    if kind is not None:
        p.kind = kind
    if rationale and rationale.strip():
        p.rationale = rationale.strip()


@voting_bp.post('/opportunity')
def propose_opportunity():
    form = OpportunityForm()
    if not form.validate_on_submit():
        return outcome('invalid_opportunity', 400)
    name = ' '.join(form.company_name.data.split())
    ticker = ' '.join((form.ticker.data or '').split()).upper() or None
    metadata, error = upload_metadata(form.file.data)
    if error:
        return error
    return create_opportunity(name, ticker, form.days.data, form.rationale.data, form.file.data, metadata)


def create_opportunity(name, ticker, days, rationale, file, metadata, hot=False):
    company, analysis = opportunity_target(name)
    now = datetime.utcnow()
    rationale = (rationale or '').strip()
    if company is not None:
        db.session.query(Company).filter_by(id=company.id).with_for_update().first()
        previous = Proposal.query.filter_by(company_id=company.id, author_id=current_user.id).order_by(
            Proposal.id.desc()
        ).with_for_update().first()
    else:
        previous = Proposal.query.filter(
            Proposal.company_id.is_(None),
            Proposal.author_id == current_user.id,
            func.lower(Proposal.opportunity_name) == name.lower(),
        ).order_by(Proposal.id.desc()).with_for_update().first()
    if previous and active(previous, now):
        return outcome('duplicate', 409)
    if previous and metadata:
        error = attachment_limits(previous.id, metadata)
        if error:
            return outcome(error, 409)
    yes, no = board_counts(analysis.id if analysis else None)
    if previous:
        renew_proposal(previous, days, 'opportunity', yes, no, now, rationale,
                       analysis.id if analysis else None, kind='opportunity')
        if company is None:
            previous.opportunity_ticker = ticker or previous.opportunity_ticker
        db.session.commit()
        return finish_proposal(previous.id, 'renewed', file, metadata, hot)
    p = Proposal(
        kind='opportunity', voting_format='decision',
        analysis_id=analysis.id if analysis else None,
        company_id=company.id if company else None,
        opportunity_name=None if company else name,
        opportunity_ticker=None if company else ticker,
        author_id=current_user.id, created_at=now, window_started_at=now,
        expires_at=now + timedelta(days=days), rationale=rationale,
        eligibility_mode='opportunity', board_yes=yes, board_no=no,
        meeting_date=prague_today(),
    )
    ensure_share_token(p)
    db.session.add(p)
    db.session.flush()
    event(p, 'created', days=days, expires_at=p.expires_at.isoformat(), eligibility_mode='opportunity',
          board_yes=yes, board_no=no, opportunity=name)
    db.session.commit()
    return finish_proposal(p.id, 'created', file, metadata, hot)


@voting_bp.post('/suggest')
def suggest():
    form = SuggestForm()
    if not form.validate_on_submit():
        return outcome('invalid_opportunity', 400)
    company, name, ticker = resolve_suggestion(form.stock.data)
    if not name:
        return outcome('invalid_opportunity', 400)
    metadata, error = upload_metadata(form.file.data)
    if error:
        return error
    hot = bool(form.hot.data)
    if company is not None:
        author_filter = None if can_administer() else current_user.id
        own = next((a for a, _, _ in eligible_analyses(eligibility_mode(), author_filter)
                    if a.company_id == company.id), None)
        if own is not None:
            return create_analysis_proposal(own.id, form.days.data, form.rationale.data, form.file.data,
                                            metadata, hot)
    return create_opportunity(name, ticker, form.days.data, form.rationale.data, form.file.data, metadata, hot)


def hot_recipients(sender_id):
    return User.query.filter(User.is_active.is_(True), User.hot_stock_emails.is_(True),
                             User.password_hash.isnot(None), User.id != sender_id).all()


def send_hot(p):
    from ..email_service import send_hot_stock_emails
    now = datetime.utcnow()
    if not active(p, now) or hot_ready_at(p, now):
        db.session.rollback()
        return False
    recipients = hot_recipients(current_user.id)
    p.hot_sent_at = now
    event(p, 'hot_sent', recipients=len(recipients))
    db.session.commit()
    send_hot_stock_emails(p, current_user, recipients)
    return True


@voting_bp.post('/<int:proposal_id>/hot')
def hot(proposal_id):
    if not WithdrawForm().validate_on_submit():
        return outcome('invalid', 400)
    p = locked_proposal(proposal_id)
    if not can_edit_proposal(p):
        abort(403)
    if not active(p):
        db.session.rollback()
        return outcome('hot_closed', 409)
    if not send_hot(p):
        return outcome('hot_wait', 429)
    return redirect(url_for('voting.index', notice='hot_sent', _anchor=f'proposal-{p.id}'), code=303)


@voting_bp.route('/unsubscribe/<token>', methods=['GET', 'POST'])
def unsubscribe(token):
    from ..email_service import user_from_unsubscribe_token
    user = user_from_unsubscribe_token(token)
    if user is None:
        abort(404)
    done = False
    if request.method == 'POST':
        if not WithdrawForm().validate_on_submit():
            abort(400)
        resubscribe = request.form.get('resubscribe') == '1'
        user.hot_stock_emails = resubscribe
        db.session.add(ActivityLog(user_id=user.id, action='hot_stock_emails',
                                   details='resubscribed' if resubscribe else 'unsubscribed by email link'))
        db.session.commit()
        done = True
    return render_template('voting/unsubscribe.html', user=user, done=done, csrf_form=WithdrawForm())


@voting_bp.post('/<int:proposal_id>/renew')
def renew(proposal_id):
    form = ExtendForm()
    if not form.validate_on_submit():
        return outcome('invalid', 400)
    p = locked_proposal(proposal_id)
    if p.author_id != current_user.id and not can_administer():
        abort(403)
    now = datetime.utcnow()
    if active(p, now):
        return outcome('duplicate', 409)
    if p.is_opportunity or p.eligibility_mode == 'decision':
        yes, no = board_counts(p.analysis_id)
        renew_proposal(p, form.days.data, p.eligibility_mode, yes, no, now)
        db.session.commit()
        return outcome('renewed')
    mode = eligibility_mode()
    candidates = eligible_analyses(mode, None if can_administer() else current_user.id)
    match = next(((a, yes, no) for a, yes, no in candidates if a.id == p.analysis_id), None)
    if match is None:
        match = next(((a, yes, no) for a, yes, no in candidates if a.company_id == p.company_id), None)
    if match is None:
        return outcome('not_eligible', 403)
    a, yes, no = match
    renew_proposal(p, form.days.data, mode, yes, no, now, analysis_id=a.id)
    db.session.commit()
    return outcome('renewed')


@voting_bp.post('/<int:proposal_id>/vote')
def vote(proposal_id):
    form = BallotForm()
    if not form.validate_on_submit():
        return outcome('invalid', 400)
    p = locked_proposal(proposal_id)
    now = datetime.utcnow()
    if not active(p, now):
        return outcome('closed', 409)

    raw_val = form.vote.data
    if p.is_legacy and raw_val in ('yes', 'no', 'remove'):
        row = Ballot.query.filter_by(recommendation_id=p.id, user_id=current_user.id).first()
        previous = row.vote if row else None
        value = None if raw_val == 'remove' else raw_val == 'yes'
        if value is None:
            if row:
                db.session.delete(row)
        elif row:
            row.vote = value
            row.updated_at = now
        else:
            db.session.add(Ballot(recommendation_id=p.id, user_id=current_user.id,
                                  vote=value, created_at=now, updated_at=now))
        if previous is not value:
            event(p, 'ballot', previous=previous, vote=value)
        db.session.commit()
        return outcome('removed' if value is None else 'voted')

    # New decision format (also accepts legacy 'yes'/'no' aliases smoothly)
    mapped = {'yes': 'buy', 'no': 'not_interested'}.get(raw_val, raw_val)
    record_member_choice(
        p, current_user.id, None if mapped == 'remove' else mapped,
        source='web', actor_id=current_user.id,
    )
    db.session.commit()
    # Auto-resolve any earlier unassigned Meet votes for this member!
    try:
        auto_resolve_unassigned_votes(current_user)
    except Exception:
        current_app.logger.debug('Auto-resolve unassigned skipped')
    if request.form.get('return_to') == 'detail':
        return redirect(url_for('voting.detail', proposal_id=p.id,
                                notice='removed' if mapped == 'remove' else 'voted'), code=303)
    return outcome('removed' if mapped == 'remove' else 'voted')


def comment_response(proposal, limit):
    if request.headers.get('X-Requested-With') == 'fetch':
        return render_template('voting/_comments.html', p=proposal, limit=limit,
                               comments=comments_for([proposal.id]).get(proposal.id, []),
                               csrf_form=WithdrawForm(), can_administer=can_administer())
    anchor = f'comments-{proposal.id}'
    if request.form.get('return_to') == 'list':
        list_view = 'index' if active(proposal) else 'history'
        page = max(1, request.form.get('page', 1, type=int))
        return redirect(url_for('voting.' + list_view, page=page, _anchor=anchor), code=303)
    return redirect(url_for('voting.detail', proposal_id=proposal.id, _anchor=anchor), code=303)


def comment_limit():
    return 2 if request.form.get('return_to') == 'list' else 0


@voting_bp.post('/<int:proposal_id>/comments')
def comment(proposal_id):
    form = CommentForm()
    body = ' '.join((form.body.data or '').split())
    if not form.validate_on_submit() or not body:
        return outcome('invalid_comment', 400)
    p = db.get_or_404(Proposal, proposal_id)
    db.session.add(Comment(recommendation_id=p.id, author_id=current_user.id, body=body))
    db.session.commit()
    return comment_response(p, comment_limit())


@voting_bp.post('/comments/<int:comment_id>/delete')
def comment_delete(comment_id):
    if not WithdrawForm().validate_on_submit():
        return outcome('invalid', 400)
    row = db.get_or_404(Comment, comment_id)
    if row.author_id != current_user.id and not can_administer():
        abort(403)
    p = db.get_or_404(Proposal, row.recommendation_id)
    db.session.delete(row)
    db.session.commit()
    return comment_response(p, comment_limit())


@voting_bp.post('/<int:proposal_id>/extend')
def extend(proposal_id):
    form = ExtendForm()
    if not form.validate_on_submit():
        return outcome('invalid', 400)
    p = locked_proposal(proposal_id)
    if p.author_id != current_user.id:
        abort(403)
    now = datetime.utcnow()
    if not active(p, now):
        return outcome('closed', 409)
    until = now + timedelta(days=form.days.data)
    if until <= p.expires_at:
        return outcome('not_later', 400)
    previous = p.expires_at
    p.expires_at = until
    event(p, 'extended', previous=previous.isoformat(), expires_at=until.isoformat())
    db.session.commit()
    return outcome('extended')


@voting_bp.post('/<int:proposal_id>/withdraw')
def withdraw(proposal_id):
    form = WithdrawForm()
    if not form.validate_on_submit():
        return outcome('invalid', 400)
    p = locked_proposal(proposal_id)
    if p.author_id != current_user.id:
        abort(403)
    if not active(p):
        return outcome('closed', 409)
    p.withdrawn_at = datetime.utcnow()
    event(p, 'withdrawn')
    db.session.commit()
    return outcome('withdrawn', history=True)


@voting_bp.post('/<int:proposal_id>/delete')
def delete(proposal_id):
    form = WithdrawForm()
    if not form.validate_on_submit():
        return outcome('invalid', 400)
    p = locked_proposal(proposal_id)
    if not can_edit_proposal(p):
        abort(403)
    was_active = active(p)
    keys = [a.object_key for a in Attachment.query.filter_by(recommendation_id=p.id).all()]
    company = p.company_name
    Attachment.query.filter_by(recommendation_id=p.id).delete(synchronize_session=False)
    Ballot.query.filter_by(recommendation_id=p.id).delete(synchronize_session=False)
    VotingUnassignedVote.query.filter_by(recommendation_id=p.id).delete(synchronize_session=False)
    VotingCaptureBatch.query.filter_by(recommendation_id=p.id).delete(synchronize_session=False)
    Comment.query.filter_by(recommendation_id=p.id).delete(synchronize_session=False)
    Event.query.filter_by(recommendation_id=p.id).delete(synchronize_session=False)
    db.session.add(ActivityLog(user_id=current_user.id, action='purchase_recommendation_deleted',
                               details=f'#{p.id} {company} (author {p.author_id})'))
    db.session.delete(p)
    db.session.commit()
    for key in keys if storage.configured() else []:
        try:
            storage.delete_uploaded(key)
        except Exception:
            current_app.logger.warning('Could not delete R2 object of a removed recommendation')
    return outcome('deleted', history=not was_active)


@voting_bp.post('/settings')
def settings():
    if not can_administer():
        abort(403)
    form = EligibilityForm()
    if not form.validate_on_submit():
        return outcome('invalid', 400)
    previous = eligibility_mode()
    row = SystemSettings.query.filter_by(key='purchase_voting_eligibility').first()
    if row is None:
        row = SystemSettings(key='purchase_voting_eligibility', value_type='string')
        db.session.add(row)
    row.value = form.mode.data
    db.session.add(ActivityLog(user_id=current_user.id, action='purchase_voting_eligibility',
                               details=f'{previous} -> {form.mode.data}'))
    db.session.commit()
    return outcome('settings_saved')


@voting_bp.get('/<int:proposal_id>')
def detail(proposal_id):
    p = db.get_or_404(Proposal, proposal_id)
    if not p.share_token:
        ensure_share_token(p)
        db.session.commit()
    rows, _ = proposal_rows(current_user.id, only_id=p.id)
    votes = Ballot.query.filter_by(recommendation_id=p.id).all()
    events = Event.query.options(joinedload(Event.actor)).filter_by(
        recommendation_id=p.id
    ).order_by(Event.created_at, Event.id).all()
    breakdown = proposal_voter_breakdown(p.id)
    batches = (
        VotingCaptureBatch.query.filter_by(recommendation_id=p.id)
        .order_by(VotingCaptureBatch.created_at.desc())
        .limit(8)
        .all()
    )
    admin_flag = can_administer()
    roster = serialize_roster_for_client() if admin_flag else []
    ext_tokens = (
        VotingExtensionToken.query.filter_by(user_id=current_user.id, revoked_at=None)
        .order_by(VotingExtensionToken.created_at.desc())
        .all()
        if admin_flag else []
    )
    return render_template(
        'voting/detail.html',
        p=p, rows=rows, history=not active(p), page=1,
        notice=request.args.get('notice') if request.args.get('notice') in NOTICES else None,
        yes=sum(1 for v in votes if v.vote is True),
        no=sum(1 for v in votes if v.vote is False),
        breakdown=breakdown,
        batches=batches,
        roster=roster,
        ext_tokens=ext_tokens,
        share_public_url=url_for('voting.share_view', token=p.share_token, _external=True),
        events=events, is_active=active(p), days_left=days_left(p),
        comments=comments_for([p.id]).get(p.id, []), csrf_form=WithdrawForm(),
        by_analyst=(p.analysis_id, p.author_id) in analyst_authors([p]),
        opportunity=opportunity_reason(p, (p.analysis_id, p.author_id) in analyst_authors([p])) if p.is_opportunity else None,
        attachments=Attachment.query.filter_by(recommendation_id=p.id).order_by(Attachment.created_at).all(),
        attachment_form=AttachmentForm(), storage_ready=storage.configured(),
        can_administer=admin_flag, can_edit=can_edit_proposal(p),
        edit_form=EditRecommendationForm(rationale=p.rationale),
        text_saved=request.args.get('notice') == 'text_saved',
        attachment_notice=request.args.get('notice') == 'attachment_added',
        attachment_removed=request.args.get('notice') == 'attachment_removed',
        attachment_retry=request.args.get('notice') == 'proposal_attachment_failed',
    )


@voting_bp.post('/<int:proposal_id>/edit')
def edit(proposal_id):
    form = EditRecommendationForm()
    if not form.validate_on_submit():
        return outcome('invalid_text', 400)
    proposal = locked_proposal(proposal_id)
    if not can_edit_proposal(proposal):
        abort(403)
    rationale = (form.rationale.data or '').strip()
    if proposal.rationale != rationale:
        event(proposal, 'text_edited', previous_rationale=proposal.rationale)
        proposal.rationale = rationale
        db.session.commit()
    list_view = 'index' if active(proposal) else 'history'
    if request.form.get('return_to') == list_view:
        page = max(1, request.form.get('page', 1, type=int))
        return redirect(url_for('voting.' + list_view, page=page, edited=proposal_id,
                                _anchor=f'proposal-{proposal_id}'), code=303)
    return redirect(url_for('voting.detail', proposal_id=proposal_id, notice='text_saved'), code=303)


# --- Smart Screenshot Import & Polling (Admin-only, Non-blocking) ---

@voting_bp.post('/<int:proposal_id>/screenshots')
def upload_screenshots(proposal_id):
    if not can_administer():
        abort(403)
    p = db.get_or_404(Proposal, proposal_id)
    if p.is_legacy:
        return jsonify({'error': 'Screenshots are only supported for Buy/Watchlist/Not interested votes.'}), 400

    uploaded = []
    # Support both unified "files" (auto-detect rounds) AND explicit round slots
    for field_name, explicit_round in (
        ('files', None),
        ('files_buy', 'buy'),
        ('files_watchlist', 'watchlist'),
        ('files_not_interested', 'not_interested'),
    ):
        for f in request.files.getlist(field_name):
            if f and f.filename:
                raw = f.read()
                if raw:
                    uploaded.append((f.filename, raw, explicit_round))

    if not uploaded:
        return jsonify({'error': 'Drop or paste at least one screenshot image.'}), 400

    try:
        batch = start_screenshot_batch_async(
            current_app._get_current_object(), p.id, current_user.id, uploaded
        )
    except Exception as exc:
        return jsonify({'error': str(exc)}), 400

    return jsonify({
        'batch_id': batch.id,
        'status': batch.status,
        'summary': batch.summary,
        'error_message': batch.error_message,
        'counts': decision_counts(p.id),
    }), 202 if batch.status == 'processing' else 200


@voting_bp.get('/batches/<int:batch_id>')
def batch_status(batch_id):
    if not can_administer():
        abort(403)
    batch = db.get_or_404(VotingCaptureBatch, batch_id)
    payload = {
        'batch_id': batch.id,
        'recommendation_id': batch.recommendation_id,
        'status': batch.status,
        'summary': batch.summary or {},
        'error_message': batch.error_message,
        'counts': decision_counts(batch.recommendation_id),
    }
    if batch.status == 'completed':
        payload['breakdown'] = proposal_voter_breakdown(batch.recommendation_id)
    return jsonify(payload)


# --- Unassigned Voter Resolution & Member Roster Sync (Admin-only) ---

@voting_bp.post('/unassigned/<int:unassigned_id>/resolve')
def resolve_unassigned(unassigned_id):
    if not can_administer():
        abort(403)
    user_id = request.form.get('user_id', type=int) or (request.get_json(silent=True) or {}).get('user_id')
    if not user_id:
        return jsonify({'error': 'Select a member to assign.'}), 400
    try:
        row = resolve_unassigned_manual(unassigned_id, int(user_id), current_user.id)
    except LookupError:
        abort(404)
    if request.is_json or request.headers.get('X-Requested-With') == 'fetch':
        return jsonify({
            'ok': True,
            'counts': decision_counts(row.recommendation_id),
            'breakdown': proposal_voter_breakdown(row.recommendation_id),
        })
    return redirect(url_for('voting.detail', proposal_id=row.recommendation_id, notice='unassigned_resolved'), code=303)


@voting_bp.post('/unassigned/<int:unassigned_id>/delete')
def delete_unassigned(unassigned_id):
    if not can_administer():
        abort(403)
    row = db.get_or_404(VotingUnassignedVote, unassigned_id)
    pid = row.recommendation_id
    db.session.delete(row)
    db.session.commit()
    if request.is_json or request.headers.get('X-Requested-With') == 'fetch':
        return jsonify({'ok': True, 'counts': decision_counts(pid), 'breakdown': proposal_voter_breakdown(pid)})
    return redirect(url_for('voting.detail', proposal_id=pid), code=303)


@voting_bp.post('/roster/sync')
def sync_roster():
    if not can_administer():
        abort(403)
    if not WithdrawForm().validate_on_submit():
        return outcome('invalid', 400)
    stats = sync_notion_members()
    if request.headers.get('X-Requested-With') == 'fetch':
        return jsonify(stats)
    return outcome('roster_synced')


@voting_bp.get('/api/roster')
def api_roster():
    if not can_administer():
        abort(403)
    return jsonify({'roster': serialize_roster_for_client()})


# --- Extension Token Management & ZIP Downloads ---

@voting_bp.post('/extension/token')
def generate_extension_token():
    if not can_administer():
        abort(403)
    label = (request.form.get('label') or (request.get_json(silent=True) or {}).get('label') or 'Meet extension').strip()
    raw, row = create_extension_token(current_user.id, label=label)
    return jsonify({
        'token': raw,
        'id': row.id,
        'label': row.label,
        'server_url': request.url_root.rstrip('/'),
    })


@voting_bp.post('/extension/token/<int:token_id>/revoke')
def revoke_extension_token(token_id):
    if not can_administer():
        abort(403)
    row = db.get_or_404(VotingExtensionToken, token_id)
    if row.user_id != current_user.id:
        abort(403)
    row.revoked_at = datetime.utcnow()
    db.session.commit()
    if request.headers.get('X-Requested-With') == 'fetch':
        return jsonify({'ok': True})
    return redirect(url_for('voting.index'), code=303)


@voting_bp.get('/extension/download/<browser>')
def download_extension(browser):
    if not can_administer():
        abort(403)
    if browser not in ('chrome', 'firefox'):
        abort(404)
    filename = f'ki-am-meet-voter-{browser}.zip'
    path = os.path.join(current_app.root_path, 'static', 'extensions', filename)
    if not os.path.isfile(path):
        abort(404)
    return send_file(path, as_attachment=True, download_name=filename, mimetype='application/zip')


# --- Method 3: Frictionless Shareable Link (NO LOGIN REQUIRED) ---

@voting_bp.get('/s/<token>')
def share_view(token):
    p = Proposal.query.filter_by(share_token=token).first()
    if p is None:
        abort(404)
    is_open = active(p)
    counts = decision_counts(p.id)
    comments = comments_for([p.id]).get(p.id, [])
    attachments = Attachment.query.filter_by(recommendation_id=p.id).order_by(Attachment.created_at).all()
    current_choice = None
    current_member_name = None
    if current_user.is_authenticated:
        ballot = Ballot.query.filter_by(recommendation_id=p.id, user_id=current_user.id).first()
        current_choice = ballot.effective_choice if ballot else None
        current_member_name = current_user.full_name or current_user.email.split('@')[0]
    roster_public = [
        {'user_id': m['user_id'], 'full_name': m['full_name'], 'masked_email': m['masked_email'],
         'is_retired': m['is_retired']}
        for m in canonical_roster(include_retired=True)
    ]
    return render_template(
        'voting/share.html',
        p=p,
        is_open=is_open,
        counts=counts,
        comments=comments,
        attachments=attachments,
        days_left=days_left(p),
        expires_local=local_time(p.expires_at),
        current_choice=current_choice,
        current_member_name=current_member_name,
        roster_public=roster_public,
        csrf_form=WithdrawForm(),
    )


@voting_bp.get('/s/<token>/state')
def share_state(token):
    p = Proposal.query.filter_by(share_token=token).first()
    if p is None:
        abort(404)
    user_id = request.args.get('user_id', type=int)
    my_choice = None
    if current_user.is_authenticated:
        b = Ballot.query.filter_by(recommendation_id=p.id, user_id=current_user.id).first()
        my_choice = b.effective_choice if b else None
    elif user_id:
        b = Ballot.query.filter_by(recommendation_id=p.id, user_id=user_id).first()
        my_choice = b.effective_choice if b else None
    comments = [
        {
            'author': (c.author.full_name or c.author.email.split('@')[0]) if c.author else 'Member',
            'body': c.body,
            'created_local': local_time(c.created_at),
        }
        for c in comments_for([p.id]).get(p.id, [])
    ]
    return jsonify({
        'is_open': active(p),
        'counts': decision_counts(p.id),
        'my_choice': my_choice,
        'comments': comments,
    })


@voting_bp.post('/s/<token>/vote')
def share_vote(token):
    """Frictionless vote + optional comment via shareable link (logged-in OR guest with name/email)."""
    p = Proposal.query.filter_by(share_token=token).first()
    if p is None:
        abort(404)
    if not active(p):
        return jsonify({'status': 'closed', 'error': 'This vote is closed.'}), 409

    data = request.get_json(silent=True) or request.form
    choice = (data.get('choice') or '').strip().lower()
    comment_body = ' '.join((data.get('comment') or '').split())[:1000]
    identity = (data.get('identity') or '').strip()
    selected_user_id = data.get('selected_user_id')
    confirm_guest = str(data.get('confirm_guest') or '').lower() in ('1', 'true', 'yes')

    if choice and choice not in EXPLICIT_CHOICES:
        return jsonify({'status': 'error', 'error': 'Choose Buy, Watchlist, or Not interested.'}), 400
    if not choice and not comment_body:
        return jsonify({'status': 'error', 'error': 'Select a vote or write a comment.'}), 400

    # 1. Logged-in user: instant vote & comment
    if current_user.is_authenticated and current_user.is_active:
        if choice:
            record_member_choice(p, current_user.id, choice, source='share_link', actor_id=current_user.id)
        if comment_body:
            db.session.add(Comment(recommendation_id=p.id, author_id=current_user.id, body=comment_body))
        db.session.commit()
        auto_resolve_unassigned_votes(current_user)
        return jsonify({
            'status': 'saved',
            'user_id': current_user.id,
            'member_name': current_user.full_name or current_user.email.split('@')[0],
            'choice': choice or None,
            'counts': decision_counts(p.id),
        })

    # 2. Not logged in: resolve identity cleanly without ever duplicating people!
    roster = canonical_roster(include_retired=True)
    roster_by_id = {m['user_id']: m for m in roster}

    resolved_uid = None
    if selected_user_id:
        try:
            uid_int = int(selected_user_id)
        except (TypeError, ValueError):
            uid_int = None
        if uid_int and uid_int in roster_by_id:
            resolved_uid = uid_int

    if resolved_uid is None:
        if not identity:
            return jsonify({'status': 'need_identity', 'error': 'Enter your name or KI email.'}), 400
        match = match_member(identity, identity if '@' in identity else '', roster=roster)
        if match['status'] == 'matched' and match['user_id']:
            resolved_uid = match['user_id']
        elif match['status'] == 'ambiguous' and not confirm_guest:
            return jsonify({
                'status': 'clarify',
                'message': 'Multiple KI members match that name — please pick yourself below.',
                'candidates': match['candidates'],
            }), 200
        elif not confirm_guest:
            return jsonify({
                'status': 'clarify',
                'message': 'We could not match that name automatically. Pick yourself from the list or submit as unassigned.',
                'candidates': match['candidates'],
                'allow_guest': True,
            }), 200

    if resolved_uid is not None:
        member = roster_by_id[resolved_uid]
        if choice:
            record_member_choice(
                p, resolved_uid, choice,
                source='share_link', raw_identity=identity or member['full_name'],
                actor_id=resolved_uid,
            )
        if comment_body:
            db.session.add(Comment(recommendation_id=p.id, author_id=resolved_uid, body=comment_body))
        # Save alias if they typed a personal email or Meet nickname and confirmed themselves
        if identity:
            email = normalize_email(identity)
            if email:
                upsert_alias(resolved_uid, 'email', email, verified=False, confidence=0.9, source='share_link')
            else:
                cleaned = clean_meet_name(identity)
                if cleaned and len(cleaned) >= 3:
                    upsert_alias(resolved_uid, 'display_name', cleaned, verified=False, confidence=0.9, source='share_link')
        db.session.commit()
        user_obj = db.session.get(User, resolved_uid)
        if user_obj:
            auto_resolve_unassigned_votes(user_obj)
        return jsonify({
            'status': 'saved',
            'user_id': resolved_uid,
            'member_name': member['full_name'],
            'choice': choice or None,
            'counts': decision_counts(p.id),
        })

    # 3. Confirmed guest / unrecognized name -> save as VotingUnassignedVote + async AI check (never blocks!)
    email = normalize_email(identity)
    raw_name = clean_meet_name(identity) if not email else identity.split('@')[0]
    u = VotingUnassignedVote(
        recommendation_id=p.id,
        raw_name=raw_name or identity,
        raw_email=email or None,
        choice=choice or 'neutral',
        source='share_link',
        status='pending_ai',
        comment_body=comment_body or None,
    )
    db.session.add(u)
    db.session.commit()
    schedule_ai_identity_resolution(current_app._get_current_object(), [u.id], use_slow=False)
    return jsonify({
        'status': 'saved_unassigned',
        'member_name': raw_name or identity,
        'choice': choice or None,
        'counts': decision_counts(p.id),
    })


# --- Method 1: Chrome & Firefox Google Meet Extension API (Bearer Token Auth, CORS, CSRF-exempt) ---

@voting_bp.route('/api/ext/<path:_any>', methods=['OPTIONS'])
@csrf.exempt
def ext_options(_any):
    return _apply_ext_cors(make_response('', 204))


@voting_bp.get('/api/ext/bootstrap')
@csrf.exempt
def ext_bootstrap():
    """Fast single-roundtrip bootstrap for the Chrome/Firefox Google Meet extension."""
    actor = _extension_actor()
    if actor is None:
        return jsonify({'error': 'Unauthorized. Paste your KI AM extension token in settings.'}), 401

    now = datetime.utcnow()
    active_proposals = (
        Proposal.query.options(joinedload(Proposal.company), joinedload(Proposal.analysis).joinedload(Analysis.company))
        .filter(
            Proposal.withdrawn_at.is_(None),
            Proposal.closed_at.is_(None),
            Proposal.expires_at > now,
            Proposal.voting_format == 'decision',
        )
        .order_by(Proposal.created_at.desc())
        .limit(20)
        .all()
    )
    votes_out = []
    for p in active_proposals:
        ensure_share_token(p)
        votes_out.append({
            'id': p.id,
            'company_name': p.company_name,
            'ticker': p.ticker,
            'meeting_date': p.meeting_date.isoformat() if p.meeting_date else None,
            'expires_local': local_time(p.expires_at),
            'share_url': url_for('voting.share_view', token=p.share_token, _external=True),
            'detail_url': url_for('voting.detail', proposal_id=p.id, _external=True),
            'counts': decision_counts(p.id),
        })
    db.session.commit()

    featured = [
        {**f, 'analysis_date': f['analysis_date'].isoformat()}
        for f in featured_meeting_analyses()
    ]
    past = [
        {
            'analysis_id': r['analysis_id'],
            'company_name': r['company_name'],
            'ticker': r['ticker'],
            'date_label': r['date_label'],
            'status': r['status'],
            'active_proposal_id': r['active_proposal_id'],
        }
        for r in past_analyses_catalog(limit=80)
    ]
    return jsonify({
        'user': {'id': actor.id, 'full_name': actor.full_name, 'email': actor.email},
        'active_votes': votes_out,
        'featured_analyses': featured,
        'past_analyses': past,
        'roster': serialize_roster_for_client(),
    })


@voting_bp.post('/api/ext/start')
@csrf.exempt
def ext_start():
    actor = _extension_actor()
    if actor is None:
        return jsonify({'error': 'Unauthorized'}), 401
    data = request.get_json(silent=True) or {}
    try:
        p, created = _start_decision_vote(
            actor.id,
            analysis_id=data.get('analysis_id'),
            stock_text=data.get('stock'),
            days=data.get('days', 14),
            rationale=data.get('rationale', ''),
        )
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify({
        'created': created,
        'vote': {
            'id': p.id,
            'company_name': p.company_name,
            'ticker': p.ticker,
            'share_url': url_for('voting.share_view', token=p.share_token, _external=True),
            'detail_url': url_for('voting.detail', proposal_id=p.id, _external=True),
            'counts': decision_counts(p.id),
        },
        'breakdown': proposal_voter_breakdown(p.id),
    })


@voting_bp.get('/api/ext/votes/<int:proposal_id>')
@csrf.exempt
def ext_vote_detail(proposal_id):
    actor = _extension_actor()
    if actor is None:
        return jsonify({'error': 'Unauthorized'}), 401
    p = db.get_or_404(Proposal, proposal_id)
    ensure_share_token(p)
    db.session.commit()
    return jsonify({
        'vote': {
            'id': p.id,
            'company_name': p.company_name,
            'ticker': p.ticker,
            'is_active': active(p),
            'share_url': url_for('voting.share_view', token=p.share_token, _external=True),
            'detail_url': url_for('voting.detail', proposal_id=p.id, _external=True),
        },
        'breakdown': proposal_voter_breakdown(p.id),
    })


@voting_bp.post('/api/ext/votes/<int:proposal_id>/capture')
@csrf.exempt
def ext_capture(proposal_id):
    """Receive captured Meet rounds from Chrome/Firefox extension. Fast & non-blocking!"""
    actor = _extension_actor()
    if actor is None:
        return jsonify({'error': 'Unauthorized'}), 401
    p = db.get_or_404(Proposal, proposal_id)
    if p.is_legacy:
        return jsonify({'error': 'Cannot capture Meet rounds on a legacy proposal.'}), 400
    data = request.get_json(silent=True) or {}
    result = apply_meeting_rounds(
        p,
        buy_voters=data.get('buy') or [],
        watchlist_voters=data.get('watchlist') or [],
        not_interested_voters=data.get('not_interested') or [],
        attendees=data.get('attendees') or [],
        source='extension',
        actor_id=actor.id,
        replace_round=data.get('replace_round'),
    )
    # Non-blocking background AI match via verxl-fast for any unrecognized names/emails!
    if result['pending_unassigned_ids']:
        schedule_ai_identity_resolution(
            current_app._get_current_object(), result['pending_unassigned_ids'], use_slow=False
        )
    return jsonify({
        'ok': True,
        'matched': result['matched'],
        'unassigned': result['unassigned'],
        'ai_pending': len(result['pending_unassigned_ids']),
        'overrides': result['overrides'],
        'breakdown': proposal_voter_breakdown(p.id),
    })


@voting_bp.post('/api/ext/votes/<int:proposal_id>/assign')
@csrf.exempt
def ext_assign(proposal_id):
    """Inline during meeting: attach a Meet participant to a KI member (permanent alias) or flag them."""
    actor = _extension_actor()
    if actor is None:
        return jsonify({'error': 'Unauthorized'}), 401
    p = db.get_or_404(Proposal, proposal_id)
    data = request.get_json(silent=True) or {}
    unassigned_id = data.get('unassigned_id')
    user_id = data.get('user_id')
    flagged = bool(data.get('flagged'))
    raw_name = clean_meet_name(data.get('raw_name') or '')
    raw_email = normalize_email(data.get('raw_email') or '')
    choice = data.get('choice')

    if flagged:
        if unassigned_id:
            row = db.get_or_404(VotingUnassignedVote, int(unassigned_id))
            row.status = 'flagged'
            row.ai_reason = (data.get('note') or 'Flagged during meeting')[:240]
            db.session.commit()
        else:
            row = VotingUnassignedVote(
                recommendation_id=p.id,
                raw_name=raw_name or raw_email or 'Flagged participant',
                raw_email=raw_email or None,
                choice=choice if choice in EXPLICIT_CHOICES else 'neutral',
                source='extension',
                status='flagged',
                ai_reason=(data.get('note') or 'Flagged during meeting')[:240],
            )
            db.session.add(row)
            db.session.commit()
        return jsonify({'ok': True, 'breakdown': proposal_voter_breakdown(p.id)})

    if not user_id:
        return jsonify({'error': 'user_id is required'}), 400
    uid = int(user_id)
    if unassigned_id:
        resolve_unassigned_manual(int(unassigned_id), uid, actor.id)
    else:
        if raw_email:
            upsert_alias(uid, 'email', raw_email, verified=True, confidence=1.0, source='extension')
        if raw_name:
            upsert_alias(uid, 'meet_name', raw_name, verified=True, confidence=1.0, source='extension')
        if choice in ('buy', 'watchlist', 'not_interested', 'neutral'):
            record_member_choice(p, uid, choice, source='extension', raw_identity=raw_email or raw_name, actor_id=actor.id)
        db.session.commit()
    return jsonify({
        'ok': True,
        'breakdown': proposal_voter_breakdown(p.id),
        'roster': serialize_roster_for_client(),
    })


# --- Attachments (unchanged) ---

@voting_bp.post('/<int:proposal_id>/attachments')
def attach(proposal_id):
    form = AttachmentForm()
    if not form.validate_on_submit():
        return outcome('attachment_type', 400)
    p = db.get_or_404(Proposal, proposal_id)
    if p.author_id != current_user.id and not can_administer():
        abort(403)
    if not storage.configured():
        return outcome('attachment_unavailable', 503)
    try:
        metadata = storage.validate_upload(form.file.data)
    except ValueError as exc:
        return outcome(str(exc), 400)
    error, status = store_attachment(proposal_id, form.file.data, metadata)
    if error:
        return outcome(error, status)
    return redirect(url_for('voting.detail', proposal_id=proposal_id, notice='attachment_added'), code=303)


def attachment_limits(proposal_id, metadata):
    query = Attachment.query.filter_by(recommendation_id=proposal_id)
    if query.filter_by(sha256=metadata['sha256']).first():
        return 'attachment_duplicate'
    count, total = db.session.query(
        func.count(Attachment.id), func.coalesce(func.sum(Attachment.size_bytes), 0)
    ).filter_by(recommendation_id=proposal_id).one()
    if count >= storage.MAX_FILES or total + metadata['size_bytes'] > storage.MAX_PROPOSAL_BYTES:
        return 'attachment_quota'


def store_attachment(proposal_id, file, metadata):
    error = attachment_limits(proposal_id, metadata)
    if error:
        return error, 409
    db.session.commit()
    key = None
    try:
        key = storage.upload(file, metadata, proposal_id)
        p = locked_proposal(proposal_id)
        error = attachment_limits(proposal_id, metadata)
        if error:
            db.session.rollback()
            storage.delete_uploaded(key)
            key = None
            return error, 409
        row = Attachment(recommendation_id=p.id, uploaded_by=current_user.id, object_key=key,
                         **{name: metadata[name] for name in
                            ('filename', 'content_type', 'size_bytes', 'sha256')})
        db.session.add(row)
        db.session.flush()
        event(p, 'attachment_added', attachment_id=row.id, filename=row.filename,
              size_bytes=row.size_bytes)
        db.session.commit()
    except Exception:
        db.session.rollback()
        if key:
            try:
                storage.delete_uploaded(key)
            except Exception:
                current_app.logger.warning('Could not clean up unattached R2 object')
        current_app.logger.exception('Private recommendation attachment upload failed')
        return 'attachment_failed', 503
    return None, 303


@voting_bp.post('/attachments/<int:attachment_id>/delete')
def attachment_delete(attachment_id):
    form = WithdrawForm()
    if not form.validate_on_submit():
        return outcome('invalid', 400)
    row = db.get_or_404(Attachment, attachment_id)
    p = locked_proposal(row.recommendation_id)
    if row.uploaded_by != current_user.id and not can_edit_proposal(p):
        abort(403)
    key, name = row.object_key, row.filename
    db.session.delete(row)
    event(p, 'attachment_removed', attachment_id=attachment_id, filename=name)
    db.session.commit()
    if storage.configured():
        try:
            storage.delete_uploaded(key)
        except Exception:
            current_app.logger.warning('Could not delete R2 object of a removed attachment')
    if request.form.get('return_to') == 'list':
        list_view = 'index' if active(p) else 'history'
        return redirect(url_for('voting.' + list_view, notice='attachment_removed', _anchor=f'proposal-{p.id}'), code=303)
    return redirect(url_for('voting.detail', proposal_id=p.id, notice='attachment_removed', _anchor='attachments'), code=303)


@voting_bp.get('/attachments/<int:attachment_id>/download')
def attachment_download(attachment_id):
    row = db.get_or_404(Attachment, attachment_id)
    if not storage.configured():
        return outcome('attachment_unavailable', 503)
    try:
        return redirect(storage.download_url(row), code=302)
    except Exception:
        return outcome('attachment_failed', 503)
