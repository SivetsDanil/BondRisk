import json
import re
import socket
import ssl
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from math import fsum
from time import sleep
from urllib.parse import quote, urlencode
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

from .risk import InputError, is_valid_isin, normalize_isin


ISS = 'https://iss.moex.com/iss'
ISS_SOURCE = 'ИСС Мосбиржи'
RELAY_HOST = 'r.jina.ai'
BOARD = 'TQOB'
SECURITIES = f'/engines/stock/markets/bonds/boards/{BOARD}/securities.json'
MOSCOW = timezone(timedelta(hours=3))
RUBLE_CODES = {'SUR', 'RUR', 'RUB'}


def today():
    return datetime.now(MOSCOW).date()


class IssUnavailable(Exception):
    pass


class BondNotFound(InputError):
    pass


class IncompleteMarketData(InputError):
    pass


def fetch_iss(path, *, relay=False, **params):
    url = f'{ISS}{path}?' + urlencode({**params, 'iss.meta': 'off'})
    if relay:
        url = f'https://{RELAY_HOST}/' + url
    host = RELAY_HOST if relay else 'iss.moex.com'
    try:
        with urlopen(url, timeout=16 if relay else 6) as response:
            data = response.read(2 * 1024 * 1024 + 1)
        if len(data) > 2 * 1024 * 1024:
            raise ValueError('слишком большой ответ')
        body = data.decode('utf-8-sig')
        if relay:
            body = body.split('Markdown Content:', 1)[-1].strip()
        result = json.loads(body, parse_float=Decimal)
        if not isinstance(result, dict):
            raise ValueError('ожидался объект JSON')
        return result
    except HTTPError as error:
        raise IssUnavailable(f'{host} вернул HTTP {error.code}. Повторите обновление позже.') from error
    except OSError as error:
        cause = error.reason if isinstance(error, URLError) else error
        if isinstance(cause, (TimeoutError, socket.timeout)):
            message = f'{host} не ответил вовремя. Проверьте доступ к нему из сети сервера.'
        elif isinstance(cause, ssl.SSLCertVerificationError):
            message = f'Сервер не доверяет сертификату {host}. Проверьте доверенные сертификаты.'
        elif isinstance(cause, socket.gaierror):
            message = f'Сервер не смог определить сетевой адрес {host}.'
        else:
            message = f'Не удалось подключиться к {host}. Проверьте сеть сервера.'
        raise IssUnavailable(message) from error
    except ValueError as error:
        raise IssUnavailable(f'{host} вернул неожиданный формат данных.') from error


def records(payload, table):
    try:
        block = payload[table]
        columns = [name.upper() for name in block['columns']]
        if not isinstance(block['data'], list) or any(
            not isinstance(row, list) or len(row) != len(columns) for row in block['data']
        ):
            raise ValueError
        return [dict(zip(columns, row)) for row in block['data']]
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise IssUnavailable(f'ИСС вернул некорректную таблицу {table}.') from error


def number(value):
    # Decimal fields in the saved schedule are encoded as strings.
    if isinstance(value, str) and re.fullmatch(r'-?\d+(?:\.\d+)?', value):
        value = Decimal(value)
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


class IssClient:
    """One route per refresh. Never forward user positions or custom URLs to the relay."""

    def __init__(self, mode):
        if mode not in ('auto', 'direct', 'relay'):
            raise InputError('DV01_ISS_MODE должен быть auto, direct или relay.')
        self.mode = mode
        self.relay = mode == 'relay'
        self.direct_error = None

    @property
    def source(self):
        return f'{ISS_SOURCE} через Jina Reader' if self.relay else ISS_SOURCE

    def get(self, path, **params):
        if not self.relay:
            try:
                return fetch_iss(path, **params)
            except IssUnavailable as error:
                if self.mode == 'direct':
                    raise
                self.direct_error = str(error)
                self.relay = True
        try:
            return fetch_iss(path, relay=True, **params)
        except IssUnavailable:
            sleep(2)
            try:
                return fetch_iss(path, relay=True, **params)
            except IssUnavailable as error:
                if self.direct_error:
                    raise IssUnavailable(f'{self.direct_error} Резервный канал тоже недоступен. {error}') from error
                raise

    def reference(self):
        payload = self.get(SECURITIES, **{
            'iss.only': 'securities',
            'securities.columns': 'BOARDID,SECID,ISIN,SHORTNAME,FACEUNIT,MATDATE,COUPONPERIOD',
        })
        result = {}
        for row in records(payload, 'securities'):
            code = row.get('SECID')
            isin = normalize_isin(row.get('ISIN'))
            maturity = day(row.get('MATDATE'))
            currency = currency_code(row.get('FACEUNIT'))
            if (row.get('BOARDID') != BOARD or not isinstance(code, str)
                    or not re.fullmatch('[A-Z0-9_-]+', code) or not is_valid_isin(isin)
                    or not maturity or not currency or not row.get('SHORTNAME') or code in result):
                raise IssUnavailable('ИСС вернул неполные реквизиты облигаций. Справочник сохранён без изменений.')
            period = number(row.get('COUPONPERIOD'))
            result[code] = {
                'secid': code, 'isin': isin, 'name': row['SHORTNAME'], 'currency': currency,
                'maturity_date': maturity.isoformat(), 'coupon_period': int(period) if period else None,
            }
        if not result or len({row['isin'] for row in result.values()}) != len(result):
            raise IssUnavailable('ИСС вернул пустой справочник или повторяющиеся ISIN.')
        return result

    def history(self, trade_date):
        start = 0
        rows = {}
        while True:
            params = {'date': trade_date.isoformat()}
            if start:
                params['start'] = start
            payload = self.get('/history' + SECURITIES, **params)
            page = records(payload, 'history')
            cursor = records(payload, 'history.cursor')
            total = cursor[0].get('TOTAL') if len(cursor) == 1 else None
            if (not isinstance(total, int) or cursor[0].get('INDEX') != start
                    or start + len(page) > total or (not page and start != total)):
                raise IssUnavailable('ИСС вернул неполную страницу истории торгов.')
            for row in page:
                secid = row.get('SECID')
                if (day(row.get('TRADEDATE')) != trade_date or row.get('BOARDID') != BOARD
                        or not secid or secid in rows or 'CLOSE' not in row):
                    raise IssUnavailable(f'Ошибка даты, режима или состава торгов за {trade_date:%d.%m.%Y}.')
                rows[secid] = row
            start += len(page)
            if start == total:
                return rows

    def schedule(self, secid):
        data = self.get(f'/securities/{quote(secid, safe="")}/bondization.json',
                        **{'iss.only': 'coupons,amortizations,offers', 'limit': 'unlimited'})
        for table in ('coupons', 'amortizations', 'offers'):
            for row in records(data, table):
                if row.get('SECID', secid) != secid:
                    raise IssUnavailable('Получен график выплат другого выпуска.')
        return data


