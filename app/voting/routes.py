from datetime import datetime, timedelta
from flask import Blueprint, abort, current_app, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required
from sqlalchemy import func
from sqlalchemy.orm import joinedload
from ..extensions import db
from ..models import (Analysis, SystemSettings, PurchaseRecommendation as Proposal,
                      PurchaseRecommendationVote as Ballot, PurchaseRecommendationEvent as Event,
                      PurchaseRecommendationAttachment as Attachment,
                      PurchaseRecommendationComment as Comment)
from .forms import (AttachmentForm, BallotForm, CommentForm, EditRecommendationForm, EligibilityForm,
                    ExtendForm, OpportunityForm, RecommendationForm, SuggestForm, WithdrawForm)
from . import storage
from .service import (active, analyst_authors, analyst_vote_counts, board_counts, comments_for, days_left,
                      eligibility_mode, eligible_analyses, local_time, opportunity_companies,
                      opportunity_reason, opportunity_target, proposal_rows, resolve_suggestion,
                      screener_rows, suggestion_choices, SCREEN_METRICS)

HOT_COOLDOWN = timedelta(hours=1)

voting_bp = Blueprint('voting', __name__)


@voting_bp.app_context_processor
def voting_entry_point():
    def active_proposal_count():
        return Proposal.query.filter(Proposal.withdrawn_at.is_(None), Proposal.expires_at > datetime.utcnow()).count()
    return dict(active_proposal_count=active_proposal_count, local_time=local_time,
                hot_ready_at=hot_ready_at)


def hot_ready_at(proposal, now=None):
    """None when a hot-stock email can go out now, else the earliest time it can."""
    if proposal.hot_sent_at is None:
        return None
    ready = proposal.hot_sent_at + HOT_COOLDOWN
    return ready if ready > (now or datetime.utcnow()) else None


@voting_bp.before_request
def require_member():
    # The emailed unsubscribe link works without signing in.
    if request.endpoint == 'voting.unsubscribe':
        return None
    if not current_user.is_authenticated:
        from ..extensions import login_manager
        return login_manager.unauthorized()
    if not current_user.is_active:
        abort(403)


@voting_bp.after_request
def live_responses(response):
    response.headers['Cache-Control'] = 'no-store'
    return response


def event(proposal, kind, **details):
    db.session.add(Event(recommendation_id=proposal.id, actor_id=current_user.id, kind=kind, details=details))


def outcome(key, status=303, history=False):
    if status != 303:
        return render_template('voting/error.html', message_key='voting.'+key), status
    return redirect(url_for('voting.history' if history else 'voting.index', notice=key), code=303)


def locked_proposal(proposal_id):
    # Serializes duplicate votes, expiry checks and concurrent author extensions.
    row = db.session.query(Proposal).filter_by(id=proposal_id).with_for_update().first()
    if row is None:
        abort(404)
    return row


def can_administer():
    return current_user.is_admin and not session.get('admin_view_as_user')


def can_edit_proposal(proposal):
    return proposal.author_id == current_user.id or can_administer()


def page_context(history=False):
    page = max(1, request.args.get('page', 1, type=int))
    rows, total = proposal_rows(current_user.id, history, page)
    mode = eligibility_mode()
    approved = eligible_analyses(mode)
    owned = {a.id for a, yes, no in eligible_analyses(mode, current_user.id)}
    proposable = {a.id for a, _, _ in approved} if can_administer() else owned
    active_companies = {cid for cid, in db.session.query(Proposal.company_id).filter(
        Proposal.author_id == current_user.id, Proposal.withdrawn_at.is_(None), Proposal.expires_at > datetime.utcnow()).all()}
    active_owned = {a.id for a, yes, no in approved if a.company_id in active_companies}
    return dict(rows=rows, total=total, page=page, has_more=page*25<total, history=history,
                mode=mode, approved=approved, owned=owned, active_owned=active_owned,
                proposable=proposable, can_administer=can_administer(),
                can_propose=bool(proposable-active_owned),
                csrf_form=WithdrawForm(), create_form=RecommendationForm(),
                opportunity_form=OpportunityForm(), opportunity_names=opportunity_companies(),
                suggest_form=SuggestForm(), suggest_choices=suggestion_choices(),
                screen_rows=screener_rows() if not history else [], screen_metrics=SCREEN_METRICS,
                notice=request.args.get('notice') if request.args.get('notice') in NOTICES else None)


