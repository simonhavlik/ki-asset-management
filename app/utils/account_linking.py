"""Pair club accounts with the analyst placeholders the Notion import creates by name.

The importer derives ``jmeno.prijmeni@klubinvestoru.com`` from each analyst's name.
People register with whatever address the club gave them, so the two often differ
(nicknames, middle names, numbered addresses). Matching runs in both directions:

* registration first: a new club address is compared with the inactive placeholders
  and, on a match, takes over that placeholder (and with it the analyses);
* analysis first: a name the importer cannot place is compared with existing
  accounts before a new placeholder is created.

A heuristic shortlist keeps the prompt small; the active language model (read from
PostgreSQL) makes the call. Without a model only an exact name match links.
"""
import json
import logging
import re
import unicodedata

from sqlalchemy import or_

from ..extensions import db
from ..models import ActivityLog, AnalystMapping, User

logger = logging.getLogger(__name__)
CLUB_DOMAIN = 'klubinvestoru.com'
MIN_CONFIDENCE = 0.8


def tokens(*values):
    """Lower-case, diacritic-free name parts of at least two letters."""
    words = set()
    for value in values:
        text = unicodedata.normalize('NFKD', (value or '').split('@')[0].lower())
        text = ''.join(c for c in text if not unicodedata.combining(c))
        words.update(w for w in re.split(r'[^a-z]+', text) if len(w) >= 2)
    return words


def describe(user):
    return {'id': user.id, 'name': user.full_name or '', 'email': user.email,
            'registered': bool(user.password_hash), 'active': bool(user.is_active)}


def shortlist(name, email, pool, limit=5):
    """Candidates sharing at least one meaningful name part, best overlap first."""
    wanted = tokens(name, email)
    scored = []
    for user in pool:
        shared = wanted & tokens(user.full_name, user.email)
        if any(len(w) >= 3 for w in shared):
            scored.append((len(shared), user))
    scored.sort(key=lambda item: (-item[0], item[1].id))
    return [user for _, user in scored[:limit]]


def ask_model(person, candidates):
    """Return (candidate_id or None, reason); None id also when the model is unavailable."""
    from .llm_provider import complete
    prompt = (
        "A Czech investment club links member accounts to analyst records created from names. "
        "Decide whether PERSON is the same human as exactly one CANDIDATE. Consider Czech "
        "diacritics, declension, nicknames (e.g. Honza = Jan, Kuba = Jakub), swapped name order, "
        "middle names and numbered or shortened e-mail addresses. The club issues each member one "
        "address, so an identical full name with a numbered address (jan.novak2) is the same person. "
        "Different first names with the same surname are usually different people. If unsure, "
        "answer null.\n"
        f"PERSON: {json.dumps(person, ensure_ascii=False)}\n"
        f"CANDIDATES: {json.dumps(candidates, ensure_ascii=False)}\n"
        'Reply with JSON only: {"match_id": <candidate id or null>, "confidence": <0..1>, "reason": "<short>"}'
    )
    text = complete([{'role': 'user', 'content': prompt}], max_tokens=200, temperature=0)
    if not text:
        return None, 'model unavailable'
    try:
        answer = json.loads(re.search(r'\{.*\}', text, re.S).group(0))
        match = answer.get('match_id')
        confidence = float(answer.get('confidence') or 0)
    except (AttributeError, ValueError, TypeError):
        return None, 'unreadable model answer'
    ids = {c['id'] for c in candidates}
    if match in ids and confidence >= MIN_CONFIDENCE:
        return match, str(answer.get('reason') or '')[:200]
    return None, str(answer.get('reason') or 'no confident match')[:200]


def decide(name, email, pool):
    """Pick the account in ``pool`` that is the same person, or None."""
    candidates = shortlist(name, email, pool)
    if not candidates:
        return None, 'no candidates'
    person = {'name': name or '', 'email': email or ''}
    match_id, reason = ask_model(person, [describe(u) for u in candidates])
    if match_id is not None:
        return next(u for u in candidates if u.id == match_id), reason
    if reason in ('model unavailable', 'unreadable model answer'):
        # Without a usable model, link only an unambiguous identical full name.
        same = [u for u in candidates if name and tokens(u.full_name) == tokens(name)]
        if len(same) == 1:
            return same[0], 'identical name (model unavailable)'
    return None, reason


def placeholder_pool(exclude_id=None):
    query = User.query.filter(User.password_hash.is_(None), User.is_active.is_(False),
                              User.email.ilike(f'%@{CLUB_DOMAIN}'))
    if exclude_id:
        query = query.filter(User.id != exclude_id)
    return query.all()


def account_pool():
    return User.query.filter(or_(User.password_hash.isnot(None), User.is_active.is_(True))).all()


def remember_name(name, user):
    """Keep the Notion name pointing at ``user`` so later imports skip matching."""
    if not name:
        return
    mapping = AnalystMapping.query.filter_by(analyst_name=name).first()
    if mapping is None:
        db.session.add(AnalystMapping(analyst_name=name, user_id=user.id))
    elif mapping.user_id != user.id:
        mapping.user_id = user.id


def claim_placeholder_for_registration(email, full_name):
    """Registration first: return the placeholder this new address should take over."""
    if not email.lower().endswith('@' + CLUB_DOMAIN):
        return None
    # Deterministic check first: exact email match on an existing Notion/analyst placeholder
    try:
        from .member_roster import auto_resolve_unassigned_votes, upsert_alias
        placeholders = placeholder_pool()
        exact = next((u for u in placeholders if (u.email or '').lower() == email.lower()), None)
        if exact is not None:
            if full_name and (not exact.full_name or len(exact.full_name.split()) < len(full_name.split())):
                exact.full_name = full_name.strip()
            upsert_alias(exact.id, 'email', email, verified=True, confidence=1.0, source='ki_email')
            auto_resolve_unassigned_votes(exact)
            return exact
    except Exception:
        logger.exception('Exact email placeholder check failed during registration')
    try:
        placeholder, reason = decide(full_name, email, placeholder_pool())
    except Exception:
        logger.exception('Account matching failed during registration')
        return None
    if placeholder is None:
        return None
    previous = placeholder.email
    remember_name(placeholder.full_name, placeholder)
    placeholder.email = email
    db.session.add(ActivityLog(user_id=placeholder.id, action='account_linked',
                               details=f'registration {email} took over placeholder {previous}: {reason}'))
    try:
        from .member_roster import auto_resolve_unassigned_votes, upsert_alias
        upsert_alias(placeholder.id, 'email', email, verified=True, confidence=1.0, source='ki_email')
        upsert_alias(placeholder.id, 'email', previous, verified=True, confidence=1.0, source='ki_email')
        auto_resolve_unassigned_votes(placeholder)
    except Exception:
        logger.exception('Could not resolve unassigned votes after registration link')
    logger.info('Registration linked to an existing analyst placeholder')
    return placeholder


def account_for_analyst_name(name):
    """Analysis first: an existing account for a Notion name, or None to create a placeholder."""
    try:
        user, reason = decide(name, '', account_pool())
    except Exception:
        logger.exception('Account matching failed during import')
        return None
    if user is None:
        return None
    remember_name(name, user)
    db.session.add(ActivityLog(user_id=user.id, action='account_linked',
                               details=f'analyst name "{name}" linked to {user.email}: {reason}'))
    return user
