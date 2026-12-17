from contextlib import closing, contextmanager

from flask import Blueprint, current_app, jsonify, request

from . import archive, catalog, moex
from .risk import InputError, calculate_scenario, is_valid_isin, normalize_isin


api = Blueprint('api', __name__)


@contextmanager
def read_database():
    with closing(catalog.connect(current_app.config['DATABASE'])) as db:
        db.execute('BEGIN')
        yield db


def require_moex():
    if current_app.config['DATASET'] != 'moex':
        raise moex.BondNotFound('Архив торгов доступен в режиме Московской биржи.')


def selected_day(db, requested, dates=None):
    parsed = moex.day(requested)
    if requested is not None and (not parsed or parsed.isoformat() != requested):
        raise InputError('Укажите дату в формате ГГГГ-ММ-ДД.')
    if dates is None:
        dates = archive.dates(db)
    if not dates or (requested and requested not in dates):
        return None
    snapshot = archive.snapshot(db, requested or dates[0])
    # The archive records the transport as well. Show only the quote provider on the site.
    snapshot['source'] = moex.ISS_SOURCE
    return snapshot


def public_iss_error(message):
    return message.replace(moex.RELAY_HOST, '«Резервный канал»')


def public_sync_status(worker):
    status = worker.status()
    if status['source']:
        status['source'] = moex.ISS_SOURCE
    if status['error']:
        status['error'] = public_iss_error(status['error'])
    return status


def require_day(db, requested):
    snapshot = selected_day(db, requested)
    if not snapshot:
        raise moex.BondNotFound('Нет сохранённых торгов за выбранную дату. Проверьте даты в справочнике.')
    return snapshot


@api.get('/healthz')
def health():
    with read_database() as db:
        db.execute('SELECT count(*) FROM archive_days').fetchone()
    return {'status': 'ok'}


@api.post('/api/sync')
def sync_market():
    require_moex()
    worker = current_app.extensions['market_sync']
    worker.start(force=True)
    status = public_sync_status(worker)
    return {'sync': status}, 202 if status['running'] else 200


@api.get('/api/instruments')
def instruments():
    dataset = current_app.config['DATASET']
    if dataset != 'moex':
        with read_database() as db:
            return {'dataset': dataset, 'snapshot': catalog.snapshot(db, dataset),
                    'instruments': [catalog.encode_bond(bond) for bond in catalog.list_bonds(db, dataset)]}

    worker = current_app.extensions['market_sync']
    if not current_app.testing:
        worker.start()
    status = public_sync_status(worker)
    with read_database() as db:
        dates = archive.dates(db)
        snapshot = selected_day(db, request.args.get('date'), dates)
        bonds = list(archive.list_bonds(db, snapshot['market_date'])) if snapshot else []
        status['target_checked'] = bool(db.execute(
            'SELECT 1 FROM archive_days WHERE market_date=?', (status['target'],)).fetchone())
        if snapshot:
            status['source'] = snapshot['source']
        if status['target_checked'] and not status['running'] and not status['error'] and status['target'] not in dates:
            target = moex.day(status['target'])
            status['note'] = f'За {target:%d.%m.%Y} в архиве нет торгов.'
        return {'dataset': dataset, 'dates': dates, 'snapshot': snapshot, 'instruments': bonds, 'sync': status}


@api.get('/api/instruments/search')
def search_instruments():
    require_moex()
    query = request.args.get('q', '').strip().casefold()
    if query and not 3 <= len(query) <= 80:
        raise InputError('Введите от 3 до 80 символов для поиска облигаций.')
    with read_database() as db:
        snapshot = selected_day(db, request.args.get('date'))
        bonds = archive.list_bonds(db, snapshot['market_date']) if snapshot else []
        return {'instruments': [b for b in bonds if query in b['name'].casefold() or query in b['isin'].casefold()]}


def instrument_data(isin, price_only):
    require_moex()
    isin = normalize_isin(isin)
    if not is_valid_isin(isin):
        raise InputError('Проверьте ISIN и его контрольную цифру.')
    with read_database() as db:
        return archive.quote(db, require_day(db, request.args.get('date')), isin, price_only=price_only)


@api.get('/api/instruments/<isin>')
def instrument(isin):
    return instrument_data(isin, False)


@api.get('/api/instruments/<isin>/quote')
def instrument_quote(isin):
    return instrument_data(isin, True)


@api.post('/api/calculate')
def calculate():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return {'error': 'Передайте объект JSON со списком позиций.'}, 400
    dataset = current_app.config['DATASET']
    positions = data.get('positions')
    with read_database() as db:
        if dataset == 'moex':
            snapshot = require_day(db, data.get('date'))
            if 'revision' in data and data['revision'] != snapshot['revision']:
                return {'error': 'Данные торгов обновились. Перезагрузите страницу.'}, 409
            quotes = {}

            def find_bond(isin):
                if isin not in quotes:
                    quotes[isin] = archive.quote(db, snapshot, isin)
                return catalog.decode_bond(quotes[isin]['instrument'])

            result = calculate_scenario(positions, find_bond)
            result['quotes'] = list(quotes.values())
        else:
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
    return {'error': public_iss_error(str(error))}, 503


@api.app_errorhandler(413)
def too_large(_error):
    return {'error': 'Запрос слишком большой.'}, 413