NOTICES = ('created', 'voted', 'removed', 'extended', 'renewed', 'withdrawn', 'deleted', 'attachment_removed',
           'settings_saved', 'hot_sent', 'created_hot', 'renewed_hot', 'hot_wait', 'hot_closed')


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
    return render_template('voting/index.html', approved_view=True, analyst_tallies=tallies,
                           **context)


@voting_bp.get('/live')
def live():
    history = request.args.get('history') == '1'
    page = max(1, request.args.get('page',1,type=int))
    rows, total = proposal_rows(current_user.id, history, page)
    response = jsonify(html=render_template('voting/_proposals.html', rows=rows, history=history, page=page, can_administer=can_administer(), csrf_form=WithdrawForm()), total=total)
    response.headers['Cache-Control'] = 'no-store'
    return response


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
    # Company-level lock also covers two analyses of the same stock.
    from ..models import Company
    company_id = db.session.query(Analysis.company_id).filter_by(id=analysis_id).scalar()
    if company_id is None: return outcome('not_eligible',403)
    db.session.query(Company).filter_by(id=company_id).with_for_update().first()
    mode = eligibility_mode()
    author_filter = None if can_administer() else current_user.id
    match = next(((a, yes, no) for a, yes, no in eligible_analyses(mode, author_filter) if a.id == analysis_id), None)
    if match is None:
        return outcome('not_eligible', 403)
    now = datetime.utcnow()
    previous = Proposal.query.filter_by(company_id=company_id, author_id=current_user.id).with_for_update().first()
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
    p = Proposal(analysis_id=analysis.id, company_id=analysis.company_id, author_id=current_user.id, created_at=now,
                 window_started_at=now,
                 expires_at=now+timedelta(days=days), rationale=(rationale or '').strip(),
                 eligibility_mode=mode, board_yes=yes, board_no=no)
    db.session.add(p); db.session.flush()
    event(p, 'created', days=days, expires_at=p.expires_at.isoformat(), eligibility_mode=mode, board_yes=yes, board_no=no)
    db.session.commit()
    return finish_proposal(p.id, 'created', file, metadata, hot)


def finish_proposal(proposal_id, notice, file, metadata, hot=False):
    if hot and send_hot(locked_proposal(proposal_id)):
        notice += '_hot'
    if metadata is None:
        return outcome(notice)
    error, _ = store_attachment(proposal_id, file, metadata)
    # The recommendation is already saved: retry only the file, never the proposal.
    return redirect(url_for('voting.detail', proposal_id=proposal_id,
                            notice='proposal_attachment_failed' if error else 'attachment_added',
                            _anchor='attachments'), code=303)


def renew_proposal(p, days, mode, yes, no, now, rationale=None, analysis_id=None, kind=None):
    ballots = Ballot.query.filter_by(recommendation_id=p.id).all()
    event(p, 'renewed', previous_start=p.window_started_at.isoformat(),
          previous_expiry=p.expires_at.isoformat(), previous_rationale=p.rationale,
          previous_mode=p.eligibility_mode, previous_analysis_id=p.analysis_id, previous_board_yes=p.board_yes,
          previous_board_no=p.board_no, carried_yes=sum(v.vote for v in ballots),
          carried_no=sum(not v.vote for v in ballots), expires_at=(now+timedelta(days=days)).isoformat(),
          previous_kind=p.kind)
    p.window_started_at=now; p.expires_at=now+timedelta(days=days); p.withdrawn_at=None
    p.eligibility_mode=mode; p.board_yes=yes; p.board_no=no
    if analysis_id is not None: p.analysis_id=analysis_id
    if kind is not None: p.kind=kind
    if rationale and rationale.strip(): p.rationale=rationale.strip()


