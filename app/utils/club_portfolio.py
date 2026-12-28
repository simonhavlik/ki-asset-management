"""Club holdings from the standard portfolio workbook (the broker-export based "Pozice" sheet).

Each upload becomes a snapshot for the workbook's as-of date. Re-uploading the same
date replaces that snapshot (a correction); other dates are kept, so the history of
past states survives. The layout is matched by header names, not cell addresses, and
an LLM is only asked to map headers when the names cannot be recognised.
"""
import json
import logging
import re
import unicodedata
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from ..extensions import db
from ..models import (CalculationSnapshot, ClubPortfolioPosition, ClubPortfolioSnapshot, Company,
                      PortfolioPurchase, PortfolioPurchaseCosts, StockPrice)

logger = logging.getLogger(__name__)
LIVE_QUOTES_KEY = 'club-holdings-live-quotes'

SHEET_HINTS = ('pozice', 'positions', 'holdings', 'portfolio')
# canonical field -> accepted header spellings (normalised: no accents, lower case, single spaces)
FIELDS = {
    'ticker': ['ticker', 'symbol'],
    'name': ['nazev', 'name', 'company', 'spolecnost'],
    'sector': ['sektor', 'sector'],
    'country': ['zeme', 'country'],
    'currency': ['mena', 'currency', 'ccy'],
    'shares': ['ks pred', 'ks', 'pocet ks', 'shares', 'quantity', 'mnozstvi', 'pocet'],
    'avg_price': ['por. cena pred (lok.)', 'por. cena pred', 'por. cena (lok.)', 'por. cena', 'porizovaci cena',
                  'nakupni cena', 'avg price', 'average price', 'purchase price', 'cost price'],
    'market_price': ['trzni cena (lok.)', 'trzni cena', 'market price', 'last price', 'price', 'kurz'],
    'fx': ['fx', 'fx rate', 'kurz meny'],
    'cost_czk': ['naklad celkem (czk)', 'naklad (czk)', 'cost (czk)', 'cost czk', 'investovano (czk)'],
    'market_value_czk': ['trzni hodnota (czk)', 'market value (czk)', 'market value czk'],
}
REQUIRED = ('ticker', 'shares', 'avg_price', 'market_price', 'currency')
CASH_LABELS = ('hotovost pred obchody (czk)', 'hotovost (czk)', 'cash (czk)', 'hotovost', 'cash')
DATE_RE = re.compile(r'(\d{1,2})\.\s?(\d{1,2})\.\s?(\d{4})')
FX_RE = re.compile(r'^([a-z]{3})\s*(?:->|→|/)\s*czk$')


class ImportError_(ValueError):
    pass


def _norm(value):
    text = unicodedata.normalize('NFKD', str(value or '')).encode('ascii', 'ignore').decode()
    return ' '.join(text.lower().replace('\n', ' ').split())


