from contextlib import closing
from time import time

from flask import Blueprint, current_app, jsonify, request

from . import catalog, moex
from .risk import InputError, calculate_scenario, is_valid_isin, normalize_isin


api = Blueprint('api', __name__)
MOEX_CACHE_SECONDS = 60


def moex_instrument(isin):
    database = current_app.config['DATABASE']
    fetched_at = time()
    quote = catalog.recent_quote(database, isin, fetched_at - MOEX_CACHE_SECONDS)
    if quote is not None:
        return quote
    bond, metadata = moex.load_bond(isin)
    quote = {'instrument': catalog.encode_bond(bond), **metadata}
    catalog.save_quote(database, isin, fetched_at, quote)
    return quote


def require_moex_isin(isin):
    isin = normalize_isin(isin)
    if not is_valid_isin(isin):
        raise InputError('Проверьте ISIN и его контрольную цифру.')
    if current_app.config['DATASET'] != 'moex':
        raise moex.BondNotFound('Котировки ИСС доступны в режиме Московской биржи.')
    return isin


@api.get('/healthz')
def health():
    with closing(catalog.connect(current_app.config['DATABASE'])) as db:
        db.execute('SELECT count(*) FROM instruments').fetchone()
    return {'status': 'ok'}


@api.get('/api/instruments')
def instruments():
    dataset = current_app.config['DATASET']
    if dataset == 'moex':
        return {'dataset': dataset, 'snapshot': None, 'instruments': [], 'examples': moex.EXAMPLES}
    with closing(catalog.connect(current_app.config['DATABASE'])) as db:
        db.execute('BEGIN')
        return {'dataset': dataset, 'snapshot': catalog.snapshot(db, dataset),
                'instruments': [catalog.encode_bond(bond) for bond in catalog.list_bonds(db, dataset)]}


@api.get('/api/instruments/search')
def search_instruments():
    if current_app.config['DATASET'] != 'moex':
        raise moex.BondNotFound('Поиск выпусков доступен в режиме Московской биржи.')
    query = request.args.get('q', '').strip()
    if query and not 3 <= len(query) <= 80:
        raise InputError('Введите от 3 до 80 символов для поиска облигаций.')
    return {'instruments': moex.search_bonds(query)}


@api.get('/api/instruments/<isin>')
def instrument(isin):
    return jsonify(moex_instrument(require_moex_isin(isin)))


@api.get('/api/instruments/<isin>/quote')
def instrument_quote(isin):
    isin = require_moex_isin(isin)
    database = current_app.config['DATABASE']
    cached = catalog.recent_quote(database, isin, time() - MOEX_CACHE_SECONDS)
    if cached is not None and 'change_pp' in cached:
        return {key: cached['instrument'][key] for key in ('isin', 'name', 'quote_percent')} | {
            key: cached[key] for key in ('quote_date', 'quote_time', 'quote_type', 'change_pp')
        }
    return moex.load_quote(isin)


@api.post('/api/calculate')
def calculate():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return {'error': 'Передайте объект JSON со списком позиций.'}, 400
    dataset = current_app.config['DATASET']
    positions = data.get('positions')
    if dataset == 'moex':
        quotes = {}

        def find_bond(isin):
            if isin not in quotes:
                quotes[isin] = moex_instrument(isin)
            return catalog.decode_bond(quotes[isin]['instrument'])

        result = calculate_scenario(positions, find_bond)
        result['quotes'] = list(quotes.values())
        return jsonify(result)

    with closing(catalog.connect(current_app.config['DATABASE'])) as db:
        db.execute('BEGIN')
        if dataset == 'market':
            snapshot = catalog.snapshot(db, dataset)
            if snapshot is None or data.get('revision') != snapshot['revision']:
                return {'error': 'Справочник обновился. Перезагрузите страницу.'}, 409
        result = calculate_scenario(positions, lambda isin: catalog.find_bond(db, dataset, isin))
    return jsonify(result)


@api.errorhandler(InputError)
def invalid_input(error):
    return {'error': str(error)}, 400


@api.errorhandler(moex.BondNotFound)
def bond_not_found(error):
    return {'error': str(error)}, 404


@api.errorhandler(moex.IncompleteMarketData)
def incomplete_market_data(error):
    return {'error': str(error)}, 422


@api.errorhandler(moex.IssUnavailable)
def iss_unavailable(error):
    return {'error': str(error)}, 503


@api.app_errorhandler(413)
def too_large(_error):
    return {'error': 'Запрос слишком большой.'}, 413
