"""Tests for Buy/Watchlist/Not interested voting, Meet extension API, smart screenshots, share links, and deduplication."""
from datetime import date, datetime, timedelta
import io
import json
from uuid import uuid4
import zipfile

import pytest
from flask import g
from PIL import Image

from app import create_app
from app.extensions import db
from app.models import (
    Analysis, Company, MemberAlias, NotionMember, User,
    PurchaseRecommendation as Proposal,
    PurchaseRecommendationComment as Comment,
    PurchaseRecommendationEvent as Event,
    PurchaseRecommendationVote as Ballot,
    VotingCaptureBatch, VotingExtensionToken, VotingUnassignedVote,
    analysis_analysts,
)
from app.utils.member_roster import match_member, merge_duplicate_users, upsert_alias
from app.voting.rounds import apply_meeting_rounds, create_extension_token, decision_counts, resolve_unassigned_manual
from app.voting.screenshots import parse_clock_seconds, parse_filename_timestamp, reconcile_screenshot_rounds


@pytest.fixture()
def v2_case():
    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)

    @app.before_request
    def _clear_user():
        g.pop('_login_user', None)

    with app.app_context():
        tag = uuid4().hex[:8]
        admin = User(email=f'admin-{tag}@klubinvestoru.com', full_name='Admin Tester', is_admin=True, is_active=True)
        jan1 = User(email=f'jan.novak-{tag}@klubinvestoru.com', full_name='Jan Novák', is_active=True)
        jan2 = User(email=f'jan.horak-{tag}@klubinvestoru.com', full_name='Jan Horák', is_active=True)
        alice = User(email=f'alice.novak-{tag}@klubinvestoru.com', full_name='Alice Nováková', is_active=True)
        bob = User(email=f'bob.dvorak-{tag}@klubinvestoru.com', full_name='Bob Dvořák', is_active=True)
        charlie = User(email=f'charlie.svoboda-{tag}@klubinvestoru.com', full_name='Charlie Svoboda', is_active=True)
        eve = User(email=f'eve.mala-{tag}@klubinvestoru.com', full_name='Eve Malá', is_active=True)
        frank = User(email=f'frank.cerny-{tag}@klubinvestoru.com', full_name='Frank Černý', is_active=True)
        grace = User(email=f'grace.bila-{tag}@klubinvestoru.com', full_name='Grace Bílá', is_active=True)
        people = [admin, jan1, jan2, alice, bob, charlie, eve, frank, grace]
        db.session.add_all(people)
        db.session.flush()

        c_today = Company(name=f'DemoCo {tag}', ticker_symbol=f'DC{tag[:3].upper()}')
        c_past = Company(name=f'PastCo {tag}', ticker_symbol=f'PC{tag[:3].upper()}')
        db.session.add_all([c_today, c_past])
        db.session.flush()

        a_today = Analysis(company_id=c_today.id, analysis_date=date.today(), status='To Be Announced')
        a_past = Analysis(company_id=c_past.id, analysis_date=date.today() - timedelta(days=40), status='On Watchlist', comment='9-3-1-0')
        db.session.add_all([a_today, a_past])
        db.session.flush()
        db.session.execute(analysis_analysts.insert().values(analysis_id=a_today.id, user_id=alice.id, role='analyst'))
        db.session.commit()

        yield app, dict(
            admin=admin, jan1=jan1, jan2=jan2, alice=alice, bob=bob,
            charlie=charlie, eve=eve, frank=frank, grace=grace,
            a_today=a_today, a_past=a_past, c_today=c_today, c_past=c_past,
        )

        # Cleanup
        uids = [u.id for u in people]
        aids = [a_today.id, a_past.id]
        cids = [c_today.id, c_past.id]
        pids = [p.id for p in Proposal.query.filter(
            (Proposal.analysis_id.in_(aids)) | (Proposal.company_id.in_(cids)) | (Proposal.author_id.in_(uids))
        ).all()]
        if pids:
            VotingCaptureBatch.query.filter(VotingCaptureBatch.recommendation_id.in_(pids)).delete(synchronize_session=False)
            VotingUnassignedVote.query.filter(VotingUnassignedVote.recommendation_id.in_(pids)).delete(synchronize_session=False)
            Comment.query.filter(Comment.recommendation_id.in_(pids)).delete(synchronize_session=False)
            Event.query.filter(Event.recommendation_id.in_(pids)).delete(synchronize_session=False)
            Ballot.query.filter(Ballot.recommendation_id.in_(pids)).delete(synchronize_session=False)
            Proposal.query.filter(Proposal.id.in_(pids)).delete(synchronize_session=False)
        VotingExtensionToken.query.filter(VotingExtensionToken.user_id.in_(uids)).delete(synchronize_session=False)
        MemberAlias.query.filter(MemberAlias.user_id.in_(uids)).delete(synchronize_session=False)
        NotionMember.query.filter(NotionMember.user_id.in_(uids)).delete(synchronize_session=False)
        db.session.execute(analysis_analysts.delete().where(analysis_analysts.c.analysis_id.in_(aids)))
        Analysis.query.filter(Analysis.id.in_(aids)).delete(synchronize_session=False)
        Company.query.filter(Company.id.in_(cids)).delete(synchronize_session=False)
        User.query.filter(User.id.in_(uids)).delete(synchronize_session=False)
        db.session.commit()