def _num(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        return Decimal(str(value))
    text = str(value).strip().replace('\xa0', '').replace(' ', '').replace(',', '.')
    try:
        return Decimal(text) if text else None
    except InvalidOperation:
        return None


def _pick_sheet(workbook):
    for hint in SHEET_HINTS:
        for ws in workbook.worksheets:
            if _norm(ws.title) == hint:
                return ws
    for ws in workbook.worksheets:
        if any(hint in _norm(ws.title) for hint in SHEET_HINTS):
            return ws
    return workbook.worksheets[0]


def _match_headers(cells):
    """{field: column index} from one header row, by name."""
    names = [_norm(c) for c in cells]
    found = {}
    for field, spellings in FIELDS.items():
        for spelling in spellings:  # earlier spellings win (e.g. "Ks před" before "Ks po")
            if spelling in names:
                found[field] = names.index(spelling)
                break
    return found


def _llm_headers(cells):
    """Ask the configured LLM to map unrecognised headers. Returns {} when unavailable."""
    try:
        from .llm_provider import complete
    except Exception:
        return {}
    headers = [str(c) if c is not None else '' for c in cells]
    prompt = ('Map these spreadsheet column headers of a stock portfolio to the fields '
              f'{list(FIELDS)}. Reply with JSON only: {{"field": column_index}} using 0-based indexes, '
              'omitting fields that have no column. "shares" is the current number of shares held, '
              '"avg_price" the average purchase price in local currency. Headers: ' + json.dumps(headers, ensure_ascii=False))
    try:
        reply = complete([{'role': 'user', 'content': prompt}], max_tokens=300, temperature=0)
        text = reply if isinstance(reply, str) else str(reply)
        data = json.loads(text[text.index('{'):text.rindex('}') + 1])
        return {k: int(v) for k, v in data.items() if k in FIELDS and isinstance(v, int) and 0 <= v < len(headers)}
    except Exception as exc:
        logger.warning('LLM header mapping failed: %s', exc)
        return {}


def parse_workbook(stream, use_llm=True):
    """Read the standard workbook. Returns dict(as_of, cash, fx, positions=[...])."""
    from openpyxl import load_workbook
    try:
        workbook = load_workbook(stream, data_only=True, read_only=True)
    except Exception as exc:
        raise ImportError_('The file is not a readable .xlsx workbook.') from exc
    ws = _pick_sheet(workbook)
    rows = [list(r) for r in ws.iter_rows(values_only=True)]

    as_of = None
    for row in rows[:6]:
        for cell in row:
            if isinstance(cell, (datetime, date)):
                as_of = cell.date() if isinstance(cell, datetime) else cell
            elif cell and (m := DATE_RE.search(str(cell))):
                as_of = date(int(m[3]), int(m[2]), int(m[1]))
            if as_of:
                break
        if as_of:
            break

    header_index, columns = None, {}
    for i, row in enumerate(rows[:40]):
        found = _match_headers(row)
        if 'ticker' in found and len(found) > len(columns):
            header_index, columns = i, found
            if all(f in found for f in REQUIRED):
                break
    if header_index is not None and use_llm and not all(f in columns for f in REQUIRED):
        columns = {**_llm_headers(rows[header_index]), **columns}
    missing = [f for f in REQUIRED if f not in columns]
    if header_index is None or missing:
        raise ImportError_('Columns not recognised: ' + ', '.join(missing or REQUIRED) +
                           '. Use the standard workbook layout (sheet "Pozice").')

    cash, fx = None, {}
    for row in rows:
        for j, cell in enumerate(row):
            label = _norm(cell)
            if not label:
                continue
            value = next((_num(v) for v in row[j + 1:] if _num(v) is not None), None)
            if cash is None and label in CASH_LABELS and value is not None:
                cash = value
            m = FX_RE.match(label)
            if m and value is not None:
                fx[m[1].upper()] = value

    positions = []
    for row in rows[header_index + 1:]:
        get = lambda f: row[columns[f]] if f in columns and columns[f] < len(row) else None
        ticker = str(get('ticker') or '').strip().upper()
        shares = _num(get('shares'))
        if not ticker or not re.match(r'^[A-Z0-9][A-Z0-9.\-:]{0,19}$', ticker) or not shares:
            continue
        currency = str(get('currency') or 'CZK').strip().upper()[:3]
        rate = _num(get('fx')) or (Decimal(1) if currency == 'CZK' else fx.get(currency))
        avg, price = _num(get('avg_price')), _num(get('market_price'))
        # Recompute from inputs so a workbook saved without cached formula values still imports.
        cost = (shares * avg * rate) if (avg is not None and rate) else _num(get('cost_czk'))
        value = (shares * price * rate) if (price is not None and rate) else _num(get('market_value_czk'))
        positions.append(dict(ticker=ticker, name=(str(get('name')).strip() if get('name') else None),
                              sector=(str(get('sector')).strip() if get('sector') else None),
                              country=(str(get('country')).strip()[:10] if get('country') else None),
                              currency=currency, shares=shares, avg_price=avg, market_price=price,
                              fx_rate=rate, cost_czk=cost, market_value_czk=value))
    if not positions:
        raise ImportError_('No positions found under the header row.')
    if as_of is None:
        raise ImportError_('No as-of date found (expected e.g. "Pozice portfolia k 20.11.2026" in the title).')
    tickers = [p['ticker'] for p in positions]
    if len(set(tickers)) != len(tickers):
        raise ImportError_('A ticker appears twice: ' + ', '.join(sorted({t for t in tickers if tickers.count(t) > 1})))
    return dict(as_of=as_of, cash=cash or Decimal(0), fx={k: float(v) for k, v in fx.items()}, positions=positions)


def _company_for(ticker):
    exact = Company.query.filter(db.func.upper(Company.ticker_symbol) == ticker).first()
    if exact:
        return exact
    # Yahoo-style suffixes in the club's data, e.g. NLB.IL / KAP.IL for a plain broker ticker.
    return Company.query.filter(db.func.upper(Company.ticker_symbol).like(ticker + '.%')).first()


def import_snapshot(parsed, filename=None, user_id=None):
    """Store the parsed workbook. Returns a summary dict for the uploader."""
    previous = (ClubPortfolioSnapshot.query.filter(ClubPortfolioSnapshot.as_of < parsed['as_of'])
                .order_by(ClubPortfolioSnapshot.as_of.desc()).first())
    before = {p.ticker: p.shares for p in previous.positions} if previous else {}
    existing = ClubPortfolioSnapshot.query.filter_by(as_of=parsed['as_of']).first()
    replaced = existing is not None
    if existing:
        db.session.delete(existing)
        db.session.flush()
    snapshot = ClubPortfolioSnapshot(as_of=parsed['as_of'], cash_czk=parsed['cash'], fx=parsed['fx'],
                                     source_filename=(filename or '')[:255], uploaded_by=user_id)
    db.session.add(snapshot)
    unmatched, costs_filled = [], []
    for row in parsed['positions']:
        company = _company_for(row['ticker'])
        if company is None:
            unmatched.append(row['ticker'])
        snapshot.positions.append(ClubPortfolioPosition(company_id=company.id if company else None, **row))
        # Fill a purchase's missing price from the broker's average cost; never overwrite an entered one.
        if company is not None and row['avg_price'] is not None:
            purchase = (PortfolioPurchase.query.join(PortfolioPurchase.analysis)
                        .filter_by(company_id=company.id).order_by(PortfolioPurchase.purchase_date).first())
            if purchase is not None:
                costs = purchase.costs or PortfolioPurchaseCosts(purchase_id=purchase.id)
                if costs.unit_price is None:
                    costs.unit_price, costs.price_currency = row['avg_price'], row['currency']
                    db.session.add(costs)
                    costs_filled.append(row['ticker'])
    db.session.commit()
    now = {p['ticker']: p['shares'] for p in parsed['positions']}
    return dict(
        as_of=parsed['as_of'], replaced=replaced, positions=len(now), cash=float(parsed['cash']),
        new=sorted(set(now) - set(before)) if previous else [],
        closed=sorted(set(before) - set(now)),
        changed=sorted(t for t in set(now) & set(before) if now[t] != before[t]),
        unmatched=unmatched, costs_filled=costs_filled,
        previous=previous.as_of if previous else None,
    )


def refresh_club_portfolio_prices():
    """Centrally refresh latest market prices & FX rates for the latest club holdings snapshot.

    Runs only from scheduled/manual recalculation (never on page requests).
    Populates missing StockPrice rows for held companies (e.g. INTR) and caches
    live prices + FX rates in CalculationSnapshot under LIVE_QUOTES_KEY.
    """
    from .yahooquery_helper import fetch_prices

    latest = ClubPortfolioSnapshot.query.order_by(ClubPortfolioSnapshot.as_of.desc()).first()
    if latest is None or not latest.positions:
        return {'updated_quotes': 0, 'updated_fx': 0}

    end_dt = date.today()
    start_dt = min(latest.as_of, end_dt - timedelta(days=14))
    quotes = {}
    fx_rates = {}
    fx_dates = []

    for pos in latest.positions:
        company = db.session.get(Company, pos.company_id) if pos.company_id else None
        yahoo_ticker = ((company.ticker_symbol or '').strip() if company else '') or pos.ticker
        if not yahoo_ticker:
            continue
        try:
            df = fetch_prices(yahoo_ticker, start_dt, end_dt)
            if df is None or df.empty:
                continue
            df = df.dropna(subset=['close_price'])
            if df.empty:
                continue
            # Also persist recent prices to StockPrice for linked companies
            if company is not None:
                existing_dates = {
                    d for d, in db.session.query(StockPrice.date)
                    .filter(StockPrice.company_id == company.id, StockPrice.date >= start_dt).all()
                }
                for _, row in df.iterrows():
                    dt = row['Date'].date() if hasattr(row['Date'], 'date') else row['Date']
                    if dt not in existing_dates:
                        db.session.add(StockPrice(
                            company_id=company.id,
                            date=dt,
                            close_price=float(row['close_price']),
                            volume=int(row['volume']) if 'volume' in df.columns and row['volume'] == row['volume'] else None,
                        ))
                        existing_dates.add(dt)
            last_row = df.iloc[-1]
            last_dt = last_row['Date'].date() if hasattr(last_row['Date'], 'date') else last_row['Date']
            quotes[pos.ticker.upper()] = {
                'price': round(float(last_row['close_price']), 4),
                'date': last_dt.isoformat(),
            }
        except Exception as exc:
            logger.warning('Club portfolio quote refresh failed for %s (%s): %s', pos.ticker, yahoo_ticker, exc)

    currencies = sorted({(p.currency or 'CZK').upper() for p in latest.positions if (p.currency or 'CZK').upper() != 'CZK'})
    for ccy in currencies:
        fx_ticker = 'CZK=X' if ccy == 'USD' else f'{ccy}CZK=X'
        try:
            df = fetch_prices(fx_ticker, end_dt - timedelta(days=14), end_dt)
            if df is not None and not df.empty:
                df = df.dropna(subset=['close_price'])
                if not df.empty:
                    last_row = df.iloc[-1]
                    last_dt = last_row['Date'].date() if hasattr(last_row['Date'], 'date') else last_row['Date']
                    fx_rates[ccy] = round(float(last_row['close_price']), 4)
                    fx_dates.append(last_dt.isoformat())
        except Exception as exc:
            logger.warning('Club portfolio FX refresh failed for %s (%s): %s', ccy, fx_ticker, exc)

    if quotes or fx_rates:
        row = db.session.get(CalculationSnapshot, LIVE_QUOTES_KEY)
        if row is None:
            row = CalculationSnapshot(key=LIVE_QUOTES_KEY)
            db.session.add(row)
        payload = {
            'quotes': quotes,
            'fx': fx_rates,
            'fx_date': max(fx_dates) if fx_dates else end_dt.isoformat(),
        }
        row.payload = json.dumps(payload, allow_nan=False)
        row.cached_at = datetime.utcnow()
    db.session.commit()
    return {'updated_quotes': len(quotes), 'updated_fx': len(fx_rates)}


def _mark_to_market(snapshot):
    """Return an in-memory mark-to-market view of the latest snapshot using cached DB prices & FX."""
    live_payload = {}
    snap_row = db.session.get(CalculationSnapshot, LIVE_QUOTES_KEY)
    if snap_row and snap_row.payload:
        try:
            live_payload = json.loads(snap_row.payload)
        except (ValueError, TypeError):
            live_payload = {}

    live_quotes = live_payload.get('quotes') or {}
    live_fx = live_payload.get('fx') or {}
    fx_date_raw = live_payload.get('fx_date')
    try:
        fx_date = date.fromisoformat(fx_date_raw) if fx_date_raw else None
    except ValueError:
        fx_date = None

    use_live_fx = bool(live_fx and fx_date and fx_date > snapshot.as_of)
    merged_fx = dict(snapshot.fx or {})
    if use_live_fx:
        for ccy, rate in live_fx.items():
            if rate and float(rate) > 0:
                merged_fx[ccy.upper()] = float(rate)

    company_ids = [p.company_id for p in snapshot.positions if p.company_id]
    latest_sp = {}
    if company_ids:
        subq = db.session.query(
            StockPrice.company_id,
            db.func.max(StockPrice.date).label('max_dt')
        ).filter(
            StockPrice.company_id.in_(company_ids)
        ).group_by(StockPrice.company_id).subquery()
        for sp in db.session.query(StockPrice).join(
            subq, (subq.c.company_id == StockPrice.company_id) & (subq.c.max_dt == StockPrice.date)
        ).all():
            latest_sp[sp.company_id] = (sp.date, float(sp.close_price))

    price_dates = []
    positions_view = []
    for p in snapshot.positions:
        mkt_price = float(p.market_price) if p.market_price is not None else None
        best_dt = None

        # Candidate 1: latest StockPrice for linked company
        if p.company_id and p.company_id in latest_sp:
            sp_dt, sp_px = latest_sp[p.company_id]
            if sp_dt > snapshot.as_of and sp_px > 0:
                mkt_price = sp_px
                best_dt = sp_dt

        # Candidate 2: cached live quote snapshot (handles tickers like INTR or newer quotes)
        q = live_quotes.get((p.ticker or '').upper())
        if isinstance(q, dict) and q.get('price') and q.get('date'):
            try:
                q_dt = date.fromisoformat(q['date'])
                q_px = float(q['price'])
                if q_dt > snapshot.as_of and q_px > 0 and (best_dt is None or q_dt >= best_dt):
                    mkt_price = q_px
                    best_dt = q_dt
            except (ValueError, TypeError):
                pass

        if best_dt is not None:
            price_dates.append(best_dt)

        ccy = (p.currency or 'CZK').upper()
        fx_rate = 1.0 if ccy == 'CZK' else float(merged_fx.get(ccy) or p.fx_rate or 1.0)
        shares = float(p.shares)
        avg_price = float(p.avg_price) if p.avg_price is not None else None
        cost_czk = float(p.cost_czk) if p.cost_czk is not None else (
            shares * avg_price * float(p.fx_rate or fx_rate) if avg_price is not None else 0.0
        )
        if best_dt is not None or use_live_fx:
            mv_czk = shares * mkt_price * fx_rate if mkt_price is not None else float(p.market_value_czk or 0.0)
        else:
            mv_czk = float(p.market_value_czk or 0.0)
        ret_pct = ((mkt_price / avg_price) - 1.0) * 100.0 if (avg_price and mkt_price is not None) else None

        positions_view.append(SimpleNamespace(
            ticker=p.ticker,
            name=p.name,
            sector=p.sector,
            country=p.country,
            currency=p.currency,
            shares=p.shares,
            avg_price=p.avg_price,
            market_price=Decimal(str(round(mkt_price, 4))) if mkt_price is not None else p.market_price,
            fx_rate=Decimal(str(round(fx_rate, 6))),
            cost_czk=Decimal(str(round(cost_czk, 2))),
            market_value_czk=Decimal(str(round(mv_czk, 2))),
            return_pct=ret_pct,
        ))

    if not price_dates and not use_live_fx:
        snapshot.prices_as_of = None
        return snapshot

    invested = sum(float(p.cost_czk or 0) for p in positions_view)
    mv_total = sum(float(p.market_value_czk or 0) for p in positions_view)
    cash = float(snapshot.cash_czk or 0)
    prices_as_of = max(price_dates) if price_dates else fx_date
    return SimpleNamespace(
        as_of=snapshot.as_of,
        prices_as_of=prices_as_of,
        cash_czk=snapshot.cash_czk,
        fx=merged_fx,
        positions=positions_view,
        invested_czk=invested,
        market_value_czk=mv_total,
        nav_czk=mv_total + cash,
    )


def snapshot_view(as_of=None):
    """(snapshot, previous snapshot, all dates) for the overview; (None, None, []) before the first upload."""
    dates = [d for d, in db.session.query(ClubPortfolioSnapshot.as_of).order_by(ClubPortfolioSnapshot.as_of.desc())]
    if not dates:
        return None, None, []
    chosen = as_of if as_of in dates else dates[0]
    snapshot = ClubPortfolioSnapshot.query.filter_by(as_of=chosen).first()
    previous = (ClubPortfolioSnapshot.query.filter(ClubPortfolioSnapshot.as_of < chosen)
                .order_by(ClubPortfolioSnapshot.as_of.desc()).first())
    if snapshot is not None and chosen == dates[0]:
        snapshot = _mark_to_market(snapshot)
    elif snapshot is not None:
        snapshot.prices_as_of = None
    return snapshot, previous, dates
