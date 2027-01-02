"""Shared round reconciliation, vote application, and per-member breakdown for KI AM decision voting.

Used uniformly by all three voting methods:
  1. Chrome / Firefox Google Meet extension
  2. Smart Google Meet screenshot drop
  3. Frictionless shareable web link (no login required) + logged-in web voting
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

from sqlalchemy.orm import joinedload

from ..extensions import db
from ..models import (
    PurchaseRecommendation as Proposal,
    PurchaseRecommendationComment as Comment,
    PurchaseRecommendationEvent as Event,
    PurchaseRecommendationVote as Ballot,
    User,
    VotingExtensionToken,
    VotingUnassignedVote,
)
from ..utils.member_roster import (
    canonical_roster,
    clean_meet_name,
    match_member,
    normalize_email,
    normalize_name,
    promote_unassigned_vote,
    upsert_alias,
)

DECISION_CHOICES = ('buy', 'watchlist', 'not_interested', 'neutral')
EXPLICIT_CHOICES = ('buy', 'watchlist', 'not_interested')
ROUND_TO_CHOICE = {1: 'buy', 2: 'watchlist', 3: 'not_interested', 0: 'neutral'}
CHOICE_TO_ROUND = {'buy': 1, 'watchlist': 2, 'not_interested': 3, 'neutral': 0}


def choice_to_bool(choice: str) -> Optional[bool]:
    if choice == 'buy':
        return True
    if choice == 'not_interested':
        return False
    return None


def ensure_share_token(proposal: Proposal) -> str:
    if not proposal.share_token:
        proposal.share_token = secrets.token_urlsafe(18)
    return proposal.share_token


def hash_extension_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode('utf-8')).hexdigest()


def create_extension_token(user_id: int, label: str = 'Meet extension') -> Tuple[str, VotingExtensionToken]:
    raw = 'kiam_ext_' + secrets.token_urlsafe(24)
    row = VotingExtensionToken(
        user_id=user_id,
        token_hash=hash_extension_token(raw),
        label=(label or 'Meet extension')[:100],
    )
    db.session.add(row)
    db.session.commit()
    return raw, row


def authenticate_extension_token(auth_header: Optional[str]) -> Optional[User]:
    if not auth_header:
        return None
    token = auth_header.strip()
    if token.lower().startswith('bearer '):
        token = token[7:].strip()
    if not token:
        return None
    row = VotingExtensionToken.query.filter_by(
        token_hash=hash_extension_token(token),
        revoked_at=None,
    ).first()
    if row is None:
        return None
    user = db.session.get(User, row.user_id)
    if user is None or not user.is_active or not user.is_admin:
        return None
    row.last_used_at = datetime.utcnow()
    db.session.commit()
    return user


def record_member_choice(
    proposal: Proposal,
    user_id: int,
    choice: Optional[str],
    *,
    source: str = 'web',
    round_no: Optional[int] = None,
    raw_identity: Optional[str] = None,
    actor_id: Optional[int] = None,
    allow_neutral_override: bool = False,
) -> Optional[Ballot]:
    """Create, update, or remove one canonical member's vote on a proposal."""
    now = datetime.utcnow()
    row = Ballot.query.filter_by(recommendation_id=proposal.id, user_id=user_id).first()
    previous = row.effective_choice if row else None

    if choice is None or choice == 'remove':
        if row is not None:
            db.session.delete(row)
            if actor_id:
                db.session.add(Event(
                    recommendation_id=proposal.id,
                    actor_id=actor_id,
                    kind='ballot',
                    details={'previous': previous, 'choice': None, 'source': source},
                ))
        return None

    if choice not in DECISION_CHOICES:
        raise ValueError(f'Unsupported vote choice: {choice}')

    # Never let a background 'neutral' (present, didn't raise hand) wipe out an explicit vote
    # unless the caller explicitly asked to reset (e.g. recalculating a round).
    if choice == 'neutral' and row is not None and not allow_neutral_override:
        if row.effective_choice in EXPLICIT_CHOICES:
            return row

    vote_bool = choice_to_bool(choice)
    if row is None:
        row = Ballot(
            recommendation_id=proposal.id,
            user_id=user_id,
            vote=vote_bool,
            choice=choice,
            source=source,
            round_no=round_no if round_no is not None else CHOICE_TO_ROUND.get(choice),
            raw_identity=(raw_identity or '')[:255] or None,
            created_at=now,
            updated_at=now,
        )
        db.session.add(row)
    else:
        row.vote = vote_bool
        row.choice = choice
        row.source = source
        row.round_no = round_no if round_no is not None else CHOICE_TO_ROUND.get(choice)
        if raw_identity:
            row.raw_identity = raw_identity[:255]
        row.updated_at = now

    if previous != choice and actor_id:
        db.session.add(Event(
            recommendation_id=proposal.id,
            actor_id=actor_id,
            kind='ballot',
            details={'previous': previous, 'choice': choice, 'vote': vote_bool, 'source': source},
        ))
    return row


