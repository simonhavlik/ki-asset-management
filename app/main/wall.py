"""Ideas wall: a small forum for stock ideas.

Members post an idea (title, sentiment, optional ticker, text, files), vote it
up or down once each, and discuss it in a thread. Anyone can read the wall;
voting, posting and opening files need an account.

Files go to the same private R2 bucket as purchase-proposal attachments. HTML
files are never served as part of the app: they are proxied with a CSP
``sandbox`` header, so their scripts run in an opaque origin with no access to
the member's session.
"""
import math
import re
from datetime import datetime

from flask import abort, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from markupsafe import Markup, escape
from sqlalchemy import func

from ..extensions import db
from ..models import Idea, IdeaAttachment, IdeaComment, IdeaVote
from ..security import InputValidator, rate_limit
from ..voting import storage
from .routes import main_bp

PER_PAGE = 20
LIST_COMMENTS = 2
SORTS = ('hot', 'new', 'top')
SENTIMENTS = ('bullish', 'bearish', 'neutral')
MAX_FILES = 10
MAX_IDEA_BYTES = 60 * 1024 * 1024
ACCEPT = ','.join(sorted(storage.WALL_TYPES))
TICKER_RE = re.compile(r'^[A-Z0-9.\-]{1,20}$')
URL_RE = re.compile(r'https?://[^\s<>"\']+')

# Inline frames and their documents get an opaque origin: scripts run, but
# they cannot read the app's cookies, storage or pages.
SANDBOX_CSP = ("sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox allow-modals allow-downloads; "
               "default-src * data: blob: 'unsafe-inline' 'unsafe-eval'; frame-ancestors 'self'")


def can_moderate(idea):
    return current_user.is_authenticated and (current_user.id == idea.author_id or current_user.is_admin)


def display_name(user):
    if not user:
        return 'Unknown'
    return user.full_name or user.email.split('@')[0]


@main_bp.app_template_filter('wall_text')
def wall_text(value):
    """Plain text with clickable links; everything else stays escaped."""
    text = str(escape(value or ''))
    return Markup(URL_RE.sub(
        lambda m: f'<a href="{m.group(0)}" target="_blank" rel="noopener nofollow ugc">{m.group(0)}</a>', text))


@main_bp.app_template_filter('display_name')
def display_name_filter(user):
    return display_name(user)


@main_bp.app_template_filter('file_size')
def file_size(n):
    if n < 1024:
        return f'{n} B'
    if n < 1024 * 1024:
        return f'{n / 1024:.1f} kB'
    return f'{n / 1048576:.1f} MB'


@main_bp.app_template_filter('ago')
def ago(value):
    """Short relative time ('5 min', '3 h', '2 d', then the date)."""
    if not value:
        return ''
    seconds = max(0, (datetime.utcnow() - value).total_seconds())
    if seconds < 60:
        return '<1 min'
    if seconds < 3600:
        return f'{int(seconds // 60)} min'
    if seconds < 86400:
        return f'{int(seconds // 3600)} h'
    if seconds < 86400 * 30:
        return f'{int(seconds // 86400)} d'
    return value.strftime('%d.%m.%Y')


def scores(idea_ids):
    if not idea_ids:
        return {}
    rows = db.session.query(IdeaVote.idea_id, func.sum(IdeaVote.value)).filter(
        IdeaVote.idea_id.in_(idea_ids)).group_by(IdeaVote.idea_id).all()
    return {i: int(s or 0) for i, s in rows}


def counts(model, idea_ids):
    if not idea_ids:
        return {}
    rows = db.session.query(model.idea_id, func.count(model.id)).filter(
        model.idea_id.in_(idea_ids)).group_by(model.idea_id).all()
    return dict(rows)


def my_votes(idea_ids):
    if not idea_ids or not current_user.is_authenticated:
        return {}
    rows = db.session.query(IdeaVote.idea_id, IdeaVote.value).filter(
        IdeaVote.idea_id.in_(idea_ids), IdeaVote.user_id == current_user.id).all()
    return dict(rows)


