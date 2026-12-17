import os
import socket
from contextlib import ExitStack, closing
from datetime import date
from errno import EACCES, EADDRINUSE
from pathlib import Path

import click
from flask import Flask, render_template
from waitress import create_server

from bond_risk import archive, catalog
from bond_risk.api import api
from bond_risk.market import cbr_rates, load_market_csv
from bond_risk.risk import MAX_POSITIONS, InputError
from bond_risk.sync import MarketSync


ROOT = Path(__file__).resolve().parent


def create_app(test_config=None):
    app = Flask(__name__, instance_path=str(ROOT / 'instance'))
    default_database = Path(app.instance_path) / 'catalog.sqlite3'
    app.config.update(
        DATABASE=os.environ.get('DV01_DATABASE', str(default_database)),
        DATASET=os.environ.get('DV01_DATASET', 'moex'),
        ISS_MODE=os.environ.get('DV01_ISS_MODE', 'auto'),
        MAX_CONTENT_LENGTH=64 * 1024,
    )
    if test_config is not None:
        app.config.update(test_config)

    database = app.config['DATABASE']
    dataset = app.config['DATASET']
    if dataset not in ('moex', 'demo', 'market'):
        raise ValueError('DV01_DATASET должен быть moex, demo или market.')
    catalog.initialize(database)
    if dataset == 'moex' and Path(database).resolve() == default_database.resolve():
        archive.seed_empty_archive(database)
    app.extensions['market_sync'] = MarketSync(database, app.config['ISS_MODE'])
    app.register_blueprint(api)

    @app.get('/index.html')
    @app.get('/')
    def index():
        return render_template('index.html', dataset=dataset, max_positions=MAX_POSITIONS)

    @app.get('/instruments.html')
    @app.get('/instruments/')
    def instruments():
        if dataset == 'moex':
            return render_template('instruments.html', dataset=dataset, instruments=[])
        with closing(catalog.connect(database)) as db:
            bonds = catalog.list_bonds(db, dataset)
        return render_template('instruments.html', dataset=dataset, instruments=bonds)

    @app.get('/method.html')
    @app.get('/method/')
    def method():
        return render_template('method.html')

    @app.cli.command('sync-market')
    def sync_market():
        worker = app.extensions['market_sync']
        worker.start(force=True, background=False)
        status = worker.status()
        if status['error']:
            raise click.ClickException(status['error'])
        with closing(catalog.connect(database)) as db:
            days, rows = db.execute('SELECT count(DISTINCT trade_date), count(*) FROM bond_prices').fetchone()
        click.echo(f"{status['source']}. Торговых дней: {days}. Записей по облигациям: {rows}.")

    @app.cli.command('import-market')
    @click.argument('csv_path', type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.option('--date', 'market_date', required=True, type=click.DateTime(formats=['%Y-%m-%d']))
    def import_market(csv_path, market_date):
        date_requested = market_date.date()
        if date_requested > date.today():
            raise click.ClickException('Дата рыночного снимка находится в будущем.')
        try:
            fx_date, rates, _ = cbr_rates(date_requested)
            bonds = load_market_csv(csv_path, rates)
            catalog.replace_market(database, bonds, date_requested, fx_date)
        except (InputError, OSError, UnicodeError) as error:
            raise click.ClickException(str(error)) from error
        click.echo(f'Загружено бумаг: {len(bonds)}. Курсы Банка России от {fx_date:%d.%m.%Y}.')

    return app


def port_unavailable(error):
    return error.errno in (EACCES, EADDRINUSE, 10013, 10048)


def local_listener():
    for port in (8080, 8000, 0):
        listener = socket.socket()
        try:
            listener.bind(('127.0.0.1', port))
        except OSError as error:
            listener.close()
            if not port or not port_unavailable(error):
                raise
        else:
            return listener


def main():
    app = create_app()
    host = os.environ.get('DV01_HOST', '127.0.0.1')
    configured_port = os.environ.get('PORT')
    with ExitStack() as stack:
        if host == '127.0.0.1' and configured_port is None:
            listener = stack.enter_context(local_listener())
            listen = {'sockets': [listener]}
        else:
            listen = {'host': host, 'port': int(configured_port) if configured_port is not None else 8080}
        try:
            server = create_server(app, max_request_body_size=app.config['MAX_CONTENT_LENGTH'], **listen)
        except OSError as error:
            if 'port' not in listen or not port_unavailable(error):
                raise
            raise SystemExit(f"Порт {listen['port']} занят или недоступен. Укажите свободный порт через PORT.") from error
        addresses = getattr(server, 'effective_listen', None)
        if addresses is None:
            addresses = [(server.effective_host, server.effective_port)]
        for address, port in addresses:
            if ':' in address:
                address = f'[{address}]'
            print(f'Справочник облигаций: http://{address}:{port}/instruments/', flush=True)
            print(f'Экран расчёта DV01: http://{address}:{port}', flush=True)
        if app.config['DATASET'] == 'moex':
            app.extensions['market_sync'].start()
        server.run()


if __name__ == '__main__':
    main()
