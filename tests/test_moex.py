import socket
import ssl
import unittest
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import URLError

from bond_risk import catalog, market, moex
from main import create_app


TODAY = date(2026, 12, 17)
YESTERDAY = (TODAY - timedelta(days=1)).isoformat()
PREVIOUS = (TODAY - timedelta(days=2)).isoformat()
OLDEST = (TODAY - timedelta(days=30)).isoformat()
ISIN = 'RU000A1038V6'
FLOATING = 'RU000A106Z61'
SECID = 'SU26238RMFS4'
BOARD_PATH = '/engines/stock/markets/bonds/boards/TQOB/securities.json'


def block(*rows):
    columns = list(rows[0]) if rows else []
    return {'columns': columns, 'data': [[row[key] for key in columns] for row in rows]}


def trade(security, close):
    floating = security['ISIN'] == FLOATING
    return {
        'SECID': security['SECID'], 'SHORTNAME': security['SHORTNAME'], 'BOARDID': 'TQOB',
        'NUMTRADES': 10, 'CLOSE': close, 'ACCINT': 0, 'FACEVALUE': 1000, 'MATDATE': security['MATDATE'],
        'CURRENCYID': security['FACEUNIT'], 'FACEUNIT': security['FACEUNIT'], 'FACEVALUE_TYPE': 'Фиксированный',
        'COUPON_DETAILS': 'Ставка RUONIA' if floating else 'Фиксированный с известными купонами',
    }


class MoexIntegrationTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / 'test.sqlite3'
        maturity = (date.fromisoformat(YESTERDAY) + timedelta(days=365)).isoformat()
        self.fixed = {
            'ISIN': ISIN, 'SECID': SECID, 'BOARDID': 'TQOB', 'SHORTNAME': 'ОФЗ 26238',
            'MATDATE': maturity, 'STATUS': 'A', 'FACEUNIT': 'SUR', 'COUPONPERIOD': 365,
        }
        self.floating = {
            **self.fixed, 'ISIN': FLOATING, 'SECID': 'SU29025RMFS2', 'SHORTNAME': 'ОФЗ 29025',
            'FACEUNIT': 'USD', 'COUPONPERIOD': 91,
        }
        self.references = [self.fixed, self.floating]
        self.history = {
            YESTERDAY: [trade(self.fixed, 100), trade(self.floating, 95)],
            PREVIOUS: [trade(self.fixed, 90), trade(self.floating, 90)],
            OLDEST: [trade(self.fixed, 80)],
        }
        self.schedule = {
            'coupons': block({'coupondate': maturity, 'value': 100, 'faceunit': 'SUR', 'secid': SECID}),
            'amortizations': block({'amortdate': maturity, 'value': 1000, 'faceunit': 'SUR', 'secid': SECID}),
            'offers': block(),
        }
        self.clock = self.mock(moex, 'today', return_value=TODAY)
        self.fetch = self.mock(moex, 'fetch_iss', side_effect=self.iss_response)
        self.rates = self.mock(market, 'cbr_rates', side_effect=self.fx_response)
        app = create_app({'TESTING': True, 'DATASET': 'moex', 'DATABASE': self.database, 'ISS_MODE': 'direct'})
        self.runner = app.test_cli_runner()
        self.client = app.test_client()

    def mock(self, module, name, **options):
        patcher = patch.object(module, name, **options)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def fx_response(self, day):
        usd = Decimal(80 if day.isoformat() <= PREVIOUS else 85)
        actual = day - timedelta(days=1) if day.isoformat() == PREVIOUS else day
        return actual, {'RUB': Decimal(1), 'USD': usd}, {'RUB': 'Рубль', 'USD': 'Доллар США'}

    def iss_response(self, path, **params):
        if path == BOARD_PATH:
            return {'securities': block(*self.references)}
        if path == '/history' + BOARD_PATH:
            day = params['date']
            rows = self.history.get(day, [])
            return {
                'history': block(*({'TRADEDATE': day, **row} for row in rows)),
                'history.cursor': block({'INDEX': 0, 'TOTAL': len(rows), 'PAGESIZE': 100}),
            }
        if path == f'/securities/{SECID}/bondization.json':
            return self.schedule
        self.fail(f'Неожиданный запрос к ИСС {path}')

    def sync(self):
        result = self.runner.invoke(args=['sync-market'])
        self.assertEqual(result.exit_code, 0, result.output or repr(result.exception))

    def instruments(self, **params):
        response = self.client.get('/api/instruments', query_string=params)
        self.assertEqual(response.status_code, 200, response.json)
        return response.json

    def calculate(self, isin=ISIN, day=YESTERDAY, **options):
        positions = [{'isin': isin, 'mode': 'quantity', 'amount': '10'}]
        return self.client.post('/api/calculate', json={'date': day, 'positions': positions, **options})

    def assert_archive(self, bonds, prices):
        with closing(catalog.connect(self.database)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM bonds').fetchone()[0], bonds)
            self.assertEqual(db.execute('SELECT count(*) FROM bond_prices').fetchone()[0], prices)
            self.assertEqual(db.execute('SELECT count(*) FROM currencies').fetchone()[0], 2)
            self.assertEqual(db.execute('SELECT count(*) FROM exchange_rates').fetchone()[0], 60)
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_import_only_last_30_completed_days_and_list_trade_dates(self):
        self.sync()
        expected = {TODAY - timedelta(days=n) for n in range(1, 31)}
        requested = [call.kwargs['date'] for call in self.fetch.call_args_list if 'date' in call.kwargs]
        self.assertCountEqual(requested, [day.isoformat() for day in expected])
        self.assertCountEqual([call.args[0] for call in self.rates.call_args_list], expected)
        data = self.instruments()
        self.assertEqual(data['dates'], [YESTERDAY, PREVIOUS, OLDEST])
        self.assertEqual(data['snapshot']['market_date'], YESTERDAY)
        self.assertEqual(data['sync']['target'], YESTERDAY)
        self.assertEqual([item['isin'] for item in self.instruments(date=OLDEST)['instruments']], [ISIN])
        self.assert_archive(bonds=2, prices=5)

    def test_multiple_refresh_requests_start_one_worker(self):
        with patch('bond_risk.sync.Thread') as thread:
            for _ in range(2):
                result = self.client.post('/api/sync')
                self.assertEqual(result.status_code, 202)
                self.assertTrue(result.json['sync']['running'])
            self.assertTrue(self.instruments()['sync']['running'])
            thread.return_value.start.assert_called_once()

    def test_api_shows_quote_provider_and_keeps_relay_details_in_archive(self):
        worker = self.client.application.extensions['market_sync']
        worker.mode = 'relay'
        self.sync()
        data = self.instruments(date=PREVIOUS)
        self.assertEqual(data['snapshot']['source'], 'ИСС Мосбиржи')
        self.assertEqual(data['sync']['source'], 'ИСС Мосбиржи')
        quote = self.client.get(f'/api/instruments/{ISIN}?date={PREVIOUS}').json
        self.assertEqual(quote['instrument']['source'], 'ИСС Мосбиржи')
        self.assertEqual(self.calculate(day=PREVIOUS).json['quotes'], [quote])
        with closing(catalog.connect(self.database)) as db:
            row = db.execute('SELECT source FROM archive_days WHERE market_date=?', (PREVIOUS,)).fetchone()
            self.assertEqual(row['source'], 'ИСС Мосбиржи через Jina Reader')

        worker.report(error='r.jina.ai вернул HTTP 429.')
        status = self.instruments(date='2026-12-13')['sync']
        self.assertEqual(status['source'], 'ИСС Мосбиржи')
        self.assertNotIn('jina', status['error'].lower())
        self.assertIn('HTTP 429', status['error'])
        self.assertIn('r.jina.ai', worker.status()['error'])
        with patch('bond_risk.sync.Thread'):
            self.assertEqual(self.client.post('/api/sync').json['sync']['source'], 'ИСС Мосбиржи')

    def test_fixed_coupon_cash_flows_and_repeated_isin(self):
        self.sync()
        response = self.client.get(f'/api/instruments/{ISIN}?date={YESTERDAY}')
        self.assertEqual(response.status_code, 200, response.json)
        quote = response.json
        self.assertEqual(quote['quote_date'], YESTERDAY)
        self.assertEqual(quote['quote_type'], 'close')
        self.assertIsNone(quote['quote_time'])
        self.assertAlmostEqual(float(quote['instrument']['modified_duration']), 1 / 1.1)
        self.assertAlmostEqual(float(quote['instrument']['convexity']), 2 / 1.1 ** 2)
        self.fetch.reset_mock()
        scenario = self.calculate(positions=[
            {'isin': ISIN, 'mode': 'quantity', 'amount': '10'},
            {'isin': ISIN, 'mode': 'rub', 'amount': '-10000'},
        ])
        self.assertEqual(scenario.status_code, 200, scenario.json)
        self.assertEqual(Decimal(scenario.json['rows'][0]['fairValue']), 10000)
        self.assertEqual(Decimal(scenario.json['total']), 0)
        self.assertEqual(scenario.json['quotes'], [quote])
        self.fetch.assert_not_called()

    def test_floating_coupon_uses_price_and_currency_rate_for_selected_day(self):
        self.sync()
        self.rates.reset_mock()
        for day, value, fx_date in ((PREVIOUS, 720000, '2026-12-14'), (YESTERDAY, 807500, YESTERDAY)):
            with self.subTest(day=day):
                response = self.calculate(FLOATING, day)
                self.assertEqual(response.status_code, 200, response.json)
                row, = response.json['rows']
                self.assertEqual(Decimal(row['fairValue']), value)
                self.assertEqual(Decimal(row['duration']), Decimal('0.25'))
                self.assertEqual(Decimal(row['convexity']), 0)
                quote, = response.json['quotes']
                self.assertEqual(quote['quote_date'], day)
                self.assertEqual(quote['fx_date'], fx_date)
        self.rates.assert_not_called()

    def test_foreign_face_value_and_ruble_accrual_use_same_day_rate(self):
        self.fixed['FACEUNIT'] = 'USD'
        for rows in self.history.values():
            rows[0].update(FACEUNIT='USD', CURRENCYID='SUR', ACCINT=850)
        for section in ('coupons', 'amortizations'):
            self.schedule[section]['data'][0][2] = 'USD'
        self.sync()
        response = self.calculate()
        self.assertEqual(response.status_code, 200, response.json)
        row, = response.json['rows']
        # 850 RUB / 85 = 10 USD of accrued interest, used only in the dirty price.
        self.assertAlmostEqual(float(row['duration']), 1010 / 1100)
        self.assertEqual(Decimal(row['fairValue']), 850000)

    def test_watch_and_search_use_selected_snapshot_offline(self):
        self.sync()
        self.fetch.reset_mock()
        for day, price, change in ((YESTERDAY, '100', '10'), (PREVIOUS, '90', '10'), (OLDEST, '80', None)):
            with self.subTest(day=day):
                response = self.client.get(f'/api/instruments/{ISIN}/quote?date={day}')
                self.assertEqual(response.status_code, 200, response.json)
                self.assertEqual(response.json['quote_percent'], price)
                self.assertEqual(response.json['quote_date'], day)
                self.assertEqual(response.json['change_pp'], change)
        for query in (' офз ', '26238', ISIN):
            params = {'q': query, 'date': OLDEST}
            found = self.client.get('/api/instruments/search', query_string=params).json['instruments']
            self.assertEqual([item['isin'] for item in found], [ISIN])
        self.fetch.assert_not_called()

    def test_no_substitution_on_non_trading_day_or_missing_instrument(self):
        self.sync()
        sunday = '2026-12-13'
        data = self.instruments(date=sunday)
        self.assertIsNone(data['snapshot'])
        self.assertEqual(data['instruments'], [])
        self.assertIn(YESTERDAY, data['dates'])
        self.assertEqual(self.client.get(f'/api/instruments/{ISIN}/quote?date={sunday}').status_code, 404)
        self.assertEqual(self.client.get(f'/api/instruments/{FLOATING}?date={OLDEST}').status_code, 404)
        self.assertEqual(self.calculate(FLOATING, OLDEST).status_code, 404)

    def test_default_date_after_non_trading_day_is_explicit(self):
        del self.history[YESTERDAY]
        self.sync()
        data = self.instruments()
        self.assertEqual(data['snapshot']['market_date'], PREVIOUS)
        self.assertEqual(data['sync']['target'], YESTERDAY)
        self.assertIsNone(self.instruments(date=YESTERDAY)['snapshot'])

    def test_missing_close_never_uses_an_older_price(self):
        self.history[YESTERDAY][0].update(NUMTRADES=0, CLOSE=None)
        self.sync()
        quote = self.client.get(f'/api/instruments/{ISIN}/quote?date={YESTERDAY}')
        self.assertEqual(quote.status_code, 422)
        self.assertNotIn('quote_percent', quote.json)
        self.assertNotIn('total', self.calculate().json)
        self.assertEqual(self.calculate(day=PREVIOUS).status_code, 200)

    def test_partial_payments_cannot_be_used_for_risk(self):
        self.schedule['coupons']['data'][0][1] = None
        self.sync()
        item = next(b for b in self.instruments()['instruments'] if b['isin'] == ISIN)
        self.assertFalse(item['available'])
        self.assertIn('неизвестной суммой', item['issue'])
        self.assertEqual(self.client.get(f'/api/instruments/{ISIN}/quote?date={YESTERDAY}').status_code, 200)
        response = self.calculate()
        self.assertEqual(response.status_code, 422)
        self.assertNotIn('total', response.json)

    def test_isolated_failures_are_retried_without_reloading_finished_days(self):
        failures = {PREVIOUS, f'/securities/{SECID}/bondization.json'}

        def sometimes_unavailable(path, **params):
            key = params.get('date', path)
            if key in failures:
                failures.remove(key)
                raise moex.IssUnavailable('Временный сбой.')
            return self.iss_response(path, **params)

        self.fetch.side_effect = sometimes_unavailable
        self.sync()
        self.assertFalse(failures)
        requested = [call.kwargs['date'] for call in self.fetch.call_args_list if 'date' in call.kwargs]
        self.assertEqual(requested[0], YESTERDAY)
        self.assertEqual(requested.count(YESTERDAY), 1)
        self.assertEqual(requested.count(PREVIOUS), 2)
        self.assert_archive(bonds=2, prices=5)
        self.assertEqual(self.calculate(day=PREVIOUS).status_code, 200)

    def test_failed_import_preserves_saved_data(self):
        self.sync()
        before = self.instruments()
        self.fetch.side_effect = moex.IssUnavailable('ИСС недоступен.')
        result = self.runner.invoke(args=['sync-market'])
        self.assertNotEqual(result.exit_code, 0)
        after = self.instruments()
        self.assertEqual(after['snapshot'], before['snapshot'])
        self.assertEqual(after['instruments'], before['instruments'])
        self.assertEqual(self.calculate(FLOATING).status_code, 200)

    def test_empty_iss_responses_do_not_purge_a_saved_day(self):
        self.sync()
        self.history[YESTERDAY] = []
        self.assertNotEqual(self.runner.invoke(args=['sync-market']).exit_code, 0)
        self.assert_archive(bonds=2, prices=5)
        self.references.clear()
        self.assertNotEqual(self.runner.invoke(args=['sync-market']).exit_code, 0)
        self.assert_archive(bonds=2, prices=5)

    def test_missing_rates_only_block_foreign_bonds_until_retry(self):
        def partial_rates(day):
            if day.isoformat() == YESTERDAY:
                raise market.InputError('ЦБ недоступен.')
            return self.fx_response(day)

        self.rates.side_effect = partial_rates
        self.assertNotEqual(self.runner.invoke(args=['sync-market']).exit_code, 0)
        self.assertEqual(self.calculate().status_code, 200)
        self.assertEqual(self.calculate(FLOATING).status_code, 422)
        self.assertEqual(self.calculate(FLOATING, PREVIOUS).status_code, 200)
        self.rates.side_effect = self.fx_response
        self.sync()
        self.assertEqual(self.calculate(FLOATING).status_code, 200)
        self.assert_archive(bonds=2, prices=5)

    def test_wrong_trading_date_cannot_replace_a_saved_day(self):
        self.sync()
        before = self.instruments()
        self.history[YESTERDAY][1].update(TRADEDATE=TODAY.isoformat(), CLOSE=76)
        result = self.runner.invoke(args=['sync-market'])
        self.assertNotEqual(result.exit_code, 0)
        after = self.instruments()
        self.assertEqual(after['snapshot'], before['snapshot'])
        self.assertEqual(after['instruments'], before['instruments'])
        self.assertNotIn(TODAY.isoformat(), after['dates'])

    def test_reimport_updates_prices_without_duplicates_and_rejects_stale_revision(self):
        self.sync()
        revision = self.instruments()['snapshot']['revision']
        self.history[YESTERDAY][0]['CLOSE'] = 99
        self.sync()
        self.assertEqual(self.calculate(revision=revision).status_code, 409)
        quote = self.client.get(f'/api/instruments/{ISIN}/quote?date={YESTERDAY}').json
        self.assertEqual(quote['quote_percent'], '99')
        self.assert_archive(bonds=2, prices=5)

    def test_next_day_prunes_old_prices_and_rates_but_keeps_temporarily_untraded_issues(self):
        self.sync()
        self.clock.return_value = TODAY + timedelta(days=1)
        self.history[TODAY.isoformat()] = [trade(self.fixed, 96)]
        self.sync()
        self.assertEqual(self.instruments()['dates'], [TODAY.isoformat(), YESTERDAY, PREVIOUS])
        self.assertEqual(self.calculate(FLOATING, YESTERDAY).status_code, 200)
        self.assert_archive(bonds=2, prices=5)

    def test_delisted_issue_and_its_prices_are_removed(self):
        self.sync()
        self.references.remove(self.floating)
        self.history[YESTERDAY] = [trade(self.fixed, 100)]
        self.sync()
        self.assertEqual(self.calculate(FLOATING, PREVIOUS).status_code, 404)
        self.assert_archive(bonds=1, prices=3)

    def test_matured_issue_is_removed_even_when_still_listed(self):
        self.floating['MATDATE'] = (TODAY + timedelta(days=1)).isoformat()
        for day in (PREVIOUS, YESTERDAY):
            self.history[day][1]['MATDATE'] = self.floating['MATDATE']
        self.sync()
        self.assertEqual(self.calculate(FLOATING).status_code, 200)
        self.clock.return_value = TODAY + timedelta(days=1)
        self.history[TODAY.isoformat()] = [trade(self.fixed, 98)]
        self.sync()
        self.assertEqual(self.calculate(FLOATING).status_code, 404)
        self.assertEqual(self.calculate(ISIN).status_code, 200)
        self.assert_archive(bonds=1, prices=3)

    def test_invalid_isin_or_date_is_rejected(self):
        self.assertEqual(self.client.get('/api/instruments/RU000A1038V0/quote').status_code, 400)
        self.assertEqual(self.client.get('/api/instruments/search', query_string={'q': 'ОФ'}).status_code, 400)
        self.assertEqual(self.client.get('/api/instruments?date=2026-02-31').status_code, 400)
        self.assertEqual(self.calculate(day='17.12.2026').status_code, 400)
        self.fetch.assert_not_called()


class OfflineModesTest(unittest.TestCase):
    def test_csv_and_demo_are_isolated_from_archive(self):
        with TemporaryDirectory() as directory:
            config = {'TESTING': True, 'DATASET': 'market', 'DATABASE': Path(directory) / 'test.sqlite3'}
            app = create_app(config)
            csv = Path(directory) / 'import.csv'
            csv.write_text(
                'isin,name,currency,face_value,quote_percent,coupon_type,modified_duration,convexity,'
                'payments_per_year,source\n'
                f'{ISIN},ОФЗ 26238,RUB,1000,95,fixed,3.5,18,,Test\n', encoding='utf-8')
            rates = date(2024, 1, 3), {'RUB': Decimal(1)}, {'RUB': 'Рубль'}
            with patch('main.cbr_rates', return_value=rates):
                result = app.test_cli_runner().invoke(args=['import-market', str(csv), '--date', '2024-01-03'])
            self.assertEqual(result.exit_code, 0, result.output)
            client = app.test_client()
            self.assertEqual(client.post('/api/sync').status_code, 404)
            snapshot = client.get('/api/instruments').json['snapshot']
            data = {'revision': snapshot['revision'], 'positions': [{'isin': ISIN, 'mode': 'quantity', 'amount': 10}]}
            response = client.post('/api/calculate', json=data)
            self.assertEqual(Decimal(response.json['rows'][0]['fairValue']), 9500)
            demo = create_app({**config, 'DATASET': 'demo'}).test_client()
            self.assertEqual(len(demo.get('/api/instruments').json['instruments']), 3)
            archive = create_app({**config, 'DATASET': 'moex'}).test_client()
            self.assertEqual(archive.get('/api/instruments').json['dates'], [])


class CurrencyTest(unittest.TestCase):
    def test_preserves_reference_data_and_effective_date_and_normalizes_nominal(self):
        xml = '''<ValCurs Date="14.12.2026"><Valute>
            <CharCode>JPY</CharCode><Nominal>100</Nominal><Name>Японская иена</Name><Value>50,75</Value>
        </Valute></ValCurs>'''
        actual, rates, names = market.parse_cbr_rates(xml, date(2026, 12, 15))
        self.assertEqual(actual, date(2026, 12, 14))
        self.assertEqual(rates, {'RUB': Decimal(1), 'JPY': Decimal('0.5075')})
        self.assertEqual(names['JPY'], 'Японская иена')
        with self.assertRaises(ValueError):
            market.parse_cbr_rates(xml, date(2026, 12, 13))


class IssConnectionTest(unittest.TestCase):
    def test_history_reads_every_page_and_rejects_repeated_cursor(self):
        day = date.fromisoformat(YESTERDAY)

        def page(index, secid):
            return {
                'history': block({'SECID': secid, 'BOARDID': 'TQOB', 'TRADEDATE': YESTERDAY, 'CLOSE': 99}),
                'history.cursor': block({'INDEX': index, 'TOTAL': 2, 'PAGESIZE': 1}),
            }

        client = moex.IssClient('direct')
        first = page(0, SECID)
        second = page(1, 'SU29025RMFS2')
        with patch.object(moex, 'fetch_iss', side_effect=[first, second]) as fetch:
            self.assertEqual(set(client.history(day)), {SECID, 'SU29025RMFS2'})
            self.assertEqual(fetch.call_args.kwargs['start'], 1)
        with patch.object(moex, 'fetch_iss', side_effect=[first, first]):
            with self.assertRaises(moex.IssUnavailable):
                client.history(day)

    def test_auto_fallback_to_https_relay_preserves_day_and_decimals(self):
        payload = b'Title: ISS\nMarkdown Content:\n{"CLOSE":49.857}'
        responses = [URLError(socket.timeout()), BytesIO(payload), BytesIO(payload)]
        client = moex.IssClient('auto')
        with patch.object(moex, 'urlopen', side_effect=responses) as fetch:
            for day in (YESTERDAY, PREVIOUS):
                result = client.get('/history' + BOARD_PATH, date=day)
                self.assertEqual(result['CLOSE'], Decimal('49.857'))
        direct, retry, next_day = [call.args[0] for call in fetch.call_args_list]
        self.assertTrue(direct.startswith('https://iss.moex.com/iss/history/'))
        self.assertEqual(retry, 'https://r.jina.ai/' + direct)
        self.assertIn(f'date={YESTERDAY}', retry)
        self.assertIn(f'date={PREVIOUS}', next_day)

    def test_direct_mode_does_not_retry_via_third_party(self):
        with patch.object(moex, 'urlopen', side_effect=URLError(socket.timeout())) as fetch:
            with self.assertRaises(moex.IssUnavailable):
                moex.IssClient('direct').get(BOARD_PATH)
        fetch.assert_called_once()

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