def idea_score(idea):
    total = db.session.query(func.coalesce(func.sum(IdeaVote.value), 0)).filter_by(idea_id=idea.id).scalar()
    return (idea.likes_count or 0) + int(total or 0)


def hot_rank(score, comments, created_at, now):
    """Score with a little weight for discussion, decaying with age."""
    hours = max(0.0, (now - (created_at or now)).total_seconds() / 3600)
    return (score + 0.5 * comments) / math.pow(hours + 2, 1.5)


def build_rows(ideas):
    ids = [i.id for i in ideas]
    s, c, f, mine = scores(ids), counts(IdeaComment, ids), counts(IdeaAttachment, ids), my_votes(ids)
    files, recent = {}, {}
    if ids:
        for a in IdeaAttachment.query.filter(IdeaAttachment.idea_id.in_(ids)).order_by(IdeaAttachment.created_at):
            files.setdefault(a.idea_id, []).append(a)
        # The list shows the newest few comments under each idea, like voting does.
        for cm in IdeaComment.query.filter(IdeaComment.idea_id.in_(ids)).order_by(IdeaComment.created_at):
            recent.setdefault(cm.idea_id, []).append(cm)
    return [dict(idea=i, score=(i.likes_count or 0) + s.get(i.id, 0), comments=c.get(i.id, 0),
                 file_count=f.get(i.id, 0), files=files.get(i.id, []), mine=mine.get(i.id, 0),
                 recent=recent.get(i.id, [])[-LIST_COMMENTS:], author=display_name(i.author)) for i in ideas]


def back(default):
    """Return to the page the form came from, but only within the wall."""
    target = request.form.get('next') or ''
    if target.startswith('/wall') and '//' not in target and '\\' not in target:
        return redirect(target, code=303)
    return redirect(default, code=303)


def wants_json():
    return (request.headers.get('X-Requested-With') == 'XMLHttpRequest'
            or request.accept_mimetypes.best == 'application/json')


def read_idea_form():
    """Validated (title, content, sentiment, ticker) or a flashed error and None."""
    title = request.form.get('title', '').strip()
    content = request.form.get('content', '').strip()
    sentiment = request.form.get('sentiment', 'neutral')
    ticker = request.form.get('ticker', '').strip().upper()
    if not title or not content:
        flash('Title and text are required.', 'danger')
        return None
    for field, value in (('title', title), ('content', content)):
        ok, _, error = InputValidator.validate_length(field, value)
        if not ok:
            flash(error, 'danger')
            return None
    if ticker and not TICKER_RE.match(ticker):
        flash('Invalid ticker format.', 'danger')
        return None
    return title, content, sentiment if sentiment in SENTIMENTS else 'neutral', ticker or None


# ---------------------------------------------------------------- pages

@main_bp.route('/wall')
def wall():
    sort = request.args.get('sort', 'hot')
    sort = sort if sort in SORTS else 'hot'
    sentiment = request.args.get('sentiment', '')
    sentiment = sentiment if sentiment in SENTIMENTS else ''
    q = request.args.get('q', '').strip()[:100]
    page = max(1, request.args.get('page', 1, type=int))

    query = Idea.query
    if sentiment:
        query = query.filter(Idea.sentiment == sentiment)
    if q:
        like = f'%{q}%'
        query = query.filter(db.or_(Idea.title.ilike(like), Idea.content.ilike(like), Idea.ticker.ilike(like)))

    # The club posts a handful of ideas a week, so ranking in Python is cheap
    # and keeps hot/top identical on SQLite and Postgres.
    rows = build_rows(query.order_by(Idea.created_at.desc()).all())
    now = datetime.utcnow()
    if sort == 'top':
        rows.sort(key=lambda r: (r['score'], r['comments'], r['idea'].created_at or now), reverse=True)
    elif sort == 'hot':
        rows.sort(key=lambda r: hot_rank(r['score'], r['comments'], r['idea'].created_at, now), reverse=True)
    total = len(rows)
    pages = max(1, math.ceil(total / PER_PAGE))
    page = min(page, pages)
    rows = rows[(page - 1) * PER_PAGE: page * PER_PAGE]

    return render_template('main/wall.html', rows=rows, sort=sort, sentiment=sentiment, q=q,
                           page=page, pages=pages, total=total,
                           storage_ready=storage.configured(), accept=ACCEPT, max_files=MAX_FILES)


