import socket
import ssl
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import URLError

from bond_risk import moex
from main import create_app


ISIN = 'RU000A1038V6'
SECID = 'SU26238RMFS4'
BOARD = 'TQOB'


def block(*rows):
    columns = list(rows[0]) if rows else []
    return {'columns': columns, 'data': [[row[key] for key in columns] for row in rows]}


class MoexIntegrationTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = create_app({'TESTING': True, 'DATASET': 'moex', 'DATABASE': Path(directory.name) / 'test.sqlite3'})
        self.client = app.test_client()
        self.today = datetime.now(moex.MOSCOW).date()
        self.yesterday = self.today - timedelta(days=1)
        maturity = (self.today + timedelta(days=365)).isoformat()
        self.security = {
            'ISIN': ISIN, 'BOARDID': BOARD, 'SHORTNAME': 'ОФЗ 26238', 'FACEUNIT': 'SUR', 'CURRENCYID': 'SUR',
            'FACEVALUE': 1000, 'PREVDATE': self.yesterday.isoformat(), 'PREVPRICE': 90,
            'SETTLEDATE': self.today.isoformat(), 'MATDATE': maturity, 'ACCRUEDINT': 0, 'COUPONPERIOD': 365,
        }
        self.trade = {'BOARDID': BOARD, 'LAST': 100, 'SYSTIME': f'{self.today} 12:20:00', 'TIME': '12:00:00'}
        self.description = {'BOND_TYPE': 'Облигация с фиксированным (известным) купоном', 'COUPONFREQUENCY': '1'}
        self.schedule = {
            'coupons': block({'coupondate': maturity, 'value': 100, 'faceunit': 'SUR'}),
            'amortizations': block({'amortdate': maturity, 'value': 1000}),
            'offers': block(),
        }
        fetch = patch.object(moex, 'fetch_iss', side_effect=self.iss_response)
        self.fetch = fetch.start()
        self.addCleanup(fetch.stop)

    def iss_response(self, path, **params):
        if path == '/securities.json':
            return {'securities': block({'isin': params['q'], 'secid': SECID, 'primary_boardid': BOARD, 'is_traded': 1})}
        if path == f'/engines/stock/markets/bonds/boards/{BOARD}/securities/{SECID}.json':
            return {'securities': block(self.security), 'marketdata': block(self.trade)}
        if path == f'/securities/{SECID}.json':
            return {'description': block(*({'name': key, 'value': value} for key, value in self.description.items()))}
        if path == f'/securities/{SECID}/bondization.json':
            self.assertEqual(params['limit'], 'unlimited')
            return self.schedule
        self.fail(f'Unexpected path: {path}')

    def quote(self):
        return self.client.get(f'/api/instruments/{ISIN}')

    def calculate(self, *positions):
        return self.client.post('/api/calculate', json={'positions': [
            {'isin': ISIN, 'mode': mode, 'amount': amount} for mode, amount in positions
        ]})

    def test_fixed_coupon_cash_flows_and_cache(self):
        quote = self.quote()
        self.assertEqual(quote.status_code, 200)
        self.assertEqual(quote.json['quote_time'], '12:00:00')
        self.assertEqual(quote.json['quote_date'], self.today.isoformat())
        self.assertEqual(quote.json['quote_type'], 'last')
        self.assertAlmostEqual(float(quote.json['instrument']['modified_duration']), 1 / 1.1)
        self.assertAlmostEqual(float(quote.json['instrument']['convexity']), 2 / 1.1 ** 2)

        scenario = self.calculate(('quantity', '10'), ('rub', '-10000'))
        self.assertEqual(scenario.status_code, 200)
        self.assertEqual(Decimal(scenario.json['rows'][0]['fairValue']), 10000)
        self.assertEqual(Decimal(scenario.json['total']), 0)
        self.assertEqual(scenario.json['quotes'], [quote.json])
        self.assertEqual(self.fetch.call_count, 4)

    def test_floating_coupon_uses_previous_price_and_currency_rate(self):
        self.security['FACEUNIT'] = 'USD'
        self.trade['LAST'] = None
        self.description.update(BOND_TYPE='Облигация с плавающим купоном', COUPONFREQUENCY='4')
        with patch.object(moex, 'cbr_rates', return_value=(self.yesterday, {'USD': Decimal(80)})) as rates:
            response = self.calculate(('quantity', '10'))
        self.assertEqual(response.status_code, 200)
        row, = response.json['rows']
        self.assertEqual(Decimal(row['fairValue']), 720000)
        self.assertEqual(Decimal(row['duration']), Decimal('0.25'))
        self.assertEqual(Decimal(row['convexity']), 0)
        quote, = response.json['quotes']
        self.assertEqual(quote['quote_date'], self.yesterday.isoformat())
        self.assertEqual(quote['quote_type'], 'previous')
        self.assertEqual(quote['fx_date'], self.yesterday.isoformat())
        rates.assert_called_once_with(self.yesterday)
        self.assertEqual(self.fetch.call_count, 3)

    def test_incomplete_payments_are_rejected(self):
        self.schedule['coupons']['data'][0][1] = None
        self.assertEqual(self.quote().status_code, 422)

    def test_upstream_outage_does_not_reuse_expired_quote(self):
        self.assertEqual(self.quote().status_code, 200)
        self.fetch.side_effect = moex.IssUnavailable('ИСС недоступен.')
        with patch('bond_risk.api.MOEX_CACHE_SECONDS', -1):
            response = self.calculate(('quantity', '10'))
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('total', response.json)

    def test_search_returns_distinct_traded_bonds(self):
        bond = {'isin': ISIN, 'name': 'ОФЗ 26238', 'group': 'stock_bonds', 'is_traded': 1, 'primary_boardid': BOARD}
        self.fetch.side_effect = None
        self.fetch.return_value = {'securities': block(
            bond, {**bond, 'name': 'Другая запись того же выпуска'},
            {**bond, 'isin': 'RU000A106Z61', 'is_traded': 0},
            {**bond, 'isin': 'RU000A10D533', 'group': 'stock_shares'},
            {**bond, 'isin': 'RU000A1038V0'},
        )}
        response = self.client.get('/api/instruments/search', query_string={'q': ' ОФЗ '})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['instruments'], [{'isin': ISIN, 'name': 'ОФЗ 26238'}])
        self.fetch.assert_called_once_with(
            '/securities.json', is_trading=1, limit=20, q='ОФЗ', group_by='group', group_by_filter='stock_bonds',
            **{'iss.only': 'securities'},
        )

    def test_default_search_lists_government_bonds(self):
        self.fetch.side_effect = None
        self.fetch.return_value = {'securities': block()}
        response = self.client.get('/api/instruments/search')
        self.assertEqual(response.json['instruments'], [])
        self.fetch.assert_called_once_with(
            '/securities.json', is_trading=1, limit=20, group_by='type', group_by_filter='ofz_bond',
            **{'iss.only': 'securities'},
        )

    def test_search_skips_request_for_too_short_query(self):
        response = self.client.get('/api/instruments/search', query_string={'q': 'ОФ'})
        self.assertEqual(response.status_code, 400)
        self.fetch.assert_not_called()

    def test_watch_quote_requires_only_market_data(self):
        response = self.client.get(f'/api/instruments/{ISIN}/quote')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['quote_percent'], '100')
        self.assertEqual(response.json['quote_date'], self.today.isoformat())
        self.assertEqual(response.json['change_pp'], '10')
        self.assertEqual(self.fetch.call_count, 2)

    def test_watch_quote_can_use_cached_risk_quote(self):
        self.assertEqual(self.quote().status_code, 200)
        self.fetch.reset_mock()
        response = self.client.get(f'/api/instruments/{ISIN}/quote')
        self.assertEqual(response.json['quote_percent'], '100')
        self.fetch.assert_not_called()


class IssConnectionTest(unittest.TestCase):
    def test_reports_distinct_causes(self):
        for error, expected in (
            (socket.timeout('TLS handshake timed out'), 'не ответил вовремя'),
            (ssl.SSLCertVerificationError('untrusted'), 'не доверяет сертификату'),
            (socket.gaierror('DNS lookup failed'), 'определить сетевой адрес'),
        ):
            with self.subTest(error=error), patch.object(moex, 'urlopen', side_effect=URLError(error)):
                with self.assertRaisesRegex(moex.IssUnavailable, expected):
                    moex.fetch_iss('/index.json')


if __name__ == '__main__':
    unittest.main()
