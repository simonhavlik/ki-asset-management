"""Ideas wall: per-member up/down votes, threads and private file attachments."""
import io
from uuid import uuid4

import pytest
from flask import g

from app import create_app
from app.extensions import db
from app.models import Idea, IdeaAttachment, IdeaComment, IdeaVote, User
from app.voting import storage


class FakeBucket:
    def __init__(self):
        self.objects = {}

    def upload(self, file, metadata, owner_id, folder='purchase-recommendations'):
        key = f'{folder}/{owner_id}/{uuid4().hex}{metadata["extension"]}'
        file.stream.seek(0)
        self.objects[key] = file.stream.read()
        return key

    def delete(self, key):
        self.objects.pop(key, None)

    def read(self, key, limit=0):
        return self.objects[key]


@pytest.fixture()
def wall_case(monkeypatch):
    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)

    @app.before_request
    def clear_test_login():
        g.pop('_login_user', None)

    bucket = FakeBucket()
    monkeypatch.setattr(storage, 'configured', lambda: True)
    monkeypatch.setattr(storage, 'upload', bucket.upload)
    monkeypatch.setattr(storage, 'delete_uploaded', bucket.delete)
    monkeypatch.setattr(storage, 'read', bucket.read)
    monkeypatch.setattr(storage, 'download_url',
                        lambda row, inline=False: f'https://r2.example/{row.object_key}?inline={inline}')
    with app.app_context():
        tag = uuid4().hex
        people = [User(email=f'{n}-{tag}@example.com', full_name=n, is_active=True, is_admin=n == 'Admin')
                  for n in ('Author', 'Member', 'Admin')]
        db.session.add_all(people)
        db.session.commit()
        yield app, people, bucket
        ids = [u.id for u in people]
        idea_ids = [i.id for i in Idea.query.filter(Idea.author_id.in_(ids))]
        for model in (IdeaVote, IdeaComment, IdeaAttachment):
            model.query.filter(model.idea_id.in_(idea_ids)).delete(synchronize_session=False)
        Idea.query.filter(Idea.id.in_(idea_ids)).delete(synchronize_session=False)
        User.query.filter(User.id.in_(ids)).delete(synchronize_session=False)
        db.session.commit()


def client_for(app, user=None):
    client = app.test_client()
    if user:
        with client.session_transaction() as s:
            s['_user_id'] = str(user.id)
            s['_fresh'] = True
    g.pop('_login_user', None)
    return client


def post_idea(client, title='Buy ACME', files=()):
    data = dict(title=title, content='Cheap, growing.\nhttps://example.com/report', sentiment='bullish', ticker='acme')
    if files:
        data['files'] = list(files)
    r = client.post('/wall/new', data=data, content_type='multipart/form-data')
    assert r.status_code == 303, r.get_data(as_text=True)
    return Idea.query.filter_by(title=title).order_by(Idea.id.desc()).first()


def vote(client, idea, value):
    r = client.post(f'/wall/idea/{idea.id}/vote', data=dict(value=value),
                    headers={'X-Requested-With': 'XMLHttpRequest'})
    assert r.status_code == 200, r.get_data(as_text=True)
    return r.get_json()


def test_scores_show_and_each_member_votes_once(wall_case):
    app, (author, member, _), _ = wall_case
    idea = post_idea(client_for(app, author))
    assert idea.ticker == 'ACME'

    # Posting backs your own idea, like any forum.
    html = client_for(app).get('/wall').get_data(as_text=True)
    assert f'id="idea-{idea.id}"' in html
    assert '<strong class="wf-score">1</strong>' in html

    c = client_for(app, member)
    assert vote(c, idea, 'up') == dict(success=True, score=2, mine=1)
    assert vote(c, idea, 'up') == dict(success=True, score=1, mine=0)      # second click takes it back
    assert vote(c, idea, 'down') == dict(success=True, score=0, mine=-1)
    assert vote(c, idea, 'up') == dict(success=True, score=2, mine=1)      # switching sides
    assert IdeaVote.query.filter_by(idea_id=idea.id).count() == 2

    html = client_for(app, member).get('/wall').get_data(as_text=True)
    assert 'class="wf-up is-on"' in html and 'data-score aria-live="polite">2<' in html