@main_bp.route('/wall/idea/<int:idea_id>')
def wall_idea(idea_id):
    idea = db.get_or_404(Idea, idea_id)
    row = build_rows([idea])[0]
    comments = idea.comments.order_by(IdeaComment.created_at).all()
    return render_template('main/wall_idea.html', row=row, idea=idea, comments=comments,
                           can_moderate=can_moderate(idea), storage_ready=storage.configured(),
                           accept=ACCEPT, max_files=MAX_FILES)


# ---------------------------------------------------------------- ideas

@main_bp.route('/wall/new', methods=['POST'])
@login_required
@rate_limit(limit=10, window=3600)
def new_idea():
    fields = read_idea_form()
    if not fields:
        return redirect(url_for('main.wall'), code=303)
    title, content, sentiment, ticker = fields
    idea = Idea(title=title, content=content, sentiment=sentiment, ticker=ticker,
                author_id=current_user.id, likes_count=0)
    db.session.add(idea)
    db.session.flush()
    db.session.add(IdeaVote(idea_id=idea.id, user_id=current_user.id, value=1))  # forum habit: you back your own post
    db.session.commit()
    failed = store_files(idea, request.files.getlist('files'))
    flash('Your idea is posted.' if not failed else
          'Your idea is posted, but some files were not attached: ' + '; '.join(failed),
          'success' if not failed else 'warning')
    return redirect(url_for('main.wall_idea', idea_id=idea.id), code=303)


@main_bp.route('/wall/idea/<int:idea_id>/edit', methods=['POST'])
@login_required
@rate_limit(limit=20, window=3600)
def edit_idea(idea_id):
    idea = db.get_or_404(Idea, idea_id)
    if not can_moderate(idea):
        abort(403)
    fields = read_idea_form()
    if fields:
        idea.title, idea.content, idea.sentiment, idea.ticker = fields
        idea.updated_at = datetime.utcnow()
        db.session.commit()
        flash('Idea updated.', 'success')
    return redirect(url_for('main.wall_idea', idea_id=idea.id), code=303)


@main_bp.route('/wall/idea/<int:idea_id>/delete', methods=['POST'])
@login_required
def delete_idea(idea_id):
    idea = db.get_or_404(Idea, idea_id)
    if not can_moderate(idea):
        abort(403)
    keys = [a.object_key for a in idea.attachments]
    IdeaComment.query.filter_by(idea_id=idea.id).delete()
    IdeaVote.query.filter_by(idea_id=idea.id).delete()
    IdeaAttachment.query.filter_by(idea_id=idea.id).delete()
    db.session.delete(idea)
    db.session.commit()
    remove_objects(keys)
    flash('Idea deleted.', 'success')
    return redirect(url_for('main.wall'), code=303)


# ---------------------------------------------------------------- votes

