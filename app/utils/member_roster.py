"""Canonical KI AM member roster, read-only Notion member sync, deduplication, and identity resolution.

Notion is strictly read-only: ``sync_notion_members()`` queries the club's
"KI AM členové" database and mirrors membership roles, retired/inactive status,
and verified emails/aliases into PostgreSQL without ever duplicating User rows.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import unicodedata
from datetime import datetime
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Tuple

from flask import current_app
from sqlalchemy import func

from ..extensions import db
from ..models import (
    ActivityLog,
    AnalystMapping,
    BlogPost,
    CsvUpload,
    Idea,
    IdeaAttachment,
    IdeaComment,
    IdeaVote,
    MemberAlias,
    NotionMember,
    PortfolioPurchase,
    PurchaseRecommendation,
    PurchaseRecommendationAttachment,
    PurchaseRecommendationComment,
    PurchaseRecommendationEvent,
    PurchaseRecommendationVote,
    SystemSettings,
    User,
    Vote,
    VotingUnassignedVote,
    analysis_analysts,
)

logger = logging.getLogger(__name__)

DEFAULT_MEMBERS_DATABASE_ID = ''
CLUB_DOMAIN = 'klubinvestoru.com'
AI_AUTO_LINK_CONFIDENCE = 0.85
AI_SUGGEST_CONFIDENCE = 0.50

# Common Czech & international nickname -> canonical given-name forms (diacritic-free).
NICKNAME_MAP = {
    'honza': 'jan', 'jenda': 'jan', 'jano': 'jan', 'johny': 'jan', 'john': 'jan',
    'kuba': 'jakub', 'kubik': 'jakub', 'jakub': 'jakub', 'jacob': 'jakub',
    'ondra': 'ondrej', 'ondrik': 'ondrej', 'ondrej': 'ondrej', 'andrew': 'andrej',
    'tom': 'tomas', 'tomik': 'tomas', 'tomas': 'tomas', 'thomas': 'tomas',
    'misa': 'michal', 'michal': 'michal', 'michael': 'michal',
    'bara': 'barbora', 'barca': 'barbora', 'babs': 'barbora', 'barbora': 'barbora',
    'vojta': 'vojtech', 'vojtik': 'vojtech', 'vojtech': 'vojtech',
    'pepa': 'josef', 'pepik': 'josef', 'josef': 'josef', 'joe': 'josef',
    'fanda': 'frantisek', 'franta': 'frantisek', 'frantisek': 'frantisek',
    'simon': 'simon', 'simi': 'simon',
    'vita': 'vitezslav', 'vitek': 'vitezslav', 'vitezslav': 'vitezslav',
    'jirka': 'jiri', 'jiri': 'jiri', 'george': 'jiri',
    'maty': 'matyas', 'matyas': 'matyas',
    'dan': 'daniel', 'danda': 'daniel', 'daniel': 'daniel',
    'sam': 'samuel', 'samo': 'samuel', 'samuel': 'samuel',
    'julie': 'yuliia', 'yulia': 'yuliia', 'julia': 'yuliia', 'yuliia': 'yuliia',
    'peta': 'petr', 'petr': 'petr', 'peter': 'petr',
    'dav': 'david', 'dave': 'david', 'david': 'david',
    'martas': 'martin', 'martin': 'martin',
    'filda': 'filip', 'filip': 'filip', 'philip': 'filip',
    'luky': 'lukas', 'lukas': 'lukas', 'lucas': 'lukas',
    'tadeas': 'tadeas', 'tady': 'tadeas',
    'matus': 'matus',
    'katka': 'katerina', 'kacka': 'katerina', 'katerina': 'katerina',
    'terka': 'tereza', 'tereza': 'tereza',
    'anicka': 'anna', 'anna': 'anna',
    'klarka': 'klara', 'klara': 'klara',
    'domca': 'dominik', 'dominik': 'dominik',
    'stepa': 'stepan', 'stepan': 'stepan',
    'kaja': 'karel', 'karel': 'karel',
    'vasa': 'vaclav', 'vasek': 'vaclav', 'vaclav': 'vaclav',
    'paja': 'pavel', 'pavel': 'pavel',
    'mara': 'marek', 'marek': 'marek',
    'anastasiia': 'anastasia', 'anastasia': 'anastasia', 'nastya': 'anastasia',
    'amalka': 'amelie', 'amelie': 'amelie',
    'max': 'maxim', 'maxim': 'maxim',
    'ales': 'ales',
    'adam': 'adam',
}

RETIRED_ROLE_MARKERS = ('inactive', 'retired', 'alumni', 'former', 'býval', 'byval')
RETIRED_RESP_MARKERS = ('vyhozen', 'vyřadit', 'vyradit', 'historicky', 'retired', 'alumni', 'neaktiv')

MEET_NOISE_PATTERNS = (
    r'\(\s*you\s*\)',
    r'\(\s*vy\s*\)',
    r'\(\s*your\s+presentation\s*\)',
    r'\(\s*va[sš]e\s+prezentace\s*\)',
    r'\(\s*presentation\s*\)',
    r'\(\s*prezentace\s*\)',
    r'\(\s*presenting\s*\)',
    r'\(\s*prezentuje\s*\)',
    r'\(\s*host\s*\)',
    r'\(\s*guest\s*\)',
    r'\(\s*host\s*-\s*[^)]*\)',
    r'\bmeeting\s+host\b',
    r'\borganiz[aá]tor\s+sch[uů]zky\b',
)
_MEET_NOISE_RE = re.compile('|'.join(MEET_NOISE_PATTERNS), re.IGNORECASE)


def strip_diacritics(text: str) -> str:
    nfkd = unicodedata.normalize('NFKD', text or '')
    return ''.join(c for c in nfkd if not unicodedata.combining(c))


def clean_meet_name(raw: str) -> str:
    """Remove Google Meet suffixes like '(You)', '(Vy)', '(Presentation)' and collapse spaces."""
    if not raw:
        return ''
    cleaned = _MEET_NOISE_RE.sub(' ', str(raw))
    # Strip trailing status lines if multi-line DOM text snuck in
    cleaned = cleaned.splitlines()[0] if '\n' in cleaned else cleaned
    cleaned = re.sub(r'\s+', ' ', cleaned).strip(' ,-–—|·')
    return cleaned


def normalize_name(raw: str) -> str:
    """Diacritic-free lowercase space-joined alphabetic tokens."""
    cleaned = clean_meet_name(raw)
    words = re.findall(r'[a-z]+', strip_diacritics(cleaned).lower())
    return ' '.join(words)


def canonical_tokens(raw: str) -> List[str]:
    """Tokens with Czech/common nicknames mapped to canonical first-name forms."""
    words = re.findall(r'[a-z]+', strip_diacritics(clean_meet_name(raw)).lower())
    return [NICKNAME_MAP.get(w, w) for w in words if len(w) >= 1]


def normalize_email(raw: Optional[str]) -> str:
    if not raw:
        return ''
    val = str(raw).strip().lower()
    return val if '@' in val and '.' in val.split('@', 1)[-1] else ''


def mask_email(email: Optional[str]) -> str:
    """Compact privacy-friendly hint for disambiguation UI (e.g. j***@klubinvestoru.com)."""
    e = normalize_email(email)
    if not e:
        return ''
    local, domain = e.split('@', 1)
    if len(local) <= 2:
        shown = local[:1] + '***'
    else:
        shown = local[:2] + '***' + local[-1:]
    return f'{shown}@{domain}'


def notion_members_database_id() -> str:
    return (
        os.environ.get('NOTION_MEMBERS_DATABASE_ID', '').strip()
        or (SystemSettings.get('notion_members_database_id', '') or '').strip()
        or DEFAULT_MEMBERS_DATABASE_ID
    )


def upsert_alias(
    user_id: int,
    kind: str,
    raw_value: str,
    verified: bool = False,
    confidence: float = 1.0,
    source: str = 'manual',
) -> Optional[MemberAlias]:
    """Create or update a MemberAlias binding without raising on duplicates."""
    raw_clean = (raw_value or '').strip()
    if not raw_clean:
        return None
    norm = normalize_email(raw_clean) if kind == 'email' else normalize_name(raw_clean)
    if not norm or (kind != 'email' and len(norm) < 2):
        return None
    existing = MemberAlias.query.filter_by(kind=kind, normalized_value=norm).first()
    if existing is None:
        alias = MemberAlias(
            kind=kind,
            normalized_value=norm,
            raw_value=raw_clean[:255],
            user_id=user_id,
            verified=verified,
            confidence=confidence,
            source=source,
        )
        db.session.add(alias)
        return alias
    # Never overwrite a verified manual/ki_email alias with an unverified AI guess.
    if existing.verified and not verified and existing.user_id != user_id:
        return existing
    if verified or confidence >= (existing.confidence or 0):
        existing.user_id = user_id
        existing.raw_value = raw_clean[:255]
        existing.verified = existing.verified or verified
        existing.confidence = max(confidence, existing.confidence or 0)
        existing.source = source if verified else existing.source
        existing.updated_at = datetime.utcnow()
    return existing


def _is_retired_member(roles: List[str], responsibilities: List[str]) -> bool:
    r_low = [r.lower() for r in roles]
    resp_low = [r.lower() for r in responsibilities]
    if any(any(m in r for m in RETIRED_ROLE_MARKERS) for r in r_low):
        return True
    if any(any(m in r for m in RETIRED_RESP_MARKERS) for r in resp_low):
        return True
    return False


def _is_test_user(user: User) -> bool:
    email = (user.email or '').lower()
    if email == 'testadmin@example.com':
        return True
    if not current_app.config.get('TESTING') and email.endswith('@example.com'):
        return True
    return False


def _extract_notion_member_row(page: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    props = page.get('properties', {})
    page_id = page.get('id', '')
    code = ''.join(t.get('plain_text', '') for t in props.get('ID', {}).get('title', [])).strip()
    name = ''.join(t.get('plain_text', '') for t in props.get('Name', {}).get('rich_text', [])).strip()
    people = props.get('Person', {}).get('people', [])
    person_name = ''
    email = ''
    for person in people:
        if not person_name and person.get('name'):
            person_name = person['name'].strip()
        p_email = (person.get('person') or {}).get('email')
        if not email and p_email:
            email = normalize_email(p_email)
    # Sometimes Notion stores an email as the Person's name when they didn't set one.
    if person_name and '@' in person_name and not name:
        name = person_name.split('@')[0].replace('.', ' ').title()
    if not name and person_name and '@' not in person_name:
        name = person_name
    roles = [s.get('name', '').strip() for s in props.get('Roles', {}).get('multi_select', []) if s.get('name')]
    responsibilities = [
        s.get('name', '').strip()
        for s in props.get('Responsibility', {}).get('multi_select', [])
        if s.get('name')
    ]
    if not name and not email:
        return None
    retired = _is_retired_member(roles, responsibilities)
    return {
        'notion_page_id': page_id,
        'member_code': code or None,
        'full_name': name or (email.split('@')[0].replace('.', ' ').title() if email else ''),
        'notion_person_name': person_name if person_name and '@' not in person_name else None,
        'email': email or None,
        'roles': roles,
        'responsibilities': responsibilities,
        'is_retired': retired,
        'is_active_member': not retired,
    }


def _find_user_for_notion_row(row: Dict[str, Any], users: List[User]) -> Optional[User]:
    """Match a Notion member row to an existing User without creating duplicates."""
    email = normalize_email(row.get('email'))
    if email:
        for u in users:
            if normalize_email(u.email) == email:
                return u
        alias = MemberAlias.query.filter_by(kind='email', normalized_value=email).first()
        if alias:
            return db.session.get(User, alias.user_id)

    for candidate_name in (row.get('full_name'), row.get('notion_person_name')):
        norm = normalize_name(candidate_name or '')
        if not norm:
            continue
        exact_users = [u for u in users if normalize_name(u.full_name or '') == norm]
        if len(exact_users) == 1:
            return exact_users[0]
        # Order-independent token match (e.g. "Havlík Šimon" vs "Šimon Havlík")
        ctoks = sorted(canonical_tokens(candidate_name or ''))
        if len(ctoks) >= 2:
            tok_users = [u for u in users if sorted(canonical_tokens(u.full_name or '')) == ctoks]
            if len(tok_users) == 1:
                return tok_users[0]
        mapping = AnalystMapping.query.filter(func.lower(AnalystMapping.analyst_name) == (candidate_name or '').lower()).first()
        if mapping:
            return db.session.get(User, mapping.user_id)
        alias = MemberAlias.query.filter(
            MemberAlias.kind.in_(['notion_name', 'display_name', 'meet_name']),
            MemberAlias.normalized_value == norm,
        ).first()
        if alias:
            return db.session.get(User, alias.user_id)
    return None


def sync_notion_members(api_key: Optional[str] = None, database_id: Optional[str] = None) -> Dict[str, Any]:
    """Read-only sync of Notion 'KI AM členové' into notion_members + verified aliases.

    Never writes to Notion. Never duplicates existing User accounts.
    """
    from .notion_helper import NotionAPIError, NotionClient
    from .notion_import import notion_credentials

    default_key, _ = notion_credentials()
    key = api_key or default_key
    db_id = database_id or notion_members_database_id()
    if not key or not db_id:
        return {'success': False, 'error': 'Notion credentials not configured'}

    client = NotionClient(key)
    try:
        pages = client.query_database(db_id)
    except NotionAPIError as exc:
        logger.error('Notion members sync failed: %s', exc)
        return {'success': False, 'error': str(exc)}

    stats = {'success': True, 'total': 0, 'linked': 0, 'created_placeholders': 0, 'aliases': 0, 'resolved_votes': 0}
    users = User.query.order_by(User.id).all()
    now = datetime.utcnow()

    for page in pages:
        row = _extract_notion_member_row(page)
        if not row:
            continue
        stats['total'] += 1

        nm = NotionMember.query.filter_by(notion_page_id=row['notion_page_id']).first()
        if nm is None:
            nm = NotionMember(notion_page_id=row['notion_page_id'])
            db.session.add(nm)
        nm.member_code = row['member_code']
        nm.full_name = row['full_name']
        nm.notion_person_name = row['notion_person_name']
        nm.email = row['email']
        nm.roles = row['roles']
        nm.responsibilities = row['responsibilities']
        nm.is_active_member = row['is_active_member']
        nm.is_retired = row['is_retired']
        nm.synced_at = now

        user = db.session.get(User, nm.user_id) if nm.user_id else None
        if user is None:
            user = _find_user_for_notion_row(row, users)

        if user is None and row['email']:
            # Create a single inactive placeholder User with the real Notion email so
            # every KI AM member in Notion has a canonical user_id for voting.
            user = User(
                email=row['email'],
                full_name=row['full_name'],
                is_active=False,
                is_admin=False,
                password_hash=None,
            )
            db.session.add(user)
            db.session.flush()
            users.append(user)
            stats['created_placeholders'] += 1

        if user is not None:
            nm.user_id = user.id
            stats['linked'] += 1
            # Clean incomplete/single-word or trailing-space full_name when matched by KI email.
            cur_name = (user.full_name or '').strip()
            if cur_name != (user.full_name or ''):
                user.full_name = cur_name
            if row['full_name'] and (not cur_name or (len(cur_name.split()) == 1 and len(row['full_name'].split()) >= 2)):
                if normalize_email(user.email) == normalize_email(row['email']):
                    user.full_name = row['full_name']
            # Record verified aliases for email, Notion Name, and Notion Person Name.
            if row['email']:
                upsert_alias(user.id, 'email', row['email'], verified=True, confidence=1.0, source='notion')
                stats['aliases'] += 1
            if row['full_name']:
                upsert_alias(user.id, 'notion_name', row['full_name'], verified=True, confidence=1.0, source='notion')
            if row['notion_person_name'] and normalize_name(row['notion_person_name']) != normalize_name(row['full_name']):
                upsert_alias(user.id, 'display_name', row['notion_person_name'], verified=True, confidence=0.98, source='notion')

    db.session.commit()
    stats['resolved_votes'] = auto_resolve_unassigned_votes()
    return stats


def merge_duplicate_users(keep_user: User, drop_user: User, actor_id: Optional[int] = None) -> Dict[str, int]:
    """Safely merge ``drop_user`` into ``keep_user``, migrating all references without losing data."""
    if keep_user.id == drop_user.id:
        return {'moved': 0}

    moved = 0
    keep_id, drop_id = keep_user.id, drop_user.id

    # 1. analysis_analysts (composite PK: analysis_id, user_id, role)
    existing_aa = {
        (aid, role)
        for aid, role in db.session.query(analysis_analysts.c.analysis_id, analysis_analysts.c.role)
        .filter(analysis_analysts.c.user_id == keep_id)
        .all()
    }
    drop_aa = db.session.query(analysis_analysts.c.analysis_id, analysis_analysts.c.role).filter(
        analysis_analysts.c.user_id == drop_id
    ).all()
    for aid, role in drop_aa:
        if (aid, role) not in existing_aa:
            db.session.execute(analysis_analysts.insert().values(analysis_id=aid, user_id=keep_id, role=role))
            moved += 1
    db.session.execute(analysis_analysts.delete().where(analysis_analysts.c.user_id == drop_id))

    # 2. PurchaseRecommendationVote (unique on recommendation_id, user_id)
    for row in PurchaseRecommendationVote.query.filter_by(user_id=drop_id).all():
        conflict = PurchaseRecommendationVote.query.filter_by(
            recommendation_id=row.recommendation_id, user_id=keep_id
        ).first()
        if conflict is None:
            row.user_id = keep_id
            moved += 1
        else:
            if row.updated_at and (not conflict.updated_at or row.updated_at > conflict.updated_at):
                conflict.vote = row.vote
                conflict.choice = row.choice
                conflict.source = row.source
                conflict.round_no = row.round_no
                conflict.updated_at = row.updated_at
            db.session.delete(row)

    # 3. Board Vote (unique on analysis_id, user_id)
    for row in Vote.query.filter_by(user_id=drop_id).all():
        conflict = Vote.query.filter_by(analysis_id=row.analysis_id, user_id=keep_id).first()
        if conflict is None:
            row.user_id = keep_id
            moved += 1
        else:
            db.session.delete(row)

    # 4. IdeaVote (unique on idea_id, user_id)
    for row in IdeaVote.query.filter_by(user_id=drop_id).all():
        conflict = IdeaVote.query.filter_by(idea_id=row.idea_id, user_id=keep_id).first()
        if conflict is None:
            row.user_id = keep_id
            moved += 1
        else:
            db.session.delete(row)

    # 5. Simple FK tables
    fk_updates = [
        (AnalystMapping, 'user_id'),
        (NotionMember, 'user_id'),
        (PurchaseRecommendation, 'author_id'),
        (PurchaseRecommendationEvent, 'actor_id'),
        (PurchaseRecommendationComment, 'author_id'),
        (PurchaseRecommendationAttachment, 'uploaded_by'),
        (ActivityLog, 'user_id'),
        (Idea, 'author_id'),
        (IdeaComment, 'author_id'),
        (IdeaAttachment, 'uploaded_by'),
        (BlogPost, 'author_id'),
        (CsvUpload, 'uploaded_by'),
        (PortfolioPurchase, 'added_by'),
        (VotingUnassignedVote, 'suggested_user_id'),
        (VotingUnassignedVote, 'resolved_user_id'),
    ]
    for model, col in fk_updates:
        count = model.query.filter(getattr(model, col) == drop_id).update({col: keep_id}, synchronize_session=False)
        moved += count

    # 6. MemberAlias: preserve dropped email & full_name as verified aliases of keep_user
    for alias in MemberAlias.query.filter_by(user_id=drop_id).all():
        alias.user_id = keep_id
        moved += 1
    if drop_user.email:
        upsert_alias(keep_id, 'email', drop_user.email, verified=True, confidence=1.0, source='merged')
    if drop_user.full_name:
        upsert_alias(keep_id, 'display_name', drop_user.full_name, verified=True, confidence=1.0, source='merged')

    # Preserve admin / password / full_name if keep_user lacked them
    if not keep_user.full_name and drop_user.full_name:
        keep_user.full_name = drop_user.full_name.strip()
    if drop_user.is_admin and not keep_user.is_admin:
        keep_user.is_admin = True

    db.session.add(ActivityLog(
        user_id=actor_id or keep_id,
        action='user_merged',
        details=f'Merged duplicate user #{drop_id} ({drop_user.full_name} <{drop_user.email}>) into #{keep_id} ({keep_user.email})',
    ))
    db.session.flush()
    db.session.delete(drop_user)
    db.session.commit()
    return {'moved': moved, 'kept_id': keep_id, 'dropped_id': drop_id}


def canonical_roster(include_retired: bool = True) -> List[Dict[str, Any]]:
    """Return deduplicated list of real KI members with roles, retired flag, and aliases."""
    users = User.query.order_by(User.id).all()
    notion_by_uid: Dict[int, NotionMember] = {}
    for nm in NotionMember.query.all():
        if nm.user_id:
            prev = notion_by_uid.get(nm.user_id)
            # Prefer active record if somehow two Notion rows link to same user
            if prev is None or (nm.is_active_member and not prev.is_active_member):
                notion_by_uid[nm.user_id] = nm

    aliases_by_uid: Dict[int, List[MemberAlias]] = {}
    for alias in MemberAlias.query.all():
        aliases_by_uid.setdefault(alias.user_id, []).append(alias)

    roster: List[Dict[str, Any]] = []
    seen_ids = set()
    for u in users:
        if _is_test_user(u) or u.id in seen_ids:
            continue
        seen_ids.add(u.id)
        nm = notion_by_uid.get(u.id)
        aliases = aliases_by_uid.get(u.id, [])
        full_name = (u.full_name or '').strip()
        if nm and nm.full_name and (not full_name or len(full_name.split()) < len(nm.full_name.split())):
            full_name = nm.full_name.strip()
        if not full_name:
            full_name = u.email.split('@')[0].replace('.', ' ').title()
        is_retired = bool(nm.is_retired) if nm else False
        is_active_member = bool(nm.is_active_member) if nm else True
        if not include_retired and is_retired:
            continue
        emails = {normalize_email(u.email)} if normalize_email(u.email) else set()
        names = {normalize_name(full_name)} if normalize_name(full_name) else set()
        if nm:
            if normalize_email(nm.email):
                emails.add(normalize_email(nm.email))
            if normalize_name(nm.full_name):
                names.add(normalize_name(nm.full_name))
            if nm.notion_person_name and normalize_name(nm.notion_person_name):
                names.add(normalize_name(nm.notion_person_name))
        for a in aliases:
            if a.kind == 'email':
                emails.add(a.normalized_value)
            else:
                names.add(a.normalized_value)
        roster.append({
            'user_id': u.id,
            'full_name': full_name,
            'email': u.email,
            'masked_email': mask_email(u.email),
            'registered': bool(u.password_hash),
            'is_active_account': bool(u.is_active),
            'is_active_member': is_active_member,
            'is_retired': is_retired,
            'roles': list(nm.roles or []) if nm else [],
            'emails': emails,
            'names': names,
            'aliases': [
                {'kind': a.kind, 'value': a.raw_value, 'norm': a.normalized_value, 'verified': a.verified}
                for a in aliases
            ],
        })

    roster.sort(key=lambda r: (0 if r['is_active_member'] else 1, strip_diacritics(r['full_name']).lower()))
    return roster


def serialize_roster_for_client(roster: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Compact JSON-safe member list for the browser extension and web pickers."""
    items = roster if roster is not None else canonical_roster(include_retired=True)
    return [
        {
            'user_id': m['user_id'],
            'full_name': m['full_name'],
            'email': m['email'],
            'masked_email': m['masked_email'],
            'is_active_member': m['is_active_member'],
            'is_retired': m['is_retired'],
            'roles': m['roles'],
            'aliases': [a['value'] for a in m['aliases'] if a['verified'] or a['kind'] != 'email'],
        }
        for m in items
    ]


