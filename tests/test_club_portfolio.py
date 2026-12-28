"""Club holdings import from the standard portfolio workbook. Synthetic data only: the repo is public."""
import io
from datetime import date, timedelta
from uuid import uuid4

import pytest
from flask import g
from openpyxl import Workbook

from app import create_app
from app.extensions import db
from app.models import (ActivityLog, Analysis, ClubPortfolioSnapshot, Company, PortfolioPurchase,
                        PortfolioPurchaseCosts, User)
from app.utils.club_portfolio import ImportError_, import_snapshot, parse_workbook


def workbook(as_of='01.02.2030', cash=1000, rows=None, formulas_only=False, header_ks='Ks před'):
    wb = Workbook()
    wb.active.title = 'Dashboard'
    ws = wb.create_sheet('Pozice')
    ws['A1'] = f'Pozice portfolia k {as_of}'
    ws['A5'] = 'Hotovost před obchody (CZK)'; ws['D5'] = cash
    ws['A6'] = 'EUR -> CZK'; ws['D6'] = 25
    ws['A7'] = 'USD -> CZK'; ws['D7'] = 20
    headers = ['#', 'Ticker', 'Název', 'Sektor', 'Země', 'Měna', header_ks, 'Obchod\n(ks)', 'Ks po',
               'Poř. cena\npřed (lok.)', 'Cena obchodu\n(lok.)', 'Tržní cena\n(lok.)', 'FX',
               'Náklad celkem\n(CZK)', 'Tržní hodnota\n(CZK)']
    for col, text in enumerate(headers, 1):
        ws.cell(13, col, text)
    rows = rows or [('TSTA', 'Test A', 'USD', 10, 5.0, 6.0), ('TSTB', 'Test B', 'EUR', 4, 10.0, 8.0)]
    for i, (ticker, name, ccy, shares, avg, price) in enumerate(rows):
        r = 14 + i
        values = [i + 1, ticker, name, 'Financials', 'US', ccy, shares, 0, f'=G{r}+H{r}', avg, None, price,
                  20 if ccy == 'USD' else 25,
                  None if formulas_only else shares * avg * (20 if ccy == 'USD' else 25),
                  None if formulas_only else shares * price * (20 if ccy == 'USD' else 25)]
        for col, v in enumerate(values, 1):
            ws.cell(r, col, v)
    ws['L40'] = 'Hotovost (CZK)'; ws['O40'] = '=D5'
    buffer = io.BytesIO(); wb.save(buffer); buffer.seek(0)
    return buffer


def test_parse_standard_layout_recomputes_without_cached_values():
    parsed = parse_workbook(workbook(formulas_only=True), use_llm=False)
    assert parsed['as_of'] == date(2030, 2, 1)
    assert parsed['cash'] == 1000 and parsed['fx'] == {'EUR': 25.0, 'USD': 20.0}
    a, b = parsed['positions']
    assert (a['ticker'], float(a['shares']), float(a['avg_price']), float(a['cost_czk']), float(a['market_value_czk'])) == \
        ('TSTA', 10, 5, 1000, 1200)
    assert float(b['cost_czk']) == 1000 and float(b['market_value_czk']) == 800


def test_parse_rejects_unknown_layout_and_duplicates():
    with pytest.raises(ImportError_):
        parse_workbook(workbook(header_ks='Whatever'), use_llm=False)
    with pytest.raises(ImportError_):
        parse_workbook(workbook(rows=[('DUP', 'x', 'USD', 1, 1, 1), ('DUP', 'y', 'USD', 1, 1, 1)]), use_llm=False)
    with pytest.raises(ImportError_):
        parse_workbook(io.BytesIO(b'not a workbook'), use_llm=False)


@pytest.fixture()
def portfolio_case():
    app = create_app(); app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)

    @app.before_request
    def clear_test_login():
        g.pop('_login_user', None)
    with app.app_context():
        tag = uuid4().hex[:8]
        admin = User(email=f'admin-{tag}@example.com', full_name='Admin', is_admin=True, is_active=True)
        member = User(email=f'member-{tag}@example.com', full_name='Member', is_active=True)
        company = Company(name=f'Test A {tag}', ticker_symbol='TSTA')
        db.session.add_all([admin, member, company]); db.session.flush()
        analysis = Analysis(company_id=company.id, status='Portfolio', analysis_date=date.today() - timedelta(days=30))
        db.session.add(analysis); db.session.flush()
        purchase = PortfolioPurchase(analysis_id=analysis.id, purchase_date=date.today() - timedelta(days=20), added_by=admin.id)
        db.session.add(purchase); db.session.commit()
        yield app, admin, member, purchase
        for s in ClubPortfolioSnapshot.query.filter(ClubPortfolioSnapshot.as_of >= date(2030, 1, 1)).all():
            db.session.delete(s)
        PortfolioPurchaseCosts.query.filter_by(purchase_id=purchase.id).delete()
        db.session.delete(purchase); db.session.delete(analysis); db.session.delete(company)
        ActivityLog.query.filter(ActivityLog.user_id.in_([admin.id, member.id])).delete()
        db.session.delete(admin); db.session.delete(member)
        db.session.commit()