@main_bp.route('/wall/idea/<int:idea_id>/vote', methods=['POST'])
@login_required
@rate_limit(limit=120, window=3600)
def vote_idea(idea_id):
    idea = db.get_or_404(Idea, idea_id)
    wanted = {'up': 1, 'down': -1}.get(request.form.get('value'))
    if wanted is None:
        abort(400)
    vote = IdeaVote.query.filter_by(idea_id=idea.id, user_id=current_user.id).first()
    if vote and vote.value == wanted:
        db.session.delete(vote)          # clicking your vote again takes it back
        mine = 0
    elif vote:
        vote.value = wanted
        mine = wanted
    else:
        db.session.add(IdeaVote(idea_id=idea.id, user_id=current_user.id, value=wanted))
        mine = wanted
    try:
        db.session.commit()
    except Exception:
        # Two quick clicks can race on the unique (idea, user) pair.
        db.session.rollback()
        current_app.logger.info('Concurrent wall vote ignored')
        mine = my_votes([idea.id]).get(idea.id, 0)
    if wants_json():
        return jsonify(success=True, score=idea_score(idea), mine=mine)
    return back(url_for('main.wall', _anchor=f'idea-{idea.id}'))


@main_bp.route('/wall/idea/<int:idea_id>/like', methods=['POST'])
@login_required
def like_idea(idea_id):
    """Old thumbs-up endpoint, kept for open tabs: an upvote."""
    idea = db.get_or_404(Idea, idea_id)
    if not IdeaVote.query.filter_by(idea_id=idea.id, user_id=current_user.id).first():
        db.session.add(IdeaVote(idea_id=idea.id, user_id=current_user.id, value=1))
        db.session.commit()
    if wants_json():
        return jsonify(success=True, likes=idea_score(idea), score=idea_score(idea), mine=1)
    return redirect(url_for('main.wall', _anchor=f'idea-{idea.id}'), code=303)


# ---------------------------------------------------------------- comments

@main_bp.route('/wall/idea/<int:idea_id>/comment', methods=['POST'])
@login_required
@rate_limit(limit=40, window=3600)
def add_comment(idea_id):
    idea = db.get_or_404(Idea, idea_id)
    content = request.form.get('content', '').strip()
    ok, content, error = InputValidator.validate_length('comment', content)
    if not content or not ok:
        if wants_json():
            return jsonify(success=False, error=error or 'empty'), 400
        flash(error or 'A comment cannot be empty.', 'danger')
    else:
        comment = IdeaComment(idea_id=idea.id, author_id=current_user.id, content=content)
        db.session.add(comment)
        db.session.commit()
        if wants_json():
            html = render_template('main/_wall_comment.html', c=comment, op_id=idea.author_id,
                                   compact=request.form.get('compact') == '1', next=request.form.get('next', ''))
            return jsonify(success=True, html=html, count=idea.comments.count())
        return back(url_for('main.wall_idea', idea_id=idea.id, _anchor=f'comment-{comment.id}'))
    return back(url_for('main.wall_idea', idea_id=idea.id, _anchor='comments'))


@main_bp.route('/wall/comment/<int:comment_id>/delete', methods=['POST'])
@login_required
def delete_comment(comment_id):
    comment = db.get_or_404(IdeaComment, comment_id)
    if comment.author_id != current_user.id and not current_user.is_admin:
        abort(403)
    idea_id = comment.idea_id
    db.session.delete(comment)
    db.session.commit()
    return back(url_for('main.wall_idea', idea_id=idea_id, _anchor='comments'))


# ---------------------------------------------------------------- files

FILE_ERRORS = {
    'attachment_type': 'file type not allowed',
    'attachment_size': 'larger than 20 MB',
    'attachment_duplicate': 'already attached',
    'attachment_quota': f'over {MAX_FILES} files or 60 MB for one idea',
    'attachment_failed': 'upload failed, try again',
    'attachment_unavailable': 'file storage is not available',
}