def test_old_anonymous_likes_stay_as_a_baseline(wall_case):
    app, (author, member, _), _ = wall_case
    idea = Idea(title='Legacy', content='x', author_id=author.id, likes_count=7)
    db.session.add(idea)
    db.session.commit()
    assert vote(client_for(app, member), idea, 'down')['score'] == 6
    # The old thumbs-up endpoint is an upvote now, and only once.
    c = client_for(app, author)
    for _ in range(3):
        c.post(f'/wall/idea/{idea.id}/like')
    assert IdeaVote.query.filter_by(idea_id=idea.id, user_id=author.id).one().value == 1


def test_signed_out_can_read_but_not_vote_or_open_files(wall_case):
    app, (author, _, _), _ = wall_case
    page = io.BytesIO(b'<!doctype html><h1>Model</h1>')
    idea = post_idea(client_for(app, author), files=[(page, 'model.html')])
    anon = client_for(app)
    html = anon.get(f'/wall/idea/{idea.id}').get_data(as_text=True)
    assert 'Buy ACME' in html and 'model.html' in html
    assert 'href="https://example.com/report"' in html          # links in the text are clickable
    assert '/auth/login' in html and 'data-vote-form' not in html
    assert anon.post(f'/wall/idea/{idea.id}/vote', data=dict(value='up')).status_code in (302, 401)
    att = IdeaAttachment.query.filter_by(idea_id=idea.id).one()
    assert anon.get(f'/wall/attachments/{att.id}/view').status_code in (302, 401)
    assert IdeaVote.query.filter_by(idea_id=idea.id).count() == 1


def test_html_files_are_sandboxed_and_other_files_go_to_r2(wall_case):
    app, (author, member, _), bucket = wall_case
    files = [(io.BytesIO(b'<script>alert(document.cookie)</script>'), 'chart.html'),
             (io.BytesIO(b'%PDF-1.4 test'), 'memo.pdf'),
             (io.BytesIO(b'MZ\x90\x00'), 'tool.exe')]
    c = client_for(app, author)
    r = c.post('/wall/new', data=dict(title='With files', content='See files', sentiment='neutral', files=files),
               content_type='multipart/form-data', follow_redirects=True)
    assert 'tool.exe: file type not allowed' in r.get_data(as_text=True)
    idea = Idea.query.filter_by(title='With files').one()
    rows = {a.filename: a for a in IdeaAttachment.query.filter_by(idea_id=idea.id)}
    assert set(rows) == {'chart.html', 'memo.pdf'}
    assert all(k.startswith(f'ideas/{idea.id}/') for k in bucket.objects)

    m = client_for(app, member)
    view = m.get(f'/wall/attachments/{rows["chart.html"].id}/view')
    assert view.status_code == 200
    assert view.headers['Content-Security-Policy'].startswith('sandbox allow-scripts')
    assert 'allow-same-origin' not in view.headers['Content-Security-Policy']
    assert view.mimetype == 'text/html'
    pdf = m.get(f'/wall/attachments/{rows["memo.pdf"].id}/view')
    assert pdf.status_code == 302 and 'inline=True' in pdf.headers['Location']
    dl = m.get(f'/wall/attachments/{rows["memo.pdf"].id}/download')
    assert 'inline=False' in dl.headers['Location']

    # Only the author or an admin manages files; deleting the idea clears R2 too.
    assert m.post(f'/wall/attachments/{rows["memo.pdf"].id}/delete').status_code == 403
    assert c.post(f'/wall/idea/{idea.id}/delete').status_code == 303
    assert bucket.objects == {}
    assert IdeaAttachment.query.filter_by(idea_id=idea.id).count() == 0