def apply_meeting_rounds(
    proposal: Proposal,
    *,
    buy_voters: Iterable[Dict[str, Any]],
    watchlist_voters: Iterable[Dict[str, Any]],
    not_interested_voters: Iterable[Dict[str, Any]],
    attendees: Iterable[Dict[str, Any]],
    source: str,
    actor_id: Optional[int] = None,
    replace_round: Optional[int] = None,
) -> Dict[str, Any]:
    """Apply 3-round Google Meet results (later round overrides earlier; non-voters = neutral).

    Each voter/attendee item is a dict like ``{'name': str, 'email': str, 'user_id': int|None, 'flagged': bool}``.
    Returns counts, overrides, and ``pending_unassigned_ids`` for non-blocking AI matching.
    """
    roster = canonical_roster(include_retired=True)
    roster_uids = {m['user_id'] for m in roster}

    # Normalize & collapse everyone across all 3 rounds + attendees into one final decision per person.
    # Keyed by ('uid', user_id) when known/matched, else ('raw', normalized_email or normalized_name).
    resolved_entries: Dict[Tuple[str, Any], Dict[str, Any]] = {}
    overrides: List[Dict[str, str]] = []

    def _identify_item(item: Dict[str, Any]) -> Tuple[Optional[int], str, str, str, float, bool]:
        raw_name = clean_meet_name(item.get('name') or '')
        raw_email = normalize_email(item.get('email') or '')
        explicit_uid = item.get('user_id')
        flagged = bool(item.get('flagged'))
        if explicit_uid and int(explicit_uid) in roster_uids and not flagged:
            return int(explicit_uid), raw_name, raw_email, 'explicit', 1.0, False
        if not raw_name and not raw_email:
            return None, '', '', 'empty', 0.0, flagged
        match = match_member(raw_name, raw_email, roster=roster)
        if match['status'] == 'matched' and match['user_id'] and not flagged:
            return match['user_id'], raw_name, raw_email, match['reason'], match['confidence'], False
        return None, raw_name, raw_email, match['reason'], match['confidence'], flagged

    def _put(item: Dict[str, Any], choice: str, round_no: int) -> None:
        uid, raw_name, raw_email, reason, conf, flagged = _identify_item(item)
        if not uid and not raw_name and not raw_email:
            return
        key: Tuple[str, Any]
        if uid:
            key = ('uid', uid)
        else:
            raw_key = raw_email or normalize_name(raw_name) or raw_name.lower()
            key = ('raw', raw_key)

        prev = resolved_entries.get(key)
        if prev is not None:
            prev_choice = prev['choice']
            if choice == 'neutral':
                # Never downgrade an explicit round vote to neutral.
                if raw_email and not prev['raw_email']:
                    prev['raw_email'] = raw_email
                return
            if prev_choice in EXPLICIT_CHOICES and prev_choice != choice:
                overrides.append({
                    'person': raw_name or raw_email or f'user#{uid}',
                    'from': prev_choice,
                    'to': choice,
                })
            prev['choice'] = choice
            prev['round_no'] = round_no
            prev['flagged'] = prev['flagged'] or flagged
            if raw_name:
                prev['raw_name'] = raw_name
            if raw_email:
                prev['raw_email'] = raw_email
        else:
            resolved_entries[key] = {
                'user_id': uid,
                'raw_name': raw_name,
                'raw_email': raw_email,
                'choice': choice,
                'round_no': round_no,
                'reason': reason,
                'confidence': conf,
                'flagged': flagged,
            }

    # Order matters: Round 1 (Buy) -> Round 2 (Watchlist) -> Round 3 (Not interested) -> Neutral attendees
    for item in buy_voters or []:
        _put(item, 'buy', 1)
    for item in watchlist_voters or []:
        _put(item, 'watchlist', 2)
    for item in not_interested_voters or []:
        _put(item, 'not_interested', 3)
    for item in attendees or []:
        _put(item, 'neutral', 0)

    # If recalculating one specific round (e.g. from extension Recalculate button),
    # demote previous ballots that came ONLY from that round & source if they are no longer raised.
    if replace_round in (1, 2, 3):
        target_choice = ROUND_TO_CHOICE[replace_round]
        kept_uids = {e['user_id'] for e in resolved_entries.values() if e['user_id'] and e['choice'] == target_choice}
        old_ballots = Ballot.query.filter_by(
            recommendation_id=proposal.id,
            choice=target_choice,
            source=source,
        ).all()
        for b in old_ballots:
            if b.user_id not in kept_uids:
                b.choice = 'neutral'
                b.vote = None
                b.round_no = 0
                b.updated_at = datetime.utcnow()

        kept_raws = {
            (e['raw_email'] or normalize_name(e['raw_name']))
            for e in resolved_entries.values()
            if not e['user_id'] and e['choice'] == target_choice
        }
        old_unassigned = VotingUnassignedVote.query.filter(
            VotingUnassignedVote.recommendation_id == proposal.id,
            VotingUnassignedVote.choice == target_choice,
            VotingUnassignedVote.source == source,
            VotingUnassignedVote.status != 'resolved',
        ).all()
        for u in old_unassigned:
            ukey = normalize_email(u.raw_email) or normalize_name(u.raw_name)
            if ukey not in kept_raws:
                u.choice = 'neutral'
                u.round_no = 0
                u.updated_at = datetime.utcnow()

    matched_count = 0
    unassigned_ids: List[int] = []
    now = datetime.utcnow()

    for entry in resolved_entries.values():
        uid = entry['user_id']
        choice = entry['choice']
        round_no = entry['round_no']
        raw_name = entry['raw_name']
        raw_email = entry['raw_email']

        if uid:
            record_member_choice(
                proposal,
                uid,
                choice,
                source=source,
                round_no=round_no,
                raw_identity=raw_email or raw_name,
                actor_id=None,  # log one batch event below instead of 30 individual events
                allow_neutral_override=False,
            )
            # Persist verified email alias if matched explicitly or via KI email
            if raw_email and entry['reason'] in ('explicit', 'exact email match'):
                upsert_alias(uid, 'email', raw_email, verified=True, confidence=1.0, source=source)
            if raw_name and entry['reason'] == 'explicit':
                upsert_alias(uid, 'meet_name', raw_name, verified=True, confidence=1.0, source=source)
            matched_count += 1
        else:
            # Upsert open VotingUnassignedVote by normalized identity on this proposal
            norm_key = raw_email or normalize_name(raw_name)
            existing_u = None
            for cand in VotingUnassignedVote.query.filter(
                VotingUnassignedVote.recommendation_id == proposal.id,
                VotingUnassignedVote.status != 'resolved',
            ).all():
                ckey = normalize_email(cand.raw_email) or normalize_name(cand.raw_name)
                if ckey and ckey == norm_key:
                    existing_u = cand
                    break

            if existing_u is not None:
                if not (choice == 'neutral' and existing_u.choice in EXPLICIT_CHOICES):
                    existing_u.choice = choice
                    existing_u.round_no = round_no
                    existing_u.source = source
                if raw_email and not existing_u.raw_email:
                    existing_u.raw_email = raw_email
                if entry['flagged']:
                    existing_u.status = 'flagged'
                existing_u.updated_at = now
                if existing_u.status != 'flagged':
                    existing_u.status = 'pending_ai'
                    unassigned_ids.append(existing_u.id)
            else:
                row = VotingUnassignedVote(
                    recommendation_id=proposal.id,
                    raw_name=raw_name or raw_email,
                    raw_email=raw_email or None,
                    choice=choice,
                    source=source,
                    round_no=round_no,
                    status='flagged' if entry['flagged'] else 'pending_ai',
                    confidence=entry['confidence'] or None,
                    ai_reason=entry['reason'][:240] if entry['reason'] else None,
                )
                db.session.add(row)
                db.session.flush()
                if not entry['flagged']:
                    unassigned_ids.append(row.id)

    if actor_id:
        db.session.add(Event(
            recommendation_id=proposal.id,
            actor_id=actor_id,
            kind=f'{source}_capture',
            details={
                'matched': matched_count,
                'unassigned': len(unassigned_ids),
                'overrides': len(overrides),
                'replace_round': replace_round,
            },
        ))

    db.session.commit()
    return {
        'matched': matched_count,
        'unassigned': len(unassigned_ids),
        'pending_unassigned_ids': unassigned_ids,
        'overrides': overrides,
        'counts': decision_counts(proposal.id),
    }