def client_for(app, user=None):
    c = app.test_client()
    if user is not None:
        with c.session_transaction() as s:
            s['_user_id'] = str(user.id)
            s['_fresh'] = True
    g.pop('_login_user', None)
    return c


def _make_png_bytes():
    img = Image.new('RGB', (120, 60), 'white')
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return buf.getvalue()


def test_glowing_start_vote_past_stock_and_close(v2_case):
    app, d = v2_case
    admin_client = client_for(app, d['admin'])
    member_client = client_for(app, d['alice'])

    # Glowing CTA appears for admin with today's scheduled analysis
    html = admin_client.get('/voting/').get_data(as_text=True)
    assert d['c_today'].name in html
    assert 'voting-glow-btn' in html

    # Non-admin cannot start a meeting vote
    assert member_client.post('/voting/start', data={'analysis_id': d['a_today'].id, 'days': 14}).status_code == 403

    # Admin starts vote on today's stock and on a past stock
    r1 = admin_client.post('/voting/start', data={'analysis_id': d['a_today'].id, 'days': 14})
    assert r1.status_code == 303
    p_today = Proposal.query.filter_by(analysis_id=d['a_today'].id).first()
    assert p_today is not None and p_today.voting_format == 'decision' and p_today.share_token

    r2 = admin_client.post('/voting/start', data={'analysis_id': d['a_past'].id, 'days': 14})
    assert r2.status_code == 303
    p_past = Proposal.query.filter_by(analysis_id=d['a_past'].id).first()
    assert p_past is not None

    # Member casts Buy, then switches to Watchlist, then Not interested
    assert member_client.post(f'/voting/{p_today.id}/vote', data={'vote': 'buy'}).status_code == 303
    assert decision_counts(p_today.id)['buy'] == 1
    assert member_client.post(f'/voting/{p_today.id}/vote', data={'vote': 'watchlist'}).status_code == 303
    counts = decision_counts(p_today.id)
    assert counts['buy'] == 0 and counts['watchlist'] == 1

    # Admin closes vote immediately -> moves to History and blocks further votes
    assert admin_client.post(f'/voting/{p_today.id}/close').status_code == 303
    assert member_client.post(f'/voting/{p_today.id}/vote', data={'vote': 'buy'}).status_code == 409
    assert d['c_today'].name in admin_client.get('/voting/history').get_data(as_text=True)


