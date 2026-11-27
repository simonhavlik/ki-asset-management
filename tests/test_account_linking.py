"""Club accounts and Notion placeholders are paired by the model in both directions."""
import json
from uuid import uuid4

import pytest
from flask import g

from app import create_app
from app.extensions import db
from app.models import ActivityLog, AnalystMapping, User
from app.utils import account_linking


@pytest.fixture()
def linking(monkeypatch):
    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    sent = []
    monkeypatch.setattr('app.auth.routes.send_password_setup_email', lambda user, token, background=True: sent.append(user.email))
    with app.app_context():
        tag = uuid4().hex[:8]
        made = []
        def user(**kw):
            u = User(**kw); db.session.add(u); db.session.flush(); made.append(u); return u
        yield app, tag, user, sent
        ids = [u.id for u in made] + [u.id for u in User.query.filter(User.email.like(f'%{tag}%')).all()]
        AnalystMapping.query.filter(AnalystMapping.user_id.in_(ids)).delete(synchronize_session=False)
        ActivityLog.query.filter(ActivityLog.user_id.in_(ids)).delete(synchronize_session=False)
        from app.models import PasswordResetToken
        PasswordResetToken.query.filter(PasswordResetToken.user_id.in_(ids)).delete(synchronize_session=False)
        User.query.filter(User.id.in_(ids)).delete(synchronize_session=False)
        db.session.commit()


def model_says(monkeypatch, answer, seen=None):
    def complete(messages, **kw):
        if seen is not None:
            seen.append(messages[0]['content'])
        return answer(messages[0]['content']) if callable(answer) else answer
    monkeypatch.setattr('app.utils.llm_provider.complete', complete)


def test_registration_takes_over_placeholder_the_model_confirms(linking, monkeypatch):
    app, tag, user, sent = linking
    placeholder = user(email=f'jan.novak{tag}@klubinvestoru.com', full_name=f'Jan Novák{tag}', is_active=False)
    user(email=f'petr.novak{tag}@klubinvestoru.com', full_name=f'Petr Novák{tag}', is_active=False)
    db.session.commit()
    seen = []
    model_says(monkeypatch, lambda prompt: json.dumps({'match_id': placeholder.id, 'confidence': 0.93, 'reason': 'Honza = Jan'}), seen)
    response = app.test_client().post('/auth/register', data=dict(
        email=f'honza.n{tag}@klubinvestoru.com', full_name=f'Honza Novák{tag}', password='Str0ng!Passw0rd#', confirm_password='Str0ng!Passw0rd#'))
    assert response.status_code == 302
    db.session.expire_all()
    linked = db.session.get(User, placeholder.id)
    assert linked.email == f'honza.n{tag}@klubinvestoru.com' and linked.password_hash and not linked.is_active
    assert User.query.filter_by(email=f'honza.n{tag}@klubinvestoru.com').count() == 1
    assert sent == [linked.email] and 'Petr Novák' in seen[0]
    # The Notion name keeps pointing at the account after its address changed.
    assert AnalystMapping.query.filter_by(analyst_name=f'Jan Novák{tag}').one().user_id == linked.id
    assert ActivityLog.query.filter_by(user_id=linked.id, action='account_linked').count() == 1


def test_registration_without_confident_match_creates_new_account(linking, monkeypatch):
    app, tag, user, sent = linking
    placeholder = user(email=f'jana.svobodova{tag}@klubinvestoru.com', full_name=f'Jana Svobodová{tag}', is_active=False)
    db.session.commit()
    model_says(monkeypatch, json.dumps({'match_id': placeholder.id, 'confidence': 0.4, 'reason': 'unsure'}))
    app.test_client().post('/auth/register', data=dict(
        email=f'jakub.svoboda{tag}@klubinvestoru.com', full_name=f'Jakub Svoboda{tag}', password='Str0ng!Passw0rd#', confirm_password='Str0ng!Passw0rd#'))
    db.session.expire_all()
    assert db.session.get(User, placeholder.id).email == f'jana.svobodova{tag}@klubinvestoru.com'
    assert User.query.filter_by(email=f'jakub.svoboda{tag}@klubinvestoru.com').count() == 1


def test_import_links_new_analyst_name_to_registered_account(linking, monkeypatch):
    from app.utils.csv_import import CsvImporter
    app, tag, user, sent = linking
    member = user(email=f'kuba{tag}@klubinvestoru.com', full_name=f'Kuba Dvořák{tag}', is_active=True, password_hash='x')
    db.session.commit()
    model_says(monkeypatch, json.dumps({'match_id': member.id, 'confidence': 0.9, 'reason': 'Kuba = Jakub'}))
    found = CsvImporter('', 'x.csv')._get_or_create_analyst(f'Jakub Dvořák{tag}')
    db.session.commit()
    assert found.id == member.id
    assert AnalystMapping.query.filter_by(analyst_name=f'Jakub Dvořák{tag}').one().user_id == member.id
    assert User.query.filter(User.email.like(f'jakub.dvorak{tag}%')).count() == 0


def test_import_without_model_links_only_identical_names(linking, monkeypatch):
    from app.utils.csv_import import CsvImporter
    app, tag, user, sent = linking
    member = user(email=f'eva{tag}@klubinvestoru.com', full_name=f'Eva Malá{tag}', is_active=True, password_hash='x')
    user(email=f'evzen{tag}@klubinvestoru.com', full_name=f'Evžen Malý{tag}', is_active=True, password_hash='x')
    db.session.commit()
    model_says(monkeypatch, None)
    importer = CsvImporter('', 'x.csv')
    assert importer._get_or_create_analyst(f'Eva Malá{tag}').id == member.id
    other = importer._get_or_create_analyst(f'Ema Malá{tag}')
    db.session.commit()
    assert other.id != member.id and not other.is_active and other.password_hash is None


def test_shortlist_ignores_unrelated_people():
    a = User(id=1, email='jan.novak@klubinvestoru.com', full_name='Jan Novák')
    b = User(id=2, email='karel.dvorak@klubinvestoru.com', full_name='Karel Dvořák')
    assert account_linking.shortlist('Honza Novák', 'honza@klubinvestoru.com', [a, b]) == [a]
