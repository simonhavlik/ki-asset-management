"""Smart multi-screenshot Google Meet voting parser powered by verxl-visual.

Supports:
  - Drag & drop, file picker, or clipboard paste of 1..15 screenshots
  - Both "Auto-detect rounds" (dump all screenshots at once, e.g. 5 screenshots across 3 rounds)
    and explicit per-round slots ("buy", "watchlist", "not_interested")
  - Cross-platform timestamp extraction (visible macOS/Windows/Linux/Meet clock + filename + EXIF)
  - Multi-screenshot round clustering (merges consecutive screenshots belonging to the same round
    when late voters raise hands / early voters lower hands, using overlap & timing)
  - Chronological round ordering: Round 1 = Buy, Round 2 = Watchlist, Round 3 = Not interested
  - Later round overrides earlier round; non-voting visible participants = Neutral
  - Non-blocking background execution via VotingCaptureBatch so the moderator is never slowed down
"""
from __future__ import annotations

import base64
import io
import json
import logging
import re
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ExifTags

from ..extensions import db
from ..models import PurchaseRecommendation as Proposal, VotingCaptureBatch
from ..utils.llm_provider import complete_visual
from ..utils.member_roster import (
    clean_meet_name,
    normalize_email,
    normalize_name,
    run_ai_identity_batch,
)
from .rounds import apply_meeting_rounds

logger = logging.getLogger(__name__)

MAX_SCREENSHOTS_PER_BATCH = 15
MAX_IMAGE_EDGE = 2048
VISION_CHUNK_SIZE = 5

# Filename timestamp patterns across macOS (EN/CS), Windows, Linux, Android, iOS
_FILENAME_TS_PATTERNS = (
    # 2027-01-04 at 18.42.10  /  2027-01-04 v 18.42.10  /  2027-01-04 18-42-10
    re.compile(r'(\d{4})[-._](\d{2})[-._](\d{2})\D{1,6}(\d{2})[:._-](\d{2})(?:[:._-](\d{2}))?'),
    # 20270104-184210  /  20270104_184210
    re.compile(r'(\d{4})(\d{2})(\d{2})[-_T](\d{2})(\d{2})(\d{2})'),
    # 2027-01-04 184210 (Windows)
    re.compile(r'(\d{4})-(\d{2})-(\d{2})\s+(\d{2})(\d{2})(\d{2})'),
)


def parse_filename_timestamp(filename: str) -> Optional[datetime]:
    name = (filename or '').strip()
    for pat in _FILENAME_TS_PATTERNS:
        m = pat.search(name)
        if m:
            try:
                y, mo, d, h, mi = (int(m.group(i)) for i in range(1, 6))
                s = int(m.group(6)) if m.lastindex and m.lastindex >= 6 and m.group(6) else 0
                return datetime(y, mo, d, h, mi, s)
            except ValueError:
                continue
    return None


def parse_exif_timestamp(image_bytes: bytes) -> Optional[datetime]:
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            exif = img.getexif()
            if not exif:
                return None
            tag_map = {ExifTags.TAGS.get(k, k): v for k, v in exif.items()}
            for key in ('DateTimeOriginal', 'DateTimeDigitized', 'DateTime'):
                raw = tag_map.get(key)
                if isinstance(raw, str):
                    for fmt in ('%Y:%m:%d %H:%M:%S', '%Y-%m-%d %H:%M:%S'):
                        try:
                            return datetime.strptime(raw.strip(), fmt)
                        except ValueError:
                            continue
    except Exception:
        return None
    return None


def prepare_image_data_uri(raw_bytes: bytes) -> str:
    """Resize large screenshots while preserving crisp text and return a JPEG data URI."""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        if img.mode not in ('RGB', 'L'):
            img = img.convert('RGB')
        elif img.mode == 'L':
            img = img.convert('RGB')
        w, h = img.size
        if max(w, h) > MAX_IMAGE_EDGE:
            scale = MAX_IMAGE_EDGE / float(max(w, h))
            img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format='JPEG', quality=88, optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode('ascii')
        return f'data:image/jpeg;base64,{b64}'


def parse_clock_seconds(clock_str: Optional[str]) -> Optional[int]:
    """Convert visible clock text like '18:42:15', '18:42', '6:42 PM' into seconds since midnight."""
    if not clock_str:
        return None
    s = str(clock_str).strip().upper()
    m = re.search(r'(\d{1,2})[:.](\d{2})(?:[:.](\d{2}))?\s*(AM|PM)?', s)
    if not m:
        return None
    h = int(m.group(1))
    mi = int(m.group(2))
    sec = int(m.group(3)) if m.group(3) else 0
    ampm = m.group(4)
    if ampm == 'PM' and h < 12:
        h += 12
    elif ampm == 'AM' and h == 12:
        h = 0
    if not (0 <= h <= 23 and 0 <= mi <= 59 and 0 <= sec <= 59):
        return None
    return h * 3600 + mi * 60 + sec