def test_duplicate_file_is_refused(wall_case):
    app, (author, _, _), _ = wall_case
    c = client_for(app, author)
    idea = post_idea(c, files=[(io.BytesIO(b'a,b\n1,2\n'), 'data.csv')])
    r = c.post(f'/wall/idea/{idea.id}/attachments', data=dict(files=[(io.BytesIO(b'a,b\n1,2\n'), 'copy.csv')]),
               content_type='multipart/form-data', follow_redirects=True)
    assert 'already attached' in r.get_data(as_text=True)
    assert IdeaAttachment.query.filter_by(idea_id=idea.id).count() == 1


def test_thread_comments_and_moderation(wall_case):
    app, (author, member, admin), _ = wall_case
    idea = post_idea(client_for(app, author))
    m = client_for(app, member)
    r = m.post(f'/wall/idea/{idea.id}/comment', data=dict(content='Valuation looks stretched'))
    comment = IdeaComment.query.filter_by(idea_id=idea.id).one()
    assert r.headers['Location'].endswith(f'#comment-{comment.id}')
    assert 'Valuation looks stretched' in client_for(app).get(f'/wall/idea/{idea.id}').get_data(as_text=True)

    assert m.post(f'/wall/idea/{idea.id}/edit', data=dict(title='x', content='y')).status_code == 403
    assert client_for(app, author).post(f'/wall/comment/{comment.id}/delete').status_code == 403
    assert client_for(app, admin).post(f'/wall/comment/{comment.id}/delete').status_code == 303
    assert IdeaComment.query.filter_by(idea_id=idea.id).count() == 0


def test_sorting_filters_and_search(wall_case):
    app, (author, member, admin), _ = wall_case
    c = client_for(app, author)
    a = post_idea(c, title='Alpha idea')
    b = post_idea(c, title='Beta idea')
    for user in (member, admin):
        vote(client_for(app, user), a, 'up')
    top = client_for(app).get('/wall?sort=top').get_data(as_text=True)
    assert top.index('Alpha idea') < top.index('Beta idea')
    new = client_for(app).get('/wall?sort=new').get_data(as_text=True)
    assert new.index('Beta idea') < new.index('Alpha idea')
    found = client_for(app).get('/wall?q=beta').get_data(as_text=True)
    assert 'Beta idea' in found and 'Alpha idea' not in found
    assert 'Alpha idea' not in client_for(app).get('/wall?sentiment=bearish').get_data(as_text=True)


def test_comment_from_the_list_without_opening_the_idea(wall_case):
    app, (author, member, _), _ = wall_case
    idea = post_idea(client_for(app, author))
    m = client_for(app, member)
    for n in range(3):
        r = m.post(f'/wall/idea/{idea.id}/comment', data=dict(content=f'Point {n}', compact='1', next='/wall'),
                   headers={'X-Requested-With': 'XMLHttpRequest'})
        assert r.status_code == 200
    json = r.get_json()
    assert json['count'] == 3 and 'Point 2' in json['html'] and 'is-compact' in json['html']

    # The list shows the two newest comments, a link to the rest and a reply box.
    html = m.get('/wall').get_data(as_text=True)
    assert 'Point 1' in html and 'Point 2' in html and 'Point 0' not in html
    assert 'All comments</span> (3)' in html and 'data-comment-form' in html
    # Signed out, the comments show but there is no box.
    anon = client_for(app).get('/wall').get_data(as_text=True)
    assert 'Point 2' in anon and 'data-comment-form' not in anon

    # A plain form post (no script) returns to the list.
    r = m.post(f'/wall/idea/{idea.id}/comment', data=dict(content='No JS', next=f'/wall#idea-{idea.id}'))
    assert r.status_code == 303 and r.headers['Location'].endswith(f'/wall#idea-{idea.id}')
    bad = m.post(f'/wall/idea/{idea.id}/comment', data=dict(content=''), headers={'X-Requested-With': 'XMLHttpRequest'})
    assert bad.status_code == 400