def decision_counts(proposal_id: int) -> Dict[str, int]:
    """Return counts of buy / watchlist / not_interested / neutral / unassigned for a proposal."""
    ballots = Ballot.query.filter_by(recommendation_id=proposal_id).all()
    unassigned = VotingUnassignedVote.query.filter(
        VotingUnassignedVote.recommendation_id == proposal_id,
        VotingUnassignedVote.status != 'resolved',
    ).all()
    counts = {'buy': 0, 'watchlist': 0, 'not_interested': 0, 'neutral': 0, 'unassigned': 0, 'flagged': 0}
    for b in ballots:
        ch = b.effective_choice
        if ch in counts:
            counts[ch] += 1
    for u in unassigned:
        if u.choice in counts:
            counts[u.choice] += 1
        counts['unassigned'] += 1
        if u.status == 'flagged':
            counts['flagged'] += 1
    return counts


def proposal_voter_breakdown(proposal_id: int) -> Dict[str, Any]:
    """Full per-member breakdown grouped by choice + unassigned queue for detail & extension views."""
    ballots = (
        Ballot.query.options(joinedload(Ballot.user))
        .filter_by(recommendation_id=proposal_id)
        .order_by(Ballot.updated_at.desc())
        .all()
    )
    unassigned = (
        VotingUnassignedVote.query.options(joinedload(VotingUnassignedVote.suggested_user))
        .filter(
            VotingUnassignedVote.recommendation_id == proposal_id,
            VotingUnassignedVote.status != 'resolved',
        )
        .order_by(VotingUnassignedVote.created_at.asc())
        .all()
    )

    groups: Dict[str, List[Dict[str, Any]]] = {
        'buy': [],
        'watchlist': [],
        'not_interested': [],
        'neutral': [],
    }
    for b in ballots:
        ch = b.effective_choice
        if ch not in groups:
            continue
        user = b.user
        groups[ch].append({
            'ballot_id': b.id,
            'user_id': b.user_id,
            'full_name': (user.full_name or user.email.split('@')[0]) if user else f'User #{b.user_id}',
            'email': user.email if user else '',
            'source': b.source or 'web',
            'round_no': b.round_no,
            'raw_identity': b.raw_identity or '',
            'updated_at': b.updated_at.isoformat() + 'Z' if b.updated_at else None,
            'assigned': True,
        })

    unassigned_list = []
    for u in unassigned:
        item = {
            'unassigned_id': u.id,
            'raw_name': u.raw_name,
            'raw_email': u.raw_email or '',
            'choice': u.choice,
            'source': u.source,
            'status': u.status,
            'suggested_user_id': u.suggested_user_id,
            'suggested_name': u.suggested_user.full_name if u.suggested_user else None,
            'confidence': u.confidence,
            'ai_reason': u.ai_reason or '',
            'assigned': False,
        }
        unassigned_list.append(item)
        if u.choice in groups:
            groups[u.choice].append({
                'unassigned_id': u.id,
                'user_id': None,
                'full_name': u.raw_name or u.raw_email or 'Unassigned',
                'email': u.raw_email or '',
                'source': u.source,
                'round_no': u.round_no,
                'raw_identity': u.raw_name,
                'status': u.status,
                'suggested_user_id': u.suggested_user_id,
                'suggested_name': u.suggested_user.full_name if u.suggested_user else None,
                'assigned': False,
            })

    return {
        'groups': groups,
        'unassigned': unassigned_list,
        'counts': decision_counts(proposal_id),
    }


def resolve_unassigned_manual(
    unassigned_id: int,
    user_id: int,
    actor_id: int,
    also_resolve_matching: bool = True,
) -> VotingUnassignedVote:
    """Admin manually links an unassigned voter to a KI member, saving a permanent verified alias."""
    row = db.session.get(VotingUnassignedVote, unassigned_id)
    if row is None:
        raise LookupError('Unassigned vote not found')
    promote_unassigned_vote(row, user_id, verified=True, source_alias='manual', actor_id=actor_id)
    if also_resolve_matching:
        # Immediately resolve any OTHER open unassigned votes with the same raw name/email!
        norm_name = normalize_name(row.raw_name)
        norm_email = normalize_email(row.raw_email)
        others = VotingUnassignedVote.query.filter(
            VotingUnassignedVote.id != row.id,
            VotingUnassignedVote.status != 'resolved',
        ).all()
        for other in others:
            same_email = bool(norm_email and normalize_email(other.raw_email) == norm_email)
            same_name = bool(norm_name and normalize_name(other.raw_name) == norm_name)
            if same_email or same_name:
                promote_unassigned_vote(other, user_id, verified=True, source_alias='manual', actor_id=actor_id)
    db.session.commit()
    return row
