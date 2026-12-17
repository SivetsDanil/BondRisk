"""Store completed trading days. Prices and currency rates share the same archive date."""
import json
from contextlib import closing
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from . import catalog, moex
from .risk import Bond


DAYS = 30
STARTER_ARCHIVE = Path(__file__).with_name('data') / 'moex-2026-12-16.sqlite3'


def window(today):
    return (today - timedelta(days=DAYS)).isoformat(), (today - timedelta(days=1)).isoformat()


def seed_empty_archive(path):
    """Populate only an empty local archive, including after a failed first sync."""
    if not STARTER_ARCHIVE.is_file():
        return
    today = moex.today()
    dates = window(today)
    tables = ('currencies', 'bonds', 'archive_days', 'bond_prices', 'exchange_rates')
    with closing(catalog.connect(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        if any(db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone() for table in tables):
            return
        db.execute('ATTACH DATABASE ? AS seed', (str(STARTER_ARCHIVE),))
        if not db.execute('SELECT 1 FROM seed.bond_prices WHERE trade_date BETWEEN ? AND ? LIMIT 1',
                          dates).fetchone():
            return
        for table in tables:
            db.execute(f'INSERT INTO main.{table} SELECT * FROM seed.{table}')
        # Foreign keys remove prices and rates outside the current window.
        db.execute('DELETE FROM main.archive_days WHERE market_date NOT BETWEEN ? AND ?', dates)
        db.execute('DELETE FROM main.bonds WHERE maturity_date <= ?', (today.isoformat(),))


def completed_days(path, today):
    with closing(catalog.connect(path)) as db:
        return {r[0] for r in db.execute('''
            SELECT market_date FROM archive_days
            WHERE rates_complete = 1 AND market_date BETWEEN ? AND ?
        ''', window(today))}


def update_reference(db, reference, today):
    # The current board list, unlike one day's trades, includes issues with no transactions.
    db.execute('DELETE FROM archive_days WHERE market_date NOT BETWEEN ? AND ?', window(today))
    db.execute('CREATE TEMP TABLE active_issues (isin TEXT PRIMARY KEY)')
    db.executemany('INSERT INTO active_issues VALUES (:isin)', reference.values())
    db.execute('DELETE FROM bonds WHERE isin NOT IN (SELECT isin FROM active_issues) OR maturity_date <= ?',
               (today.isoformat(),))
    db.executemany('INSERT OR IGNORE INTO currencies VALUES (:currency, :currency)', reference.values())
    db.executemany('''
        INSERT INTO bonds (isin, secid, name, currency, maturity_date, coupon_period)
        VALUES (:isin, :secid, :name, :currency, :maturity_date, :coupon_period)
        ON CONFLICT(isin) DO UPDATE SET
            secid=excluded.secid, name=excluded.name, currency=excluded.currency,
            maturity_date=excluded.maturity_date, coupon_period=excluded.coupon_period,
            schedule=CASE WHEN bonds.maturity_date = excluded.maturity_date
                          AND bonds.secid = excluded.secid THEN bonds.schedule END
    ''', reference.values())


def save_day(path, today, trade_date, prices, rates_data, source, reference=None):
    """Only publish a whole verified page set. Network calls are outside the transaction."""
    stamp = trade_date.isoformat()
    actual, rates, names = rates_data or (trade_date, {'RUB': Decimal(1)}, {'RUB': 'Российский рубль'})
    with closing(catalog.connect(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        if not prices and db.execute('SELECT 1 FROM bond_prices WHERE trade_date=?', (stamp,)).fetchone():
            raise moex.IssUnavailable(f'ИСС вернул пустой ответ за {trade_date:%d.%m.%Y}. Старые цены сохранены.')
        if reference is not None:
            update_reference(db, reference, today)
        db.execute('''
            INSERT INTO archive_days VALUES (?, 1, ?, ?)
            ON CONFLICT(market_date) DO UPDATE SET revision=revision+1, source=excluded.source,
                rates_complete=excluded.rates_complete
        ''', (stamp, source, rates_data is not None))
        db.executemany('''
            INSERT INTO currencies VALUES (?, ?) ON CONFLICT(code) DO UPDATE SET name=excluded.name
        ''', names.items())
        if rates_data is not None:
            db.execute('DELETE FROM exchange_rates WHERE market_date=?', (stamp,))
        db.executemany('''
            INSERT OR REPLACE INTO exchange_rates (currency, market_date, fx_date, fx_to_rub) VALUES (?, ?, ?, ?)
        ''', [(code, stamp, stamp if code == 'RUB' else actual.isoformat(), str(fx)) for code, fx in rates.items()])
        db.execute('DELETE FROM bond_prices WHERE trade_date=?', (stamp,))
        db.executemany('''
            INSERT INTO bond_prices
                (isin, trade_date, face_value, quote_percent, accrued, settlement_currency, coupon_type, issue)
            VALUES (:isin, :trade_date, :face_value, :quote_percent, :accrued, :settlement_currency, :coupon_type, :issue)
        ''', ({**p, 'trade_date': stamp} for p in prices))


def missing_schedules(path):
    with closing(catalog.connect(path)) as db:
        return db.execute('''
            SELECT DISTINCT b.secid FROM bonds b JOIN bond_prices p ON p.isin=b.isin
            WHERE b.schedule IS NULL AND p.coupon_type='fixed' AND p.issue IS NULL ORDER BY b.secid
        ''').fetchall()


def save_schedule(path, secid, schedule):
    with closing(catalog.connect(path)) as db, db:
        db.execute('UPDATE bonds SET schedule=? WHERE secid=?',
                   (json.dumps(schedule, ensure_ascii=False, default=str), secid))


def dates(db):
    today = moex.today()
    return [r[0] for r in db.execute('''
        SELECT DISTINCT p.trade_date FROM bond_prices p JOIN bonds b ON b.isin=p.isin
        WHERE p.trade_date BETWEEN ? AND ? AND b.maturity_date > ? ORDER BY p.trade_date DESC
    ''', (*window(today), today.isoformat()))]


def snapshot(db, stamp):
    return dict(db.execute('SELECT market_date, revision, source FROM archive_days WHERE market_date=?',
                           (stamp,)).fetchone())


def issue(row):
    if row['issue']:
        return row['issue']
    if not row['fx_to_rub']:
        return f"Нет курса ЦБ для {row['currency']} на этот день."
    if row['coupon_type'] == 'fixed' and not row['schedule']:
        return 'График выплат ещё не загружен. Дождитесь окончания обновления или повторите его.'
    return None


DAILY_ROWS = '''
    SELECT b.isin, b.name, b.currency, b.maturity_date, b.coupon_period,
           b.schedule, p.coupon_type, p.trade_date, p.face_value,
           p.quote_percent, p.accrued, p.settlement_currency, p.issue, r.fx_date, r.fx_to_rub
    FROM bond_prices p JOIN bonds b ON b.isin=p.isin
    LEFT JOIN exchange_rates r ON r.currency=b.currency AND r.market_date=p.trade_date
    WHERE p.trade_date=? AND b.maturity_date>?
'''


def list_bonds(db, stamp):
    sql = DAILY_ROWS + ' ORDER BY b.name, b.isin'
    settlement = moex.day(stamp)
    for row in db.execute(sql, (stamp, moex.today().isoformat())):
        problem = issue(row)
        if not problem and row['coupon_type'] == 'fixed':
            try:
                moex.cash_flows(row, settlement)
            except moex.IncompleteMarketData as error:
                problem = str(error)
        yield {
            'isin': row['isin'], 'name': row['name'], 'currency': row['currency'],
            'quote_percent': row['quote_percent'], 'maturity_date': row['maturity_date'],
            'coupon_type': row['coupon_type'], 'available': not problem, 'issue': problem,
        }


def quote(db, snapshot, isin, *, price_only=False):
    stamp = snapshot['market_date']
    sql = DAILY_ROWS + ' AND b.isin=?'
    row = db.execute(sql, (stamp, moex.today().isoformat(), isin)).fetchone()
    if not row:
        raise moex.BondNotFound(f'Выпуска {isin} нет в справочнике за выбранный день.')
    if not row['quote_percent']:
        raise moex.IncompleteMarketData(row['issue'])
    prev = db.execute('''
        SELECT quote_percent FROM bond_prices
        WHERE isin=? AND trade_date>=? AND trade_date<? AND quote_percent IS NOT NULL
        ORDER BY trade_date DESC LIMIT 1
    ''', (isin, window(moex.today())[0], stamp)).fetchone()
    price = Decimal(row['quote_percent'])
    metadata = {'quote_date': stamp, 'quote_time': None, 'quote_type': 'close',
                'change_pp': str(price - Decimal(prev[0])) if prev else None}
    if price_only:
        return {'isin': isin, 'name': row['name'], 'quote_percent': str(price), **metadata}
    problem = issue(row)
    if problem:
        raise moex.IncompleteMarketData(problem)
    terms = {}
    if row['coupon_type'] == 'floating':
        terms['payments_per_year'] = round(365 / row['coupon_period'])
    else:
        settlement = moex.day(stamp)
        flows, dirty_price = moex.cash_flows(row, settlement)
        terms['modified_duration'], terms['convexity'] = moex.fixed_risk(flows, settlement, dirty_price)
    bond = Bond(isin, row['name'], row['currency'], Decimal(row['face_value']), price, Decimal(row['fx_to_rub']),
                row['coupon_type'], source=snapshot['source'], **terms)
    return {'instrument': catalog.encode_bond(bond), **metadata,
            'fx_date': row['fx_date'] if row['currency'] != 'RUB' else None}