def test_screenshot_timestamp_and_five_shot_clustering(v2_case):
    # Cross-platform timestamp parsing
    assert parse_filename_timestamp('Screenshot 2027-01-04 at 18.42.10.png') == datetime(2027, 1, 4, 18, 42, 10)
    assert parse_filename_timestamp('Snímek obrazovky 2027-01-04 v 18.42.15.png') == datetime(2027, 1, 4, 18, 42, 15)
    assert parse_filename_timestamp('Screenshot_20270104-184300.png') == datetime(2027, 1, 4, 18, 43, 0)
    assert parse_clock_seconds('6:42:15 PM') == 18 * 3600 + 42 * 60 + 15

    # 5 screenshots out of order:
    # 1 & 2 = Buy (Alice lowered early, Bob & Charlie stayed, Eve raised late -> high overlap -> merged into Buy!)
    # 3 = Watchlist (Charlie changed mind + Frank raised -> disjoint from Buy -> Watchlist!)
    # 4 = Not interested (Bob changed mind -> Not interested!)
    # 5 = Pre-vote zero hands with Grace present -> Neutral!
    extracted = [
        {
            'upload_index': 0, 'filename': 'shot4.png', 'explicit_round': None,
            'file_ts': datetime(2027, 1, 4, 18, 44, 0), 'platform_timestamp': '18:44:00',
            'raised_hands': [{'name': 'Bob Dvořák', 'email': ''}],
            'all_participants': [{'name': 'Bob Dvořák', 'email': ''}, {'name': 'Grace Bílá', 'email': ''}],
            'round_hint': None, 'notes': '',
        },
        {
            'upload_index': 1, 'filename': 'shot1.png', 'explicit_round': None,
            'file_ts': datetime(2027, 1, 4, 18, 41, 0), 'platform_timestamp': '18:41:00',
            'raised_hands': [
                {'name': 'Alice Nováková', 'email': ''},
                {'name': 'Bob Dvořák', 'email': ''},
                {'name': 'Charlie Svoboda', 'email': ''},
            ],
            'all_participants': [
                {'name': 'Alice Nováková', 'email': ''},
                {'name': 'Bob Dvořák', 'email': ''},
                {'name': 'Charlie Svoboda', 'email': ''},
                {'name': 'Grace Bílá', 'email': ''},
            ],
            'round_hint': None, 'notes': '',
        },
        {
            'upload_index': 2, 'filename': 'shot2.png', 'explicit_round': None,
            'file_ts': datetime(2027, 1, 4, 18, 41, 8), 'platform_timestamp': '18:41:08',
            'raised_hands': [
                {'name': 'Bob Dvořák', 'email': ''},
                {'name': 'Charlie Svoboda', 'email': ''},
                {'name': 'Eve Malá', 'email': ''},
            ],
            'all_participants': [
                {'name': 'Bob Dvořák', 'email': ''},
                {'name': 'Charlie Svoboda', 'email': ''},
                {'name': 'Eve Malá', 'email': ''},
            ],
            'round_hint': None, 'notes': '',
        },
        {
            'upload_index': 3, 'filename': 'shot3.png', 'explicit_round': None,
            'file_ts': datetime(2027, 1, 4, 18, 42, 30), 'platform_timestamp': '18:42:30',
            'raised_hands': [
                {'name': 'Charlie Svoboda', 'email': ''},
                {'name': 'Frank Černý', 'email': ''},
            ],
            'all_participants': [
                {'name': 'Charlie Svoboda', 'email': ''},
                {'name': 'Frank Černý', 'email': ''},
            ],
            'round_hint': None, 'notes': '',
        },
        {
            'upload_index': 4, 'filename': 'shot0.png', 'explicit_round': None,
            'file_ts': datetime(2027, 1, 4, 18, 40, 0), 'platform_timestamp': '18:40:00',
            'raised_hands': [],
            'all_participants': [{'name': 'Grace Bílá', 'email': ''}],
            'round_hint': None, 'notes': '',
        },
    ]

    reconciled = reconcile_screenshot_rounds(extracted)
    buy_names = {p['name'] for p in reconciled['buy']}
    watch_names = {p['name'] for p in reconciled['watchlist']}
    pass_names = {p['name'] for p in reconciled['not_interested']}
    assert buy_names == {'Alice Nováková', 'Bob Dvořák', 'Charlie Svoboda', 'Eve Malá'}
    assert watch_names == {'Charlie Svoboda', 'Frank Černý'}
    assert pass_names == {'Bob Dvořák'}

    # Apply to a real proposal -> verify overrides (Charlie -> Watchlist, Bob -> Not interested, Grace -> Neutral)!
    app, d = v2_case
    admin_client = client_for(app, d['admin'])
    admin_client.post('/voting/start', data={'analysis_id': d['a_today'].id, 'days': 14})
    p = Proposal.query.filter_by(analysis_id=d['a_today'].id).first()

    res = apply_meeting_rounds(
        p,
        buy_voters=reconciled['buy'],
        watchlist_voters=reconciled['watchlist'],
        not_interested_voters=reconciled['not_interested'],
        attendees=reconciled['attendees'],
        source='screenshot',
        actor_id=d['admin'].id,
    )
    assert res['counts']['buy'] == 2            # Alice, Eve
    assert res['counts']['watchlist'] == 2      # Charlie (overrode Buy), Frank
    assert res['counts']['not_interested'] == 1 # Bob (overrode Buy)
    assert res['counts']['neutral'] == 1        # Grace
    assert len(res['overrides']) == 2


