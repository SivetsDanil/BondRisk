import json
import re
import socket
import ssl
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from math import fsum
from urllib.parse import quote, urlencode
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

from .market import cbr_rates
from .risk import Bond, InputError, is_valid_isin, normalize_isin


ISS = 'https://iss.moex.com/iss'
MOSCOW = timezone(timedelta(hours=3))
RUBLE_CODES = {'SUR', 'RUR', 'RUB'}
EXAMPLES = (
    {'isin': 'RU000A1038V6', 'name': 'ОФЗ 26238'},
    {'isin': 'RU000A106Z61', 'name': 'ОФЗ 29025'},
)


class IssUnavailable(Exception):
    pass


class BondNotFound(InputError):
    pass


class IncompleteMarketData(InputError):
    pass


def fetch_iss(path, **params):
    query = urlencode({'iss.meta': 'off', **params})
    try:
        with urlopen(f'{ISS}{path}?{query}', timeout=6) as response:
            data = response.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError('слишком большой ответ')
        return json.loads(data, parse_float=Decimal)
    except HTTPError as error:
        if error.code == 404:
            raise BondNotFound('ИСС не нашёл данные для этой облигации.') from error
        raise IssUnavailable(f'ИСС Московской биржи вернул ошибку HTTP {error.code}.') from error
    except OSError as error:
        cause = error.reason if isinstance(error, URLError) else error
        if isinstance(cause, (TimeoutError, socket.timeout)):
            message = 'ИСС Московской биржи не ответил вовремя. Проверьте доступ к iss.moex.com из сети сервера.'
        elif isinstance(cause, ssl.SSLCertVerificationError):
            message = 'Сервер не доверяет сертификату ИСС. Проверьте сертификаты по инструкции Московской биржи.'
        elif isinstance(cause, socket.gaierror):
            message = 'Сервер не смог определить сетевой адрес iss.moex.com.'
        else:
            message = 'Не удалось подключиться к iss.moex.com. Проверьте сеть сервера.'
        raise IssUnavailable(message) from error
    except ValueError as error:
        raise IssUnavailable('ИСС Московской биржи вернул неожиданный формат данных.') from error


def records(payload, table):
    try:
        block = payload[table]
        columns = [name.upper() for name in block['columns']]
        return [dict(zip(columns, row)) for row in block['data']]
    except (KeyError, TypeError, AttributeError) as error:
        raise IssUnavailable('ИСС Московской биржи вернул неожиданный формат данных.') from error


def search_bonds(query):
    filters = {'q': query, 'group_by': 'group', 'group_by_filter': 'stock_bonds'} if query else {
        'group_by': 'type', 'group_by_filter': 'ofz_bond',
    }
    data = fetch_iss('/securities.json', is_trading=1, limit=20, **filters, **{'iss.only': 'securities'})
    results = {}
    for row in records(data, 'securities'):
        isin = normalize_isin(row.get('ISIN'))
        if (row.get('GROUP') != 'stock_bonds' or row.get('IS_TRADED') != 1
                or not row.get('PRIMARY_BOARDID') or not is_valid_isin(isin)):
            continue
        name = row.get('NAME') or row.get('SHORTNAME') or isin
        results.setdefault(isin, {'isin': isin, 'name': name})
    return list(results.values())


def number(value):
    if isinstance(value, (int, Decimal)) and not isinstance(value, bool):
        value = Decimal(value)
        if value.is_finite() and abs(value) <= Decimal('1e12'):
            return value
    return None