def _extract_screenshots_chunk(chunk_items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Call verxl-visual to extract timestamps, raised hands, and all visible participants per screenshot."""
    prompt = (
        "You are reading Google Meet screenshots from a Czech investment club (KI AM) stock vote.\n"
        "For EACH attached screenshot (indexed 0..N-1 in the exact order attached), extract:\n"
        "1. platform_timestamp: ANY visible clock/time on screen — check macOS top-right menu bar, "
        "Windows bottom-right taskbar, Linux panel, Google Meet bottom-left clock, or mobile status bar. "
        "Format as 'HH:MM:SS' or 'HH:MM' (24h preferred) plus raw text if shown, or null if none visible.\n"
        "2. raised_hands: EVERY person whose hand is currently raised! Look in:\n"
        "   - Google Meet's 'Raised hands' / 'Zvednuté ruce' section at the top of the People sidebar\n"
        "   - Any participant row with a raised hand icon (✋ / yellow/blue hand badge)\n"
        "   - Any video tile showing a raised hand icon next to the person's name.\n"
        "   Do NOT confuse a microphone muted icon or pin icon with a raised hand!\n"
        "   Strip '(You)', '(Vy)', '(Presentation)', '(Prezentace)' from names.\n"
        "3. all_participants: EVERY visible person in the meeting (from People sidebar AND video tiles), "
        "whether their hand is raised or not. Include email if visible.\n"
        "4. round_hint: ONLY if the screenshot explicitly shows text indicating which voting round is active "
        "(e.g. chat message or slide saying 'BUY' / 'Watchlist' / 'Not interested' / 'Koupit' / 'Nezájem'), "
        "set to 'buy', 'watchlist', or 'not_interested'; otherwise null.\n"
        "5. notes: brief note if participant list is scrolled/partial or uncertain.\n\n"
        "Return ONLY valid JSON with this exact schema:\n"
        '{"screenshots": [{"index": 0, "platform_timestamp": "18:42:10", "raised_hands": '
        '[{"name": "Full Name", "email": ""}], "all_participants": [{"name": "Full Name", "email": ""}], '
        '"round_hint": null, "notes": ""}]}'
    )

    content: List[Dict[str, Any]] = [{'type': 'text', 'text': prompt}]
    for idx, item in enumerate(chunk_items):
        meta_bits = [f"Image #{idx}: filename={item['filename']!r}"]
        if item.get('explicit_round'):
            meta_bits.append(f"user_slot={item['explicit_round']}")
        if item.get('file_ts'):
            meta_bits.append(f"file_timestamp={item['file_ts'].strftime('%Y-%m-%d %H:%M:%S')}")
        content.append({'type': 'text', 'text': ' | '.join(meta_bits)})
        content.append({'type': 'image_url', 'image_url': {'url': item['data_uri'], 'detail': 'high'}})

    raw_text = complete_visual(
        [{'role': 'user', 'content': content}],
        max_tokens=3000,
        temperature=0.0,
        timeout=150,
    )
    if not raw_text:
        raise RuntimeError('Visual model (verxl-visual) returned no response')

    match = re.search(r'\{.*\}', raw_text, re.S)
    if not match:
        raise RuntimeError('Visual model returned unreadable non-JSON output')
    parsed = json.loads(match.group(0))
    rows = parsed.get('screenshots')
    if not isinstance(rows, list):
        raise RuntimeError('Visual model response missing screenshots array')

    by_idx = {int(r.get('index', i)): r for i, r in enumerate(rows) if isinstance(r, dict)}
    results = []
    for i, item in enumerate(chunk_items):
        r = by_idx.get(i, {})
        raised = _clean_people_list(r.get('raised_hands') or [])
        participants = _clean_people_list(r.get('all_participants') or [])
        # Ensure everyone with a raised hand is also in all_participants
        seen_p = {_person_key(p) for p in participants}
        for h in raised:
            pk = _person_key(h)
            if pk and pk not in seen_p:
                participants.append(h)
                seen_p.add(pk)
        results.append({
            'upload_index': item['upload_index'],
            'filename': item['filename'],
            'explicit_round': item.get('explicit_round'),
            'file_ts': item.get('file_ts'),
            'platform_timestamp': r.get('platform_timestamp'),
            'raised_hands': raised,
            'all_participants': participants,
            'round_hint': r.get('round_hint') if r.get('round_hint') in ('buy', 'watchlist', 'not_interested') else None,
            'notes': str(r.get('notes') or '')[:240],
        })
    return results


def _clean_people_list(items: List[Any]) -> List[Dict[str, str]]:
    out = []
    seen = set()
    for it in items:
        if isinstance(it, str):
            name, email = clean_meet_name(it), ''
        elif isinstance(it, dict):
            name = clean_meet_name(it.get('name') or '')
            email = normalize_email(it.get('email') or '')
        else:
            continue
        if not name and not email:
            continue
        key = email or normalize_name(name) or name.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append({'name': name, 'email': email})
    return out


def _person_key(person: Dict[str, str]) -> str:
    return normalize_email(person.get('email')) or normalize_name(person.get('name') or '')


def _sort_key_for_screenshot(entry: Dict[str, Any]) -> Tuple[int, int, int]:
    """Chronological sort key: visible screen clock -> filename/EXIF timestamp -> upload order."""
    clock_sec = parse_clock_seconds(entry.get('platform_timestamp'))
    file_ts: Optional[datetime] = entry.get('file_ts')
    if clock_sec is not None:
        # If visible clock only had HH:MM (seconds == 0) and filename has exact seconds in same minute, refine!
        if clock_sec % 60 == 0 and file_ts is not None:
            file_sec = file_ts.hour * 3600 + file_ts.minute * 60 + file_ts.second
            if abs(file_sec - clock_sec) <= 90:
                clock_sec = file_sec
        return (0, clock_sec, entry['upload_index'])
    if file_ts is not None:
        return (1, int(file_ts.timestamp()), entry['upload_index'])
    return (2, entry['upload_index'], entry['upload_index'])


def _seconds_gap(prev_entry: Dict[str, Any], cur_entry: Dict[str, Any]) -> Optional[int]:
    c1 = parse_clock_seconds(prev_entry.get('platform_timestamp'))
    c2 = parse_clock_seconds(cur_entry.get('platform_timestamp'))
    if c1 is not None and c2 is not None and c2 >= c1:
        return c2 - c1
    t1: Optional[datetime] = prev_entry.get('file_ts')
    t2: Optional[datetime] = cur_entry.get('file_ts')
    if t1 is not None and t2 is not None and t2 >= t1:
        return int((t2 - t1).total_seconds())
    return None


def reconcile_screenshot_rounds(extracted: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Chronologically sort screenshots and cluster them into Round 1 (Buy), 2 (Watchlist), 3 (Not interested).

    Handles:
      - Explicit per-round slots (when user dropped screenshots into Buy / Watchlist / Not interested boxes)
      - Auto-detect multi-screenshot mode (e.g. 5 screenshots across 3 rounds, where 2 screenshots share
        most raised hands because someone raised late while someone else already lowered theirs!)
      - Zero-hand reset screenshots between rounds
      - Later rounds overriding earlier rounds
      - All visible non-voting participants counted as Neutral
    """
    ordered = sorted(extracted, key=_sort_key_for_screenshot)
    round_order = ['buy', 'watchlist', 'not_interested']

    has_explicit = any(e.get('explicit_round') in round_order for e in ordered)
    clusters: List[Dict[str, Any]] = []  # [{'round': str, 'hand_keys': set, 'hands': list, 'screenshots': list}]

    if has_explicit:
        by_round: Dict[str, List[Dict[str, Any]]] = {r: [] for r in round_order}
        for e in ordered:
            slot = e.get('explicit_round') or e.get('round_hint') or 'buy'
            if slot not in by_round:
                slot = 'buy'
            e['assigned_round'] = slot
            by_round[slot].append(e)
        for r in round_order:
            hands = []
            seen = set()
            for e in by_round[r]:
                for h in e['raised_hands']:
                    k = _person_key(h)
                    if k and k not in seen:
                        seen.add(k)
                        hands.append(h)
            clusters.append({'round': r, 'hand_keys': seen, 'hands': hands, 'screenshots': by_round[r]})
    else:
        # Smart auto-detection across chronologically ordered screenshots
        saw_reset_zero = False
        for e in ordered:
            cur_hands = e['raised_hands']
            cur_keys = {_person_key(h) for h in cur_hands if _person_key(h)}
            hint = e.get('round_hint')

            if not cur_keys:
                # Zero raised hands: either pre-vote attendee list or moderator reset between rounds
                if clusters:
                    saw_reset_zero = True
                e['assigned_round'] = 'reset_or_attendees'
                continue

            if not clusters:
                target_round = hint or round_order[0]
                e['assigned_round'] = target_round
                clusters.append({
                    'round': target_round,
                    'hand_keys': set(cur_keys),
                    'hands': list(cur_hands),
                    'screenshots': [e],
                })
                saw_reset_zero = False
                continue

            last = clusters[-1]
            # Explicit in-image round hint wins if it names a different valid round
            if hint and hint != last['round']:
                e['assigned_round'] = hint
                existing_cluster = next((c for c in clusters if c['round'] == hint), None)
                if existing_cluster:
                    for h in cur_hands:
                        k = _person_key(h)
                        if k and k not in existing_cluster['hand_keys']:
                            existing_cluster['hand_keys'].add(k)
                            existing_cluster['hands'].append(h)
                    existing_cluster['screenshots'].append(e)
                else:
                    clusters.append({
                        'round': hint,
                        'hand_keys': set(cur_keys),
                        'hands': list(cur_hands),
                        'screenshots': [e],
                    })
                saw_reset_zero = False
                continue

            # Compare raised-hand similarity against the active round's cumulative hands AND last screenshot
            last_shot_keys = {_person_key(h) for h in last['screenshots'][-1]['raised_hands'] if _person_key(h)}
            inter_cum = len(cur_keys & last['hand_keys'])
            inter_prev = len(cur_keys & last_shot_keys)
            jaccard_cum = inter_cum / max(1, len(cur_keys | last['hand_keys']))
            jaccard_prev = inter_prev / max(1, len(cur_keys | last_shot_keys))
            best_jaccard = max(jaccard_cum, jaccard_prev)
            overlap_prev = inter_prev / max(1, min(len(cur_keys), len(last_shot_keys)))
            gap_s = _seconds_gap(last['screenshots'][-1], e)

            # Continuation of the SAME round if:
            #  - we're already on Round 3 ('not_interested'), OR
            #  - no zero-hand reset happened between them AND:
            #      * strong Jaccard similarity (>= 0.40), OR
            #      * at least 2 shared hands with >= 0.50 overlap (late joiners / early lowers), OR
            #      * very quick follow-up (<= 15s) with shared hand(s) and >= 0.30 Jaccard.
            # This cleanly distinguishes "late voter in Buy" from "1 person overrode Buy in Watchlist"!
            can_advance = len(clusters) < len(round_order)
            same_round = (
                not can_advance
                or (
                    not saw_reset_zero
                    and (
                        best_jaccard >= 0.40
                        or (inter_prev >= 2 and overlap_prev >= 0.50 and (gap_s is None or gap_s <= 45))
                        or (gap_s is not None and gap_s <= 15 and best_jaccard >= 0.30)
                    )
                )
            )

            if same_round:
                e['assigned_round'] = last['round']
                for h in cur_hands:
                    k = _person_key(h)
                    if k and k not in last['hand_keys']:
                        last['hand_keys'].add(k)
                        last['hands'].append(h)
                last['screenshots'].append(e)
                saw_reset_zero = False
            else:
                # Advance to next round in buy -> watchlist -> not_interested
                used = {c['round'] for c in clusters}
                next_round = next((r for r in round_order if r not in used), 'not_interested')
                e['assigned_round'] = next_round
                clusters.append({
                    'round': next_round,
                    'hand_keys': set(cur_keys),
                    'hands': list(cur_hands),
                    'screenshots': [e],
                })
                saw_reset_zero = False

    by_round_hands: Dict[str, List[Dict[str, str]]] = {r: [] for r in round_order}
    for c in clusters:
        r = c['round']
        if r in by_round_hands:
            seen = {_person_key(h) for h in by_round_hands[r]}
            for h in c['hands']:
                k = _person_key(h)
                if k and k not in seen:
                    seen.add(k)
                    by_round_hands[r].append(h)

    all_attendees: List[Dict[str, str]] = []
    seen_att = set()
    for e in ordered:
        for p in e['all_participants']:
            k = _person_key(p)
            if k and k not in seen_att:
                seen_att.add(k)
                all_attendees.append(p)

    screenshots_summary = [
        {
            'filename': e['filename'],
            'platform_timestamp': e.get('platform_timestamp'),
            'file_timestamp': e['file_ts'].isoformat() if e.get('file_ts') else None,
            'assigned_round': e.get('assigned_round', 'unknown'),
            'raised_count': len(e['raised_hands']),
            'participants_count': len(e['all_participants']),
            'notes': e.get('notes', ''),
        }
        for e in ordered
    ]

    return {
        'buy': by_round_hands['buy'],
        'watchlist': by_round_hands['watchlist'],
        'not_interested': by_round_hands['not_interested'],
        'attendees': all_attendees,
        'screenshots': screenshots_summary,
    }


def process_screenshot_batch(
    batch_id: int,
    prepared_items: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Run vision extraction, round clustering, vote upsert, and AI identity matching."""
    batch = db.session.get(VotingCaptureBatch, batch_id)
    if batch is None:
        return {'error': 'batch not found'}
    proposal = db.session.get(Proposal, batch.recommendation_id)
    if proposal is None:
        batch.status = 'error'
        batch.error_message = 'Proposal no longer exists'
        batch.completed_at = datetime.utcnow()
        db.session.commit()
        return {'error': batch.error_message}

    try:
        extracted: List[Dict[str, Any]] = []
        for start in range(0, len(prepared_items), VISION_CHUNK_SIZE):
            chunk = prepared_items[start:start + VISION_CHUNK_SIZE]
            extracted.extend(_extract_screenshots_chunk(chunk))

        reconciled = reconcile_screenshot_rounds(extracted)
        applied = apply_meeting_rounds(
            proposal,
            buy_voters=reconciled['buy'],
            watchlist_voters=reconciled['watchlist'],
            not_interested_voters=reconciled['not_interested'],
            attendees=reconciled['attendees'],
            source='screenshot',
            actor_id=batch.created_by,
        )

        # Immediately resolve any unmatched screenshot names with verxl-fast (we're already async!)
        ai_stats = {'resolved': 0, 'suggested': 0}
        if applied['pending_unassigned_ids']:
            ai_stats = run_ai_identity_batch(applied['pending_unassigned_ids'], use_slow=False)

        batch.status = 'completed'
        batch.completed_at = datetime.utcnow()
        batch.summary = {
            'screenshots': reconciled['screenshots'],
            'round_counts': {
                'buy': len(reconciled['buy']),
                'watchlist': len(reconciled['watchlist']),
                'not_interested': len(reconciled['not_interested']),
                'attendees': len(reconciled['attendees']),
            },
            'overrides': applied['overrides'],
            'matched_deterministic': applied['matched'],
            'ai_identity': ai_stats,
        }
        db.session.commit()
        return batch.summary
    except Exception as exc:
        logger.exception('Screenshot batch %s failed', batch_id)
        db.session.rollback()
        batch = db.session.get(VotingCaptureBatch, batch_id)
        if batch is not None:
            batch.status = 'error'
            batch.error_message = str(exc)[:500]
            batch.completed_at = datetime.utcnow()
            db.session.commit()
        return {'error': str(exc)}


def start_screenshot_batch_async(
    app,
    proposal_id: int,
    actor_id: int,
    uploaded_items: List[Tuple[str, bytes, Optional[str]]],
) -> VotingCaptureBatch:
    """Validate/preprocess images fast, create VotingCaptureBatch, and run verxl-visual asynchronously.

    ``uploaded_items`` is a list of ``(filename, raw_bytes, explicit_round_or_None)``.
    """
    if not uploaded_items:
        raise ValueError('No screenshots provided')
    if len(uploaded_items) > MAX_SCREENSHOTS_PER_BATCH:
        raise ValueError(f'Maximum {MAX_SCREENSHOTS_PER_BATCH} screenshots per upload')

    prepared = []
    for idx, (filename, raw_bytes, explicit_round) in enumerate(uploaded_items):
        if not raw_bytes:
            continue
        data_uri = prepare_image_data_uri(raw_bytes)
        file_ts = parse_filename_timestamp(filename) or parse_exif_timestamp(raw_bytes)
        prepared.append({
            'upload_index': idx,
            'filename': (filename or f'screenshot-{idx + 1}.png')[:200],
            'explicit_round': explicit_round if explicit_round in ('buy', 'watchlist', 'not_interested') else None,
            'file_ts': file_ts,
            'data_uri': data_uri,
        })
    if not prepared:
        raise ValueError('No readable screenshot images found')

    batch = VotingCaptureBatch(
        recommendation_id=proposal_id,
        source='screenshot',
        status='processing',
        created_by=actor_id,
        summary={'total_screenshots': len(prepared)},
    )
    db.session.add(batch)
    db.session.commit()
    batch_id = batch.id

    if app.config.get('TESTING'):
        # Synchronous in unit tests (with mocked visual model) so tests are deterministic.
        process_screenshot_batch(batch_id, prepared)
        db.session.refresh(batch)
        return batch

    def _worker():
        with app.app_context():
            process_screenshot_batch(batch_id, prepared)

    thread = threading.Thread(target=_worker, daemon=True, name=f'voting-screens-{batch_id}')
    thread.start()
    return batch