@voting_bp.post('/opportunity')
def propose_opportunity():
    """Any company, outside the eligibility rule; always labelled as an opportunity."""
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
    from ..models import Company
    company, analysis = opportunity_target(name)
    now = datetime.utcnow()
    rationale = (rationale or '').strip()
    if company is not None:
        db.session.query(Company).filter_by(id=company.id).with_for_update().first()
        previous = Proposal.query.filter_by(company_id=company.id, author_id=current_user.id).with_for_update().first()
    else:
        previous = Proposal.query.filter(Proposal.company_id.is_(None), Proposal.author_id == current_user.id,
                                         func.lower(Proposal.opportunity_name) == name.lower()).with_for_update().first()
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
    p = Proposal(kind='opportunity', analysis_id=analysis.id if analysis else None,
                 company_id=company.id if company else None,
                 opportunity_name=None if company else name, opportunity_ticker=None if company else ticker,
                 author_id=current_user.id, created_at=now, window_started_at=now,
                 expires_at=now+timedelta(days=days), rationale=rationale,
                 eligibility_mode='opportunity', board_yes=yes, board_no=no)
    db.session.add(p); db.session.flush()
    event(p, 'created', days=days, expires_at=p.expires_at.isoformat(), eligibility_mode='opportunity',
          board_yes=yes, board_no=no, opportunity=name)
    db.session.commit()
    return finish_proposal(p.id, 'created', file, metadata, hot)


@voting_bp.post('/suggest')
def suggest():
    """The single composer: a company or ticker, routed to the right kind of proposal.

    An eligible analysis the member may propose becomes a normal proposal; anything
    else (new ticker, someone else's or an unapproved analysis) becomes an opportunity.
    """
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
    from ..models import User
    return User.query.filter(User.is_active.is_(True), User.hot_stock_emails.is_(True),
                             User.password_hash.isnot(None), User.id != sender_id).all()


def send_hot(p):
    """Email all opted-in members about p (row locked by the caller). False during the cooldown."""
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
    """Re-alert everyone about an active proposal, at most once an hour."""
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
    """One click from the email. GET only asks, so link scanners cannot unsubscribe anyone."""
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
        from ..models import ActivityLog
        db.session.add(ActivityLog(user_id=user.id, action='hot_stock_emails',
                                   details='resubscribed' if resubscribe else 'unsubscribed by email link'))
        db.session.commit()
        done = True
    return render_template('voting/unsubscribe.html', user=user, done=done, csrf_form=WithdrawForm())


@voting_bp.post('/<int:proposal_id>/renew')
def renew(proposal_id):
    form=ExtendForm()
    if not form.validate_on_submit(): return outcome('invalid',400)
    p=locked_proposal(proposal_id)
    if p.author_id!=current_user.id: abort(403)
    now=datetime.utcnow()
    if active(p,now): return outcome('duplicate',409)
    if p.is_opportunity:
        yes,no=board_counts(p.analysis_id)
        renew_proposal(p,form.days.data,'opportunity',yes,no,now)
        db.session.commit()
        return outcome('renewed')
    mode=eligibility_mode()
    candidates=eligible_analyses(mode, None if can_administer() else current_user.id)
    match=next(((a,yes,no) for a,yes,no in candidates if a.id==p.analysis_id),None)
    if match is None:
        match=next(((a,yes,no) for a,yes,no in candidates if a.company_id==p.company_id),None)
    if match is None: return outcome('not_eligible',403)
    a,yes,no=match
    renew_proposal(p,form.days.data,mode,yes,no,now,analysis_id=a.id)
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
    row = Ballot.query.filter_by(recommendation_id=p.id,user_id=current_user.id).first()
    previous = row.vote if row else None
    value = None if form.vote.data=='remove' else form.vote.data=='yes'
    if value is None:
        if row: db.session.delete(row)
    elif row:
        row.vote = value; row.updated_at = now
    else:
        db.session.add(Ballot(recommendation_id=p.id,user_id=current_user.id,vote=value,created_at=now,updated_at=now))
    if previous is not value:
        event(p,'ballot',previous=previous,vote=value)
    db.session.commit()
    return outcome('removed' if value is None else 'voted')