def match_member(
    raw_name: str = '',
    raw_email: str = '',
    roster: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Fast deterministic member matcher (<2ms, zero LLM latency).

    Returns ``{'status': 'matched'|'ambiguous'|'unmatched', 'user_id', 'confidence', 'reason', 'candidates'}``.
    """
    items = roster if roster is not None else canonical_roster(include_retired=True)
    email = normalize_email(raw_email)
    # Also handle someone typing their email into the name field on the shareable link!
    if not email and '@' in (raw_name or ''):
        email = normalize_email(raw_name)
    cleaned_name = clean_meet_name(raw_name) if '@' not in (raw_name or '') else ''
    norm = normalize_name(cleaned_name)

    def _cand_payload(m: Dict[str, Any], score: float = 0.0) -> Dict[str, Any]:
        return {
            'user_id': m['user_id'],
            'full_name': m['full_name'],
            'masked_email': m['masked_email'],
            'roles': m['roles'],
            'is_retired': m['is_retired'],
            'score': round(score, 3),
        }

    # 1. Exact email match (KI email, Notion email, or verified/saved personal email alias)
    if email:
        email_hits = [m for m in items if email in m['emails']]
        if len(email_hits) == 1:
            return {
                'status': 'matched',
                'user_id': email_hits[0]['user_id'],
                'confidence': 1.0,
                'reason': 'exact email match',
                'candidates': [_cand_payload(email_hits[0], 1.0)],
            }
        # Derive name tokens from email local part (e.g. jan.kremser@gmail.com -> "jan kremser")
        if not norm:
            local = email.split('@', 1)[0]
            local_clean = re.sub(r'\d+', '', local)
            norm = normalize_name(re.sub(r'[._\-+]+', ' ', local_clean))

    if not norm:
        return {'status': 'unmatched', 'user_id': None, 'confidence': 0.0, 'reason': 'empty input', 'candidates': []}

    # 2. Exact verified alias / full name match
    exact_hits = [m for m in items if norm in m['names']]
    if len(exact_hits) == 1:
        return {
            'status': 'matched',
            'user_id': exact_hits[0]['user_id'],
            'confidence': 0.98,
            'reason': 'exact name/alias match',
            'candidates': [_cand_payload(exact_hits[0], 0.98)],
        }
    if len(exact_hits) > 1:
        active_exact = [m for m in exact_hits if m['is_active_member']]
        if len(active_exact) == 1:
            return {
                'status': 'matched',
                'user_id': active_exact[0]['user_id'],
                'confidence': 0.95,
                'reason': 'exact active member match',
                'candidates': [_cand_payload(m, 0.95) for m in exact_hits],
            }
        return {
            'status': 'ambiguous',
            'user_id': None,
            'confidence': 0.7,
            'reason': 'multiple exact name matches',
            'candidates': [_cand_payload(m, 0.9) for m in exact_hits],
        }

    # 3. Order-independent + Czech nickname canonical token match (e.g. "Kremser Honza" == "Jan Kremser")
    q_tokens = canonical_tokens(norm)
    q_set = set(q_tokens)
    if len(q_tokens) >= 2:
        canon_hits = []
        for m in items:
            for candidate_n in m['names']:
                m_tokens = canonical_tokens(candidate_n)
                if len(m_tokens) >= 2 and (sorted(m_tokens) == sorted(q_tokens) or q_set.issubset(set(m_tokens))):
                    canon_hits.append(m)
                    break
        if len(canon_hits) == 1:
            return {
                'status': 'matched',
                'user_id': canon_hits[0]['user_id'],
                'confidence': 0.94,
                'reason': 'canonical/nickname name match',
                'candidates': [_cand_payload(canon_hits[0], 0.94)],
            }
        if len(canon_hits) > 1:
            return {
                'status': 'ambiguous',
                'user_id': None,
                'confidence': 0.65,
                'reason': 'multiple canonical matches',
                'candidates': [_cand_payload(m, 0.85) for m in canon_hits],
            }

    # 4. Initial + surname (e.g. "J. Kremser", "Kremser J.")
    if len(q_tokens) == 2 and (len(q_tokens[0]) == 1 or len(q_tokens[1]) == 1):
        initial = q_tokens[0] if len(q_tokens[0]) == 1 else q_tokens[1]
        surname = q_tokens[1] if len(q_tokens[0]) == 1 else q_tokens[0]
        init_hits = []
        for m in items:
            m_toks = canonical_tokens(m['full_name'])
            if surname in m_toks and any(t.startswith(initial) and t != surname for t in m_toks):
                init_hits.append(m)
        if len(init_hits) == 1:
            return {
                'status': 'matched',
                'user_id': init_hits[0]['user_id'],
                'confidence': 0.90,
                'reason': 'initial + surname match',
                'candidates': [_cand_payload(init_hits[0], 0.90)],
            }
        if len(init_hits) > 1:
            return {
                'status': 'ambiguous',
                'user_id': None,
                'confidence': 0.60,
                'reason': 'multiple initial + surname matches',
                'candidates': [_cand_payload(m, 0.80) for m in init_hits],
            }

    # 5. Single-token match (first name or surname alone)
    if len(q_tokens) == 1 and len(q_tokens[0]) >= 3:
        tok = q_tokens[0]
        tok_hits = []
        for m in items:
            m_toks = set(canonical_tokens(m['full_name']))
            if tok in m_toks:
                tok_hits.append(m)
        if len(tok_hits) == 1:
            return {
                'status': 'matched',
                'user_id': tok_hits[0]['user_id'],
                'confidence': 0.84,
                'reason': 'unique single-token match',
                'candidates': [_cand_payload(tok_hits[0], 0.84)],
            }
        if len(tok_hits) > 1:
            active_tok = [m for m in tok_hits if m['is_active_member']]
            if len(active_tok) == 1:
                return {
                    'status': 'ambiguous',
                    'user_id': None,
                    'confidence': 0.65,
                    'reason': 'multiple members share this name (1 active)',
                    'candidates': [_cand_payload(m, 0.82 if m['is_active_member'] else 0.55) for m in tok_hits],
                }
            return {
                'status': 'ambiguous',
                'user_id': None,
                'confidence': 0.50,
                'reason': 'multiple members share this name',
                'candidates': [_cand_payload(m, 0.72) for m in tok_hits[:8]],
            }

    # 6. Fuzzy similarity shortlist (handles typos like "Kremesr", "Havlk", "Matus Hadzga")
    scored: List[Tuple[float, Dict[str, Any]]] = []
    for m in items:
        best = 0.0
        for candidate_n in m['names']:
            ratio = SequenceMatcher(None, norm, candidate_n).ratio()
            # Also compare sorted token string for reversed order typos
            rev_ratio = SequenceMatcher(
                None, ' '.join(sorted(q_tokens)), ' '.join(sorted(canonical_tokens(candidate_n)))
            ).ratio()
            best = max(best, ratio, rev_ratio)
            # Token overlap boost
            m_toks = set(canonical_tokens(candidate_n))
            if q_set and m_toks:
                overlap = len(q_set & m_toks) / max(len(q_set), len(m_toks))
                best = max(best, overlap * 0.92)
        if best >= 0.52:
            scored.append((best, m))
    scored.sort(key=lambda item: (-item[0], 0 if item[1]['is_active_member'] else 1, item[1]['user_id']))

    if scored:
        top_score, top_member = scored[0]
        second_score = scored[1][0] if len(scored) > 1 else 0.0
        # High-confidence typo match with clear gap over runner-up
        if top_score >= 0.88 and (top_score - second_score) >= 0.12:
            return {
                'status': 'matched',
                'user_id': top_member['user_id'],
                'confidence': round(top_score, 3),
                'reason': 'high-confidence fuzzy match',
                'candidates': [_cand_payload(m, sc) for sc, m in scored[:5]],
            }
        return {
            'status': 'ambiguous',
            'user_id': None,
            'confidence': round(top_score, 3),
            'reason': 'fuzzy candidates found',
            'candidates': [_cand_payload(m, sc) for sc, m in scored[:6]],
        }

    return {'status': 'unmatched', 'user_id': None, 'confidence': 0.0, 'reason': 'no match', 'candidates': []}


def promote_unassigned_vote(
    unassigned: VotingUnassignedVote,
    user_id: int,
    verified: bool = True,
    source_alias: str = 'manual',
    actor_id: Optional[int] = None,
) -> PurchaseRecommendationVote:
    """Resolve an unassigned vote into a real per-member vote and remember the alias."""
    now = datetime.utcnow()
    choice = unassigned.choice
    vote_bool = True if choice == 'buy' else (False if choice == 'not_interested' else None)

    ballot = PurchaseRecommendationVote.query.filter_by(
        recommendation_id=unassigned.recommendation_id, user_id=user_id
    ).first()
    if ballot is None:
        ballot = PurchaseRecommendationVote(
            recommendation_id=unassigned.recommendation_id,
            user_id=user_id,
            vote=vote_bool,
            choice=choice,
            source=unassigned.source,
            round_no=unassigned.round_no,
            raw_identity=(unassigned.raw_email or unassigned.raw_name or '')[:255],
            created_at=now,
            updated_at=now,
        )
        db.session.add(ballot)
    else:
        # Don't let an older 'neutral' overwrite an active explicit choice!
        if not (choice == 'neutral' and ballot.effective_choice in ('buy', 'watchlist', 'not_interested')):
            ballot.vote = vote_bool
            ballot.choice = choice
            ballot.source = unassigned.source
            ballot.round_no = unassigned.round_no
            ballot.raw_identity = (unassigned.raw_email or unassigned.raw_name or ballot.raw_identity or '')[:255]
            ballot.updated_at = now

    if unassigned.comment_body:
        exists_comment = PurchaseRecommendationComment.query.filter_by(
            recommendation_id=unassigned.recommendation_id,
            author_id=user_id,
            body=unassigned.comment_body,
        ).first()
        if exists_comment is None:
            db.session.add(PurchaseRecommendationComment(
                recommendation_id=unassigned.recommendation_id,
                author_id=user_id,
                body=unassigned.comment_body,
            ))

    unassigned.status = 'resolved'
    unassigned.resolved_user_id = user_id
    unassigned.updated_at = now

    if unassigned.raw_email:
        upsert_alias(user_id, 'email', unassigned.raw_email, verified=verified,
                     confidence=1.0 if verified else (unassigned.confidence or 0.85), source=source_alias)
    if unassigned.raw_name:
        cleaned = clean_meet_name(unassigned.raw_name)
        if cleaned and '@' not in cleaned:
            upsert_alias(user_id, 'meet_name', cleaned, verified=verified,
                         confidence=1.0 if verified else (unassigned.confidence or 0.85), source=source_alias)

    if actor_id:
        db.session.add(PurchaseRecommendationEvent(
            recommendation_id=unassigned.recommendation_id,
            actor_id=actor_id,
            kind='unassigned_resolved',
            details={'raw_name': unassigned.raw_name, 'raw_email': unassigned.raw_email,
                     'user_id': user_id, 'choice': choice},
        ))
    return ballot


def auto_resolve_unassigned_votes(user: Optional[User] = None) -> int:
    """Automatically promote any open unassigned votes that now deterministically match a member."""
    roster = canonical_roster(include_retired=True)
    open_rows = VotingUnassignedVote.query.filter(
        VotingUnassignedVote.status.in_(['pending_ai', 'unassigned', 'flagged'])
    ).all()
    resolved = 0
    for row in open_rows:
        res = match_member(row.raw_name, row.raw_email or '', roster=roster)
        if res['status'] == 'matched' and res['user_id']:
            if user is not None and res['user_id'] != user.id:
                continue
            promote_unassigned_vote(row, res['user_id'], verified=True, source_alias='auto_activity')
            resolved += 1
    if resolved:
        db.session.commit()
    return resolved


def run_ai_identity_batch(unassigned_ids: List[int], use_slow: bool = False) -> Dict[str, Any]:
    """Use verxl-fast (or verxl-slow in background) to match unresolved meeting voters to KI members."""
    from .llm_provider import background_work, complete

    if not unassigned_ids:
        return {'resolved': 0, 'suggested': 0}

    rows = VotingUnassignedVote.query.filter(
        VotingUnassignedVote.id.in_(unassigned_ids),
        VotingUnassignedVote.status.in_(['pending_ai', 'unassigned']),
    ).all()
    if not rows:
        return {'resolved': 0, 'suggested': 0}

    roster = canonical_roster(include_retired=True)
    roster_compact = [
        {
            'id': m['user_id'],
            'name': m['full_name'],
            'email': m['email'],
            'active': m['is_active_member'],
            'roles': m['roles'][:3],
        }
        for m in roster
    ]
    queries = [
        {'qid': r.id, 'raw_name': r.raw_name, 'raw_email': r.raw_email or ''}
        for r in rows
    ]

    prompt = (
        "You match Google Meet / web voting names and emails from a Czech student investment club (KI AM) "
        "to canonical club members.\n"
        "Rules:\n"
        "- Consider Czech diacritics, nicknames (Honza=Jan, Kuba=Jakub, Ondra=Ondřej, Bára=Barbora, Tom=Tomáš, "
        "Vojta=Vojtěch, Pepa=Josef, Jirka=Jiří, Julie=Yuliia, Víťa=Vítězslav, Dan=Daniel), reversed name order, "
        "personal emails (e.g. j.novak@gmail.com -> Jan Novák), and minor OCR/screenshot typos.\n"
        "- Prefer active members (active=true) when names collide, but never guess wildly.\n"
        "- If unsure or genuinely external guest, set user_id to null.\n"
        f"ROSTER: {json.dumps(roster_compact, ensure_ascii=False)}\n"
        f"UNMATCHED: {json.dumps(queries, ensure_ascii=False)}\n"
        'Return ONLY valid JSON: {"matches": [{"qid": <int>, "user_id": <int or null>, '
        '"confidence": <0.0..1.0>, "reason": "<short>"}]}'
    )

    if use_slow:
        with background_work():
            text = complete([{'role': 'user', 'content': prompt}], max_tokens=1200, temperature=0)
    else:
        text = complete([{'role': 'user', 'content': prompt}], max_tokens=1200, temperature=0, timeout=45)

    if not text:
        for r in rows:
            if r.status == 'pending_ai':
                r.status = 'unassigned'
        db.session.commit()
        return {'resolved': 0, 'suggested': 0, 'error': 'model unavailable'}

    try:
        blob = json.loads(re.search(r'\{.*\}', text, re.S).group(0))
        matches = blob.get('matches') or []
    except (AttributeError, ValueError, TypeError):
        for r in rows:
            if r.status == 'pending_ai':
                r.status = 'unassigned'
        db.session.commit()
        return {'resolved': 0, 'suggested': 0, 'error': 'invalid json'}

    valid_uids = {m['user_id'] for m in roster}
    by_qid = {r.id: r for r in rows}
    resolved = 0
    suggested = 0

    for item in matches:
        qid = item.get('qid')
        row = by_qid.get(qid)
        if not row:
            continue
        uid = item.get('user_id')
        try:
            conf = float(item.get('confidence') or 0.0)
        except (TypeError, ValueError):
            conf = 0.0
        reason = str(item.get('reason') or '')[:240]

        if uid in valid_uids and conf >= AI_AUTO_LINK_CONFIDENCE:
            row.confidence = conf
            row.ai_reason = reason
            promote_unassigned_vote(row, uid, verified=False, source_alias='ai')
            resolved += 1
        elif uid in valid_uids and conf >= AI_SUGGEST_CONFIDENCE:
            row.suggested_user_id = uid
            row.confidence = conf
            row.ai_reason = reason
            row.status = 'unassigned'
            suggested += 1
        else:
            row.ai_reason = reason or 'no confident match'
            row.status = 'unassigned'

    # Any row omitted by model moves out of pending_ai cleanly.
    for r in rows:
        if r.status == 'pending_ai':
            r.status = 'unassigned'

    db.session.commit()
    return {'resolved': resolved, 'suggested': suggested}


def schedule_ai_identity_resolution(app, unassigned_ids: List[int], use_slow: bool = False) -> None:
    """Non-blocking background AI match via verxl-fast (or verxl-slow). Never blocks callers."""
    if not unassigned_ids:
        return
    if app.config.get('TESTING'):
        # In unit tests, don't spawn rogue threads outside test transaction lifecycles.
        return

    def _worker():
        with app.app_context():
            try:
                run_ai_identity_batch(unassigned_ids, use_slow=use_slow)
            except Exception:
                logger.exception('Background AI identity resolution failed for %s', unassigned_ids)
                db.session.rollback()

    thread = threading.Thread(target=_worker, daemon=True, name='voting-ai-identity')
    thread.start()