def login(app, user):
    client = app.test_client()
    with client.session_transaction() as s:
        s['_user_id'] = str(user.id); s['_fresh'] = True
    g.pop('_login_user', None)
    return client


def test_upload_keeps_history_and_fills_missing_purchase_price(portfolio_case):
    app, admin, member, purchase = portfolio_case
    client = login(app, admin)
    r = client.post('/admin/club-portfolio/upload', data={'workbook': (workbook(), 'export.xlsx')},
                    content_type='multipart/form-data')
    assert r.status_code == 302
    first = ClubPortfolioSnapshot.query.filter_by(as_of=date(2030, 2, 1)).one()
    assert first.invested_czk == 2000 and first.market_value_czk == 2000 and first.nav_czk == 3000
    costs = db.session.get(PortfolioPurchaseCosts, purchase.id)
    assert float(costs.unit_price) == 5 and costs.price_currency == 'USD'

    # A later export: TSTB sold, TSTA topped up, a new position; older date stays.
    later = workbook(as_of='01.03.2030', cash=500, rows=[('TSTA', 'Test A', 'USD', 12, 5.5, 7.0),
                                                       ('TSTC', 'Test C', 'USD', 3, 10.0, 10.0)])
    summary = import_snapshot(parse_workbook(later, use_llm=False), 'b.xlsx', admin.id)
    assert summary['new'] == ['TSTC'] and summary['closed'] == ['TSTB'] and summary['changed'] == ['TSTA']
    assert ClubPortfolioSnapshot.query.filter(ClubPortfolioSnapshot.as_of >= date(2030, 1, 1)).count() == 2
    # An entered purchase price is never overwritten by later averages.
    assert float(db.session.get(PortfolioPurchaseCosts, purchase.id).unit_price) == 5

    # Re-uploading the same date replaces it.
    again = import_snapshot(parse_workbook(workbook(as_of='01.03.2030', cash=600), use_llm=False), 'c.xlsx', admin.id)
    assert again['replaced']
    assert ClubPortfolioSnapshot.query.filter_by(as_of=date(2030, 3, 1)).one().cash_czk == 600

    page = login(app, member).get('/analyst/overview?as_of=2030-02-01').text
    assert 'id="club-holdings"' in page and 'TSTA' in page and 'Upload export' not in page
    assert 'Upload export' in login(app, admin).get('/analyst/overview').text


def test_only_admins_upload(portfolio_case):
    app, admin, member, purchase = portfolio_case
    r = login(app, member).post('/admin/club-portfolio/upload', data={'workbook': (workbook(), 'x.xlsx')},
                                content_type='multipart/form-data')
    assert r.status_code in (302, 403)
    assert ClubPortfolioSnapshot.query.filter(ClubPortfolioSnapshot.as_of >= date(2030, 1, 1)).count() == 0


def test_latest_snapshot_marks_to_market_while_history_stays_frozen(portfolio_case):
    import json
    from app.models import CalculationSnapshot, StockPrice
    from app.utils.club_portfolio import LIVE_QUOTES_KEY, snapshot_view

    app, admin, member, purchase = portfolio_case
    with app.app_context():
        import_snapshot(parse_workbook(workbook(as_of='01.02.2030', cash=1000), use_llm=False), 'a.xlsx', admin.id)
        import_snapshot(parse_workbook(workbook(as_of='01.03.2030', cash=1000), use_llm=False), 'b.xlsx', admin.id)

        comp = Company.query.filter_by(ticker_symbol='TSTA').first()
        db.session.add(StockPrice(company_id=comp.id, date=date(2030, 3, 15), close_price=9.0))
        row = db.session.get(CalculationSnapshot, LIVE_QUOTES_KEY) or CalculationSnapshot(key=LIVE_QUOTES_KEY)
        row.payload = json.dumps({
            'quotes': {'TSTB': {'price': 12.0, 'date': '2030-03-16'}},
            'fx': {'USD': 22.0, 'EUR': 26.0},
            'fx_date': '2030-03-16',
        })
        db.session.add(row)
        db.session.commit()

        latest, prev, _dates = snapshot_view()
        assert latest.prices_as_of == date(2030, 3, 16)
        by_t = {p.ticker: p for p in latest.positions}
        assert float(by_t['TSTA'].market_price) == 9.0
        assert float(by_t['TSTA'].market_value_czk) == pytest.approx(10 * 9.0 * 22.0)
        assert float(by_t['TSTB'].market_price) == 12.0
        assert float(by_t['TSTB'].market_value_czk) == pytest.approx(4 * 12.0 * 26.0)
        assert latest.nav_czk == pytest.approx(1000 + 1980 + 1248)

        # Historical snapshot remains frozen at workbook values
        hist, _, _ = snapshot_view(date(2030, 2, 1))
        assert hist.prices_as_of is None
        assert hist.nav_czk == 3000

        # Cleanup
        StockPrice.query.filter(StockPrice.company_id == comp.id, StockPrice.date == date(2030, 3, 15)).delete()
        CalculationSnapshot.query.filter_by(key=LIVE_QUOTES_KEY).delete()
        db.session.commit()