def comment_response(proposal, limit):
    """The refreshed thread for scripted requests, a redirect back to it otherwise."""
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
    # The list shows the newest few; the detail page shows everything (0).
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
    if not WithdrawForm().validate_on_submit(): return outcome('invalid', 400)
    row = db.get_or_404(Comment, comment_id)
    if row.author_id != current_user.id and not can_administer(): abort(403)
    p = db.get_or_404(Proposal, row.recommendation_id)
    db.session.delete(row)
    db.session.commit()
    return comment_response(p, comment_limit())


@voting_bp.post('/<int:proposal_id>/extend')
def extend(proposal_id):
    form = ExtendForm()
    if not form.validate_on_submit(): return outcome('invalid',400)
    p = locked_proposal(proposal_id)
    if p.author_id != current_user.id: abort(403)
    now = datetime.utcnow()
    if not active(p,now): return outcome('closed',409)
    until = now+timedelta(days=form.days.data)
    if until <= p.expires_at: return outcome('not_later',400)
    previous = p.expires_at
    p.expires_at = until
    event(p,'extended',previous=previous.isoformat(),expires_at=until.isoformat())
    db.session.commit()
    return outcome('extended')


@voting_bp.post('/<int:proposal_id>/withdraw')
def withdraw(proposal_id):
    form = WithdrawForm()
    if not form.validate_on_submit(): return outcome('invalid',400)
    p = locked_proposal(proposal_id)
    if p.author_id != current_user.id: abort(403)
    if not active(p): return outcome('closed',409)
    p.withdrawn_at = datetime.utcnow()
    event(p,'withdrawn')
    db.session.commit()
    return outcome('withdrawn',history=True)


@voting_bp.post('/<int:proposal_id>/delete')
def delete(proposal_id):
    """Remove a published proposal entirely: the author their own, an administrator any."""
    form = WithdrawForm()
    if not form.validate_on_submit(): return outcome('invalid',400)
    p = locked_proposal(proposal_id)
    if not can_edit_proposal(p): abort(403)
    from ..models import ActivityLog
    was_active = active(p)
    keys = [a.object_key for a in Attachment.query.filter_by(recommendation_id=p.id).all()]
    company = p.company_name
    Attachment.query.filter_by(recommendation_id=p.id).delete(synchronize_session=False)
    Ballot.query.filter_by(recommendation_id=p.id).delete(synchronize_session=False)
    Comment.query.filter_by(recommendation_id=p.id).delete(synchronize_session=False)
    Event.query.filter_by(recommendation_id=p.id).delete(synchronize_session=False)
    db.session.add(ActivityLog(user_id=current_user.id, action='purchase_recommendation_deleted',
                               details=f'#{p.id} {company} (author {p.author_id})'))
    db.session.delete(p)
    db.session.commit()
    # Files go only after the rows are gone, so a failed commit never orphans a visible link.
    for key in keys if storage.configured() else []:
        try:
            storage.delete_uploaded(key)
        except Exception:
            current_app.logger.warning('Could not delete R2 object of a removed recommendation')
    return outcome('deleted', history=not was_active)


