"""Synchronize missing completed days, newest first. One background worker per Flask app."""
import logging
from datetime import timedelta
from threading import Lock, Thread

from . import archive, market, moex
from .risk import InputError


log = logging.getLogger(__name__)


def load_schedules(path, client, report):
    pending = [row[0] for row in archive.missing_schedules(path)]
    for attempt in range(2):
        failed = {}
        consecutive = 0
        for index, secid in enumerate(pending, 1):
            action = 'Повторяем загрузку графиков' if attempt else 'Загружаем графики выплат'
            report(source=client.source, note=f'{action}, {index} из {len(pending)}…')
            try:
                archive.save_schedule(path, secid, client.schedule(secid))
                consecutive = 0
            except moex.IssUnavailable as error:
                failed[secid] = f'{secid}. {error}'
                consecutive += 1
                if consecutive >= 3:
                    return list(failed.values())
        pending = list(failed)
    return list(failed.values())


def refresh(path, mode, today, report):
    client = moex.IssClient(mode)
    reference = {key: bond for key, bond in client.reference().items()
                 if bond['maturity_date'] > today.isoformat()}
    completed = archive.completed_days(path, today)
    errors = []
    first = True
    days = [today - timedelta(days=offset) for offset in range(1, archive.DAYS + 1)]
    pending = [day for day in days if day == days[0] or day.isoformat() not in completed]
    for attempt in range(2):
        failed = {}
        for trade_date in pending:
            action = 'Повторяем загрузку' if attempt else 'Загружаем данные'
            report(source=client.source, note=f'{action} за {trade_date:%d.%m.%Y}…')
            try:
                rows = client.history(trade_date)
                prices = [moex.daily_price(reference[code], row) for code, row in rows.items() if code in reference]
                if rows and reference and not prices:
                    raise moex.IssUnavailable('В истории нет выпусков из справочника ИСС.')
                try:
                    rates = market.cbr_rates(trade_date)
                except InputError as error:
                    rates = None
                    errors.append(f'{trade_date:%d.%m.%Y}. {error}')
                archive.save_day(path, today, trade_date, prices, rates, client.source,
                                 reference=reference if first else None)
                first = False
            except moex.IssUnavailable as error:
                failed[trade_date] = f'{trade_date:%d.%m.%Y}. {error}'
                if len(failed) >= 3:
                    raise
        pending = list(failed)
    errors.extend(failed.values())
    errors.extend(load_schedules(path, client, report))
    report(source=client.source)
    if errors:
        raise moex.IssUnavailable('Обновление частичное. ' + errors[0])


class MarketSync:
    def __init__(self, path, mode):
        self.path = path
        self.mode = mode
        self.lock = Lock()
        self.attempted = None
        self.state = dict(running=False, error=None, note=None, source=None)

    def report(self, **fields):
        with self.lock:
            self.state.update(fields)

    def status(self):
        with self.lock:
            return dict(self.state, target=archive.window(moex.today())[1])

    def start(self, *, force=False, background=True):
        today = moex.today()
        with self.lock:
            if self.state['running'] or (not force and self.attempted == today):
                return
            self.attempted = today
            if (not force and len(archive.completed_days(self.path, today)) == archive.DAYS
                    and not archive.missing_schedules(self.path)):
                return
            self.state.update(running=True, error=None, note='Проверяем справочник Мосбиржи…')
        if background:
            Thread(target=self._run, args=(today,), name='market-sync', daemon=True).start()
        else:
            self._run(today)

    def _run(self, today):
        error = None
        try:
            refresh(self.path, self.mode, today, self.report)
        except (moex.IssUnavailable, InputError) as exc:
            error = str(exc)
            log.warning('%s', error)
        except Exception:
            log.exception('Сбой обновления архива')
            error = 'Не удалось сохранить данные торгов. Проверьте журнал сервера.'
        finally:
            self.report(running=False, note=None, error=error)