def store_files(idea, files):
    """Attach each non-empty upload; returns 'name: reason' for the ones refused."""
    failed = []
    files = [f for f in files if f and f.filename]
    if files and not storage.configured():
        return [f'{f.filename}: {FILE_ERRORS["attachment_unavailable"]}' for f in files]
    for f in files:
        key = None
        try:
            meta = storage.validate_upload(f, storage.WALL_TYPES)
            n, total = db.session.query(func.count(IdeaAttachment.id),
                                        func.coalesce(func.sum(IdeaAttachment.size_bytes), 0)).filter_by(
                idea_id=idea.id).one()
            if IdeaAttachment.query.filter_by(idea_id=idea.id, sha256=meta['sha256']).first():
                raise ValueError('attachment_duplicate')
            if n >= MAX_FILES or total + meta['size_bytes'] > MAX_IDEA_BYTES:
                raise ValueError('attachment_quota')
            db.session.commit()   # don't hold a transaction open during the R2 upload
            key = storage.upload(f, meta, idea.id, folder='ideas')
            db.session.add(IdeaAttachment(idea_id=idea.id, uploaded_by=current_user.id, object_key=key,
                                          **{k: meta[k] for k in ('filename', 'content_type', 'size_bytes', 'sha256')}))
            db.session.commit()
        except ValueError as exc:
            db.session.rollback()
            failed.append(f'{f.filename}: {FILE_ERRORS.get(str(exc), str(exc))}')
        except Exception:
            db.session.rollback()
            current_app.logger.exception('Wall attachment upload failed')
            if key:
                remove_objects([key])
            failed.append(f'{f.filename}: {FILE_ERRORS["attachment_failed"]}')
    return failed


def remove_objects(keys):
    if not keys or not storage.configured():
        return
    for key in keys:
        try:
            storage.delete_uploaded(key)
        except Exception:
            current_app.logger.warning('Could not delete R2 object of a wall attachment')


@main_bp.route('/wall/idea/<int:idea_id>/attachments', methods=['POST'])
@login_required
@rate_limit(limit=30, window=3600)
def add_attachments(idea_id):
    idea = db.get_or_404(Idea, idea_id)
    if not can_moderate(idea):
        abort(403)
    files = [f for f in request.files.getlist('files') if f and f.filename]
    if not files:
        flash('Choose at least one file.', 'warning')
    else:
        failed = store_files(idea, files)
        if failed:
            flash('Not attached: ' + '; '.join(failed), 'warning')
        else:
            flash('Files attached.', 'success')
    return redirect(url_for('main.wall_idea', idea_id=idea.id, _anchor='files'), code=303)


@main_bp.route('/wall/attachments/<int:attachment_id>/delete', methods=['POST'])
@login_required
def delete_attachment(attachment_id):
    row = db.get_or_404(IdeaAttachment, attachment_id)
    if row.uploaded_by != current_user.id and not can_moderate(row.idea):
        abort(403)
    idea_id, key = row.idea_id, row.object_key
    db.session.delete(row)
    db.session.commit()
    remove_objects([key])
    flash('File removed.', 'success')
    return redirect(url_for('main.wall_idea', idea_id=idea_id, _anchor='files'), code=303)


@main_bp.route('/wall/attachments/<int:attachment_id>/download')
@login_required
def download_attachment(attachment_id):
    row = db.get_or_404(IdeaAttachment, attachment_id)
    if not storage.configured():
        abort(503)
    return redirect(storage.download_url(row), code=302)


@main_bp.route('/wall/attachments/<int:attachment_id>/view')
@login_required
def view_attachment(attachment_id):
    """Open a file in the browser: HTML and text sandboxed, images and PDFs from R2."""
    row = db.get_or_404(IdeaAttachment, attachment_id)
    if not storage.configured():
        abort(503)
    textual = row.is_html or row.content_type.startswith(('text/', 'application/json'))
    if not textual:
        return redirect(storage.download_url(row, inline=True), code=302)
    body = storage.read(row.object_key)
    response = current_app.response_class(
        body, mimetype='text/html' if row.is_html else 'text/plain')
    response.charset = 'utf-8'
    response.headers['Content-Security-Policy'] = SANDBOX_CSP
    response.headers['Cache-Control'] = 'private, max-age=300'
    response.headers['X-Robots-Tag'] = 'noindex'
    return response