@voting_bp.post('/settings')
def settings():
    if not can_administer(): abort(403)
    form = EligibilityForm()
    if not form.validate_on_submit(): return outcome('invalid',400)
    # This single validated setting and its activity record commit together.
    from ..models import ActivityLog
    previous = eligibility_mode()
    row = SystemSettings.query.filter_by(key='purchase_voting_eligibility').first()
    if row is None:
        row = SystemSettings(key='purchase_voting_eligibility',value_type='string');db.session.add(row)
    row.value = form.mode.data
    db.session.add(ActivityLog(user_id=current_user.id,action='purchase_voting_eligibility',details=f'{previous} -> {form.mode.data}'))
    db.session.commit()
    return outcome('settings_saved')


@voting_bp.get('/<int:proposal_id>')
def detail(proposal_id):
    p = db.get_or_404(Proposal,proposal_id)
    rows, _ = proposal_rows(current_user.id, only_id=p.id)
    votes = Ballot.query.filter_by(recommendation_id=p.id).all()
    events = Event.query.options(joinedload(Event.actor)).filter_by(recommendation_id=p.id).order_by(Event.created_at,Event.id).all()
    return render_template('voting/detail.html',p=p,rows=rows,history=not active(p),page=1,
                           notice=request.args.get('notice') if request.args.get('notice') in NOTICES else None,
                           yes=sum(v.vote for v in votes),no=sum(not v.vote for v in votes),
                           events=events,is_active=active(p),days_left=days_left(p),
                           comments=comments_for([p.id]).get(p.id, []),csrf_form=WithdrawForm(),
                           by_analyst=(p.analysis_id,p.author_id) in analyst_authors([p]),
                           opportunity=opportunity_reason(p,(p.analysis_id,p.author_id) in analyst_authors([p])) if p.is_opportunity else None,
                           attachments=Attachment.query.filter_by(recommendation_id=p.id).order_by(Attachment.created_at).all(),
                           attachment_form=AttachmentForm(),storage_ready=storage.configured(),
                           can_administer=can_administer(), can_edit=can_edit_proposal(p),
                           edit_form=EditRecommendationForm(rationale=p.rationale),
                           text_saved=request.args.get('notice')=='text_saved',
                           attachment_notice=request.args.get('notice')=='attachment_added',
                           attachment_removed=request.args.get('notice')=='attachment_removed',
                           attachment_retry=request.args.get('notice')=='proposal_attachment_failed')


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
    return redirect(url_for('voting.detail', proposal_id=proposal_id, notice='text_saved'),
                    code=303)


@voting_bp.post('/<int:proposal_id>/attachments')
def attach(proposal_id):
    form=AttachmentForm()
    if not form.validate_on_submit():return outcome('attachment_type',400)
    p=db.get_or_404(Proposal,proposal_id)
    if p.author_id!=current_user.id and not can_administer():abort(403)
    if not storage.configured():return outcome('attachment_unavailable',503)
    try:metadata=storage.validate_upload(form.file.data)
    except ValueError as exc:return outcome(str(exc),400)
    error, status = store_attachment(proposal_id, form.file.data, metadata)
    if error:
        return outcome(error, status)
    return redirect(url_for('voting.detail',proposal_id=proposal_id,notice='attachment_added'),code=303)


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
    """Store one validated file without holding a database connection during R2 I/O."""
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
    """Remove one file: its uploader, the proposal's author or an administrator."""
    form = WithdrawForm()
    if not form.validate_on_submit(): return outcome('invalid', 400)
    row = db.get_or_404(Attachment, attachment_id)
    p = locked_proposal(row.recommendation_id)
    if row.uploaded_by != current_user.id and not can_edit_proposal(p): abort(403)
    key, name = row.object_key, row.filename
    db.session.delete(row)
    event(p, 'attachment_removed', attachment_id=attachment_id, filename=name)
    db.session.commit()
    # The row is gone first, so a storage hiccup can never leave a visible dead link.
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
    row=db.get_or_404(Attachment,attachment_id)
    if not storage.configured():return outcome('attachment_unavailable',503)
    try:return redirect(storage.download_url(row),code=302)
    except Exception:return outcome('attachment_failed',503)