def daily_price(bond, row):
    """CLOSE/ACCINT and the outstanding face must all belong to the requested trading day."""
    face = number(row.get('FACEVALUE'))
    price = number(row.get('CLOSE'))
    currency = currency_code(row.get('FACEUNIT'))
    if currency != bond['currency'] or row.get('MATDATE') != bond['maturity_date']:
        raise IssUnavailable(f"Реквизиты {bond['isin']} в истории и справочнике расходятся.")
    if not price or price <= 0 or row.get('NUMTRADES') == 0:
        price = None
    floating = bond['secid'].startswith('SU290') or 'RUONIA' in str(row.get('COUPON_DETAILS')).upper()
    issue = None
    if price is None:
        issue = 'За этот день нет цены закрытия.'
    elif not face or face <= 0:
        issue = 'Нет номинала выпуска за этот день.'
    elif row.get('FACEVALUE_TYPE') not in ('Фиксированный', None) or bond['secid'].startswith('SU520'):
        issue = 'Для изменяемого номинала нужна отдельная модель выплат.'
    elif floating and (not bond['coupon_period'] or not 1 <= round(365 / bond['coupon_period']) <= 99):
        issue = 'Неизвестен период плавающего купона.'
    accrued = number(row.get('ACCINT'))
    return {
        'isin': bond['isin'], 'face_value': str(face) if face is not None else None,
        'quote_percent': str(price) if price is not None else None,
        'accrued': str(accrued) if accrued is not None else None,
        'settlement_currency': currency_code(row.get('CURRENCYID')),
        'coupon_type': 'floating' if floating else 'fixed', 'issue': issue,
    }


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


def cash_flows(row, settlement):
    schedule = json.loads(row['schedule'], parse_float=Decimal)
    maturity = day(row['maturity_date'])
    currency = row['currency']
    face, price = Decimal(row['face_value']), Decimal(row['quote_percent'])
    for offer in records(schedule, 'offers'):
        start = day(offer.get('OFFERDATE') or offer.get('OFFERDATEEND') or offer.get('OFFERDATESTART'))
        if start is None or settlement < start < maturity:
            raise IncompleteMarketData('Для расчёта по бумаге с офертой или досрочным выкупом нужен отдельный график.')
    coupons = future_payments(schedule, 'coupons', 'COUPONDATE', settlement, currency)
    principal = future_payments(schedule, 'amortizations', 'AMORTDATE', settlement, currency)
    if not principal or max(principal) != maturity or sum(principal.values()) != face:
        raise IncompleteMarketData('Биржевой график погашения неполон.')
    if not coupons or max(coupons) != maturity:
        raise IncompleteMarketData('Биржевой график купонов неполон.')
    if row['accrued'] is None:
        raise IncompleteMarketData('Биржа не предоставила накопленный купонный доход.')
    accrued = Decimal(row['accrued'])
    if accrued and row['settlement_currency'] != currency:
        if row['settlement_currency'] != 'RUB':
            raise IncompleteMarketData('Неизвестен курс для пересчёта НКД в валюту номинала.')
        # ISS history reports ACCINT in settlement currency, e.g. RUB for a CNY-denominated OFZ.
        accrued /= Decimal(row['fx_to_rub'])
    flows = coupons.copy()
    for due, amount in principal.items():
        flows[due] = flows.get(due, Decimal(0)) + amount
    return flows, face * price / 100 + accrued