def day(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def currency_code(code):
    return 'RUB' if code in RUBLE_CODES else code


def read_quote(security, trades, today):
    stamp = str(trades.get('SYSTIME') or '')
    trade_date = day(trades.get('TRADEDATE')) or day(stamp[:10])
    last = number(trades.get('LAST'))
    previous_date = day(security.get('PREVDATE'))
    previous = number(security.get('PREVPRICE'))
    if last and last > 0 and trade_date and trade_date <= today and (
        previous_date is None or trade_date >= previous_date
    ):
        trade_time = trades.get('TIME')
        quote_time = trade_time if re.fullmatch(r'\d{2}:\d{2}:\d{2}', str(trade_time)) else None
        price, price_date, price_type = last, trade_date, 'last'
    elif previous and previous > 0 and previous_date and previous_date <= today:
        price, price_date, price_type, quote_time = previous, previous_date, 'previous', None
    else:
        raise IncompleteMarketData('На Московской бирже нет цены сделки для этой облигации.')
    if (today - price_date).days > 14:
        raise IncompleteMarketData(f'Последняя доступная цена от {price_date:%d.%m.%Y}. За последние 14 дней цены нет.')
    return price, price_date, price_type, quote_time


def future_payments(payload, table, date_field, settlement, currency):
    payments = {}
    for row in records(payload, table):
        payment_date = day(row.get(date_field))
        if payment_date is None:
            raise IncompleteMarketData('Биржевой график содержит выплату без даты.')
        if payment_date <= settlement:
            continue
        amount = number(row.get('VALUE'))
        if amount is None or amount < 0:
            raise IncompleteMarketData('В биржевом графике есть выплаты с неизвестной суммой.')
        if amount and currency_code(row.get('FACEUNIT') or currency) != currency:
            raise IncompleteMarketData('График выплат использует несколько валют.')
        if payment_date in payments:
            raise IncompleteMarketData('Биржевой график содержит несколько выплат одного типа на одну дату.')
        payments[payment_date] = amount
    return payments


def fixed_risk(flows, settlement, dirty_price):
    # ACT/365, annual compounding. The derivatives are with respect to effective annual yield.
    payments = [((due - settlement).days / 365, float(amount)) for due, amount in flows.items() if amount > 0]
    target = float(dirty_price)

    def price(rate_factor):
        return fsum(amount * rate_factor ** -years for years, amount in payments)

    low, high = 0.01, 2.0
    if max(years for years, _ in payments) > 100:
        raise IncompleteMarketData('Срок до погашения превышает 100 лет.')
    while high < 1e6 and price(high) > target:
        high *= 2
    if not price(low) >= target >= price(high):
        raise IncompleteMarketData('Для этой цены и графика выплат не удалось определить доходность.')
    for _ in range(60):
        midpoint = (low + high) / 2
        if price(midpoint) > target:
            low = midpoint
        else:
            high = midpoint
    factor = (low + high) / 2
    discounts = [(years, amount * factor ** -years) for years, amount in payments]
    duration = fsum(years * pv for years, pv in discounts) / (target * factor)
    convexity = fsum(years * (years + 1) * pv for years, pv in discounts) / (target * factor ** 2)
    return Decimal(str(duration)), Decimal(str(convexity))


def scheduled_risk(secid, security, settlement, maturity, currency, face, price):
    schedule = fetch_iss(f'/securities/{secid}/bondization.json',
                         **{'iss.only': 'coupons,amortizations,offers', 'limit': 'unlimited'})
    for offer in records(schedule, 'offers'):
        start = day(offer.get('OFFERDATE') or offer.get('OFFERDATEEND') or offer.get('OFFERDATESTART'))
        if start is None or settlement < start < maturity:
            raise IncompleteMarketData('Для расчёта по бумаге с офертой или досрочным выкупом нужен отдельный график.')
    coupons = future_payments(schedule, 'coupons', 'COUPONDATE', settlement, currency)
    principal = future_payments(schedule, 'amortizations', 'AMORTDATE', settlement, currency)
    if (principal and (max(principal) != maturity or sum(principal.values()) != face)) or (
        not principal and security.get('AMORTBOND') == 'Y'
    ):
        raise IncompleteMarketData('Биржевой график погашения неполон.')

    next_coupon = day(security.get('NEXTCOUPON'))
    period = number(security.get('COUPONPERIOD'))
    if period and period > 0 and (not coupons or max(coupons) != maturity or (
        next_coupon and next_coupon > settlement and next_coupon not in coupons
    )):
        raise IncompleteMarketData('Биржевой график купонов неполон.')
    if any(due > maturity for due in coupons):
        raise IncompleteMarketData('В биржевом графике указан купон после погашения.')
    accrued = number(security.get('ACCRUEDINT'))
    settlement_currency = currency_code(security.get('CURRENCYID'))
    if (coupons or period) and (accrued is None or (
        accrued and settlement_currency and settlement_currency != currency
    )):
        raise IncompleteMarketData('Биржа не предоставила накопленный купонный доход.')
    flows = coupons.copy()
    for due, amount in (principal or {maturity: face}).items():
        flows[due] = flows.get(due, Decimal(0)) + amount
    return fixed_risk(flows, settlement, face * price / 100 + (accrued or 0))


def market_data(isin):
    reference = fetch_iss('/securities.json', q=isin, limit=100, **{'iss.only': 'securities'})
    matches = [row for row in records(reference, 'securities')
               if row.get('ISIN') == isin and row.get('IS_TRADED') == 1 and row.get('PRIMARY_BOARDID')]
    if not matches:
        raise BondNotFound(f'Обращающаяся облигация с ISIN {isin} на Московской бирже не найдена.')
    reference = matches[0]
    secid = quote(reference['SECID'], safe='')
    board = reference['PRIMARY_BOARDID']
    instrument = fetch_iss(f'/engines/stock/markets/bonds/boards/{quote(board, safe="")}/securities/{secid}.json',
                           **{'iss.only': 'securities,marketdata'})
    security = next((row for row in records(instrument, 'securities') if row.get('ISIN') == isin), None)
    if security is None:
        raise BondNotFound(f'Облигация с ISIN {isin} не найдена в основном режиме торгов.')
    trades = next((row for row in records(instrument, 'marketdata') if row.get('BOARDID') == board), {})
    return reference, security, trades


def quote_fields(security, trades, today):
    price, price_date, price_type, price_time = read_quote(security, trades, today)
    previous = number(security.get('PREVPRICE'))
    previous_date = day(security.get('PREVDATE'))
    change = None
    if price_type == 'last' and previous and previous > 0 and previous_date and price_date > previous_date:
        change = str(price - previous)
    return price, price_date, {'quote_date': price_date.isoformat(), 'quote_time': price_time,
                               'quote_type': price_type, 'change_pp': change}


def load_quote(isin):
    reference, security, trades = market_data(isin)
    price, _, metadata = quote_fields(security, trades, datetime.now(MOSCOW).date())
    return {'isin': isin, 'name': security.get('SHORTNAME') or reference.get('SHORTNAME') or isin,
            'quote_percent': str(price), **metadata}


def load_bond(isin):
    reference, security, trades = market_data(isin)
    secid = quote(reference['SECID'], safe='')
    today = datetime.now(MOSCOW).date()
    price, price_date, metadata = quote_fields(security, trades, today)
    currency = currency_code(security.get('FACEUNIT'))
    face = number(security.get('FACEVALUE'))
    settlement = day(security.get('SETTLEDATE')) or today
    maturity = day(security.get('MATDATE'))
    if not currency or not face or face <= 0 or maturity is None or maturity <= settlement:
        raise IncompleteMarketData('Биржа не предоставила номинал, валюту или будущую дату погашения.')
    if any(security.get(flag) == 'Y' for flag in ('STRUCTBOND', 'CONVBOND', 'VARIABLEFACEVALUE')):
        raise IncompleteMarketData('Для расчёта по этой облигации нужна отдельная модель выплат.')

    name = security.get('SHORTNAME') or reference.get('SHORTNAME') or isin
    details = fetch_iss(f'/securities/{secid}.json', **{'iss.only': 'description'})
    description = {row['NAME']: row.get('VALUE') for row in records(details, 'description')}
    bond_type = str(description.get('BOND_TYPE') or '').casefold()
    # Older issues can also carry the OFZ-PK designation in their full issue name.
    label = str(description.get('NAME') or '').casefold()
    floating = ('плавающ' in bond_type or 'флоатер' in bond_type or
                'офз-пк' in label or 'с переменным купонным доходом' in label or secid.startswith('SU290'))
    terms = {}
    if floating:
        frequency = str(description.get('COUPONFREQUENCY') or '')
        period = number(security.get('COUPONPERIOD'))
        if re.fullmatch(r'[1-9]\d?', frequency):
            payments = int(frequency)
        else:
            payments = round(365 / period) if period and period > 0 else 0
        if not 1 <= payments <= 99:
            raise IncompleteMarketData('Биржа не предоставила период плавающего купона.')
        terms['payments_per_year'] = payments
    else:
        terms['modified_duration'], terms['convexity'] = scheduled_risk(
            secid, security, settlement, maturity, currency, face, price)

    fx_date, fx = None, Decimal(1)
    if currency != 'RUB':
        try:
            fx_date, rates = cbr_rates(price_date)
        except InputError as error:
            raise IssUnavailable('Не удалось получить дневной курс Банка России. Повторите попытку позже.') from error
        fx = rates.get(currency)
        if fx is None:
            raise IncompleteMarketData(f'Для валюты {currency} нет курса Банка России.')

    bond = Bond(isin, name, currency, face, price, fx, 'floating' if floating else 'fixed',
                source='Московская биржа (ИСС)', **terms)
    return bond, {**metadata, 'fx_date': fx_date.isoformat() if fx_date else None}