def test_screenshot_upload_endpoint_mocked_visual(v2_case, monkeypatch):
    app, d = v2_case
    admin_client = client_for(app, d['admin'])
    admin_client.post('/voting/start', data={'analysis_id': d['a_today'].id, 'days': 14})
    p = Proposal.query.filter_by(analysis_id=d['a_today'].id).first()

    fake_json = json.dumps({
        'screenshots': [{
            'index': 0,
            'platform_timestamp': '18:45:00',
            'raised_hands': [{'name': 'Honza Novák', 'email': ''}],
            'all_participants': [{'name': 'Honza Novák', 'email': ''}, {'name': 'Alice Nováková', 'email': ''}],
            'round_hint': 'buy',
            'notes': '',
        }]
    })
    monkeypatch.setattr('app.voting.screenshots.complete_visual', lambda *a, **k: fake_json)

    resp = admin_client.post(
        f'/voting/{p.id}/screenshots',
        data={'files': (io.BytesIO(_make_png_bytes()), 'Screenshot 2027-01-04 at 18.45.00.png')},
        content_type='multipart/form-data',
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['status'] == 'completed'
    # Czech nickname "Honza Kremser" auto-matched Jan Kremser -> Buy; Alice -> Neutral!
    assert body['counts']['buy'] == 1
    assert body['counts']['neutral'] == 1


def test_shareable_link_no_login_disambiguation_and_override(v2_case):
    app, d = v2_case
    admin_client = client_for(app, d['admin'])
    admin_client.post('/voting/start', data={'analysis_id': d['a_today'].id, 'days': 14})
    p = Proposal.query.filter_by(analysis_id=d['a_today'].id).first()

    # Logged-out visitor can open /voting/s/<token> directly
    anon = client_for(app)
    page = anon.get(f'/voting/s/{p.share_token}')
    assert page.status_code == 200
    assert d['c_today'].name in page.get_data(as_text=True)

    # Ambiguous first name "Jan" asks to clarify between Jan Kremser & Jan Koukl
    r_amb = anon.post(f'/voting/s/{p.share_token}/vote', json={'choice': 'buy', 'identity': 'Jan'})
    assert r_amb.status_code == 200
    data_amb = r_amb.get_json()
    assert data_amb['status'] == 'clarify'
    cand_ids = {c['user_id'] for c in data_amb['candidates']}
    assert d['jan1'].id in cand_ids and d['jan2'].id in cand_ids

    # Selecting Jan Kremser saves his vote + comment
    r_ok = anon.post(f'/voting/s/{p.share_token}/vote', json={
        'choice': 'buy', 'selected_user_id': d['jan1'].id, 'comment': 'Great moat!'
    })
    assert r_ok.status_code == 200 and r_ok.get_json()['status'] == 'saved'
    assert decision_counts(p.id)['buy'] == 1
    assert Comment.query.filter_by(recommendation_id=p.id, author_id=d['jan1'].id).count() == 1

    # Changing vote later updates the SAME ballot (never double counts!)
    r_upd = anon.post(f'/voting/s/{p.share_token}/vote', json={
        'choice': 'watchlist', 'identity': d['jan1'].email
    })
    assert r_upd.status_code == 200
    counts = decision_counts(p.id)
    assert counts['buy'] == 0 and counts['watchlist'] == 1

    # Unknown guest submits as unassigned -> admin links -> saves permanent verified alias!
    r_guest = anon.post(f'/voting/s/{p.share_token}/vote', json={
        'choice': 'not_interested', 'identity': 'MysteryNick99', 'confirm_guest': True
    })
    assert r_guest.status_code == 200 and r_guest.get_json()['status'] == 'saved_unassigned'
    u = VotingUnassignedVote.query.filter_by(recommendation_id=p.id, raw_name='MysteryNick99').first()
    assert u is not None
    resolve_unassigned_manual(u.id, d['bob'].id, d['admin'].id)
    assert match_member('MysteryNick99')['user_id'] == d['bob'].id
    assert decision_counts(p.id)['not_interested'] == 1


def test_extension_api_recalculate_and_downloads(v2_case):
    app, d = v2_case
    raw_token, _ = create_extension_token(d['admin'].id, 'Test Chrome')
    headers = {'Authorization': f'Bearer {raw_token}', 'Origin': 'chrome-extension://abcdefghijklmnop'}
    client = client_for(app)

    # Bootstrap works with Bearer token + returns CORS header
    r_boot = client.get('/voting/api/ext/bootstrap', headers=headers)
    assert r_boot.status_code == 200
    assert r_boot.headers.get('Access-Control-Allow-Origin') == 'chrome-extension://abcdefghijklmnop'
    assert len(r_boot.get_json()['roster']) >= 5

    # Start vote via extension
    r_start = client.post('/voting/api/ext/start', headers=headers, json={'analysis_id': d['a_today'].id, 'days': 14})
    assert r_start.status_code == 200
    pid = r_start.get_json()['vote']['id']

    # Capture round 1 (Buy: Alice, Bob) + attendees (Alice, Bob, Grace)
    r_cap1 = client.post(f'/voting/api/ext/votes/{pid}/capture', headers=headers, json={
        'buy': [{'name': 'Alice Nováková (You)'}, {'name': 'Bob Dvořák'}],
        'watchlist': [],
        'not_interested': [],
        'attendees': [{'name': 'Alice Nováková (You)'}, {'name': 'Bob Dvořák'}, {'name': 'Grace Bílá'}],
    })
    assert r_cap1.status_code == 200
    assert r_cap1.get_json()['breakdown']['counts']['buy'] == 2
    assert r_cap1.get_json()['breakdown']['counts']['neutral'] == 1

    # Recalculate round 1 (Bob lowered hand -> only Alice left in Buy!)
    r_recalc = client.post(f'/voting/api/ext/votes/{pid}/capture', headers=headers, json={
        'buy': [{'name': 'Alice Nováková'}],
        'watchlist': [],
        'not_interested': [],
        'attendees': [{'name': 'Alice Nováková'}, {'name': 'Bob Dvořák'}, {'name': 'Grace Bílá'}],
        'replace_round': 1,
    })
    assert r_recalc.status_code == 200
    assert r_recalc.get_json()['breakdown']['counts']['buy'] == 1
    assert r_recalc.get_json()['breakdown']['counts']['neutral'] == 2

    # Both Chrome and Firefox ZIPs download cleanly and contain valid manifest.json
    admin_client = client_for(app, d['admin'])
    for browser in ('chrome', 'firefox'):
        dl = admin_client.get(f'/voting/extension/download/{browser}')
        assert dl.status_code == 200
        with zipfile.ZipFile(io.BytesIO(dl.data)) as zf:
            manifest = json.loads(zf.read('manifest.json'))
            assert manifest['manifest_version'] == 3
            assert 'content.js' in zf.namelist()
            if browser == 'firefox':
                assert 'gecko' in manifest['browser_specific_settings']


def test_merge_duplicate_users_preserves_votes_and_aliases(v2_case):
    app, d = v2_case
    tag = uuid4().hex[:6]
    dup = User(email=f'alice.dup-{tag}@klubinvestoru.com', full_name='Alice Novakova', is_active=False)
    db.session.add(dup)
    db.session.commit()

    admin_client = client_for(app, d['admin'])
    admin_client.post('/voting/start', data={'analysis_id': d['a_today'].id, 'days': 14})
    p = Proposal.query.filter_by(analysis_id=d['a_today'].id).first()

    db.session.add(Ballot(recommendation_id=p.id, user_id=dup.id, choice='buy', vote=True, source='extension'))
    db.session.commit()

    merge_duplicate_users(d['alice'], dup, actor_id=d['admin'].id)
    assert db.session.get(User, dup.id) is None
    assert Ballot.query.filter_by(recommendation_id=p.id, user_id=d['alice'].id).first().choice == 'buy'
    assert match_member('', f'alice.dup-{tag}@klubinvestoru.com')['user_id'] == d['alice'].id
