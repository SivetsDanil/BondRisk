import { $, node, number, restoreWatches, searchBonds, setWatch, shortDate, startArchive, watches } from './archive.js';

const list = $('archive-bonds');
const search = $('archive-search');
const more = $('archive-more');
const pageSize = 40;
let items = [];
let found = [];
let date;

function renderWatch(button, bond) {
  const watched = watches.has(bond.isin);
  button.textContent = watched ? 'Убрать из наблюдения' : 'Отслеживать';
  button.setAttribute('aria-label', `${button.textContent} · ${bond.name}`);
  button.classList.toggle('watched', watched);
}

function renderBond(bond) {
  const row = node('li');
  const label = node('div');
  const coupon = { fixed: 'фиксированный купон', floating: 'плавающий купон' }[bond.coupon_type];
  const maturity = bond.maturity_date && `погашение ${shortDate(bond.maturity_date)}`;
  const terms = [bond.isin, bond.currency, coupon, maturity].filter(Boolean).join(' · ');
  label.append(node('strong', bond.name, 'name'), node('span', terms, 'hint'));
  if (bond.issue) label.append(node('p', bond.issue, 'error'));

  const price = bond.quote_percent == null ? '—' : `${number.format(bond.quote_percent)}%`;
  const quote = node('div', undefined, 'archive-quote');
  quote.append(node('strong', price, 'num'));
  if (bond.quote_percent != null) quote.append(node('span', ' от номинала', 'hint'));

  const actions = node('div', undefined, 'archive-actions');
  const watch = node('button', undefined, 'button button-plain');
  watch.type = 'button';
  watch.id = `watch-${bond.isin}`;
  renderWatch(watch, bond);
  watch.addEventListener('click', () => {
    setWatch(bond.isin, watches.has(bond.isin) ? null : bond.name);
    renderWatch(watch, bond);
  });
  actions.append(watch);
  if (bond.available === false) {
    actions.append(node('span', 'Нет расчёта', 'hint'));
  } else {
    const link = node('a', 'К расчёту', 'button button-primary');
    link.id = `calculate-${bond.isin}`;
    link.href = `/?${new URLSearchParams({ date, isin: bond.isin })}`;
    link.setAttribute('aria-label', `К расчёту · ${bond.name} за ${shortDate(date)}`);
    actions.append(link);
  }
  row.append(label, quote, actions);
  return row;
}

function appendBonds(count = pageSize) {
  const start = list.childElementCount;
  const rows = found.slice(start, start + count).map(renderBond);
  list.append(...rows);
  list.hidden = !found.length;
  more.hidden = list.childElementCount >= found.length;
  $('archive-summary').textContent = found.length
    ? `Показано выпусков за ${shortDate(date)} — ${list.childElementCount} из ${found.length}.`
    : 'Выпусков не найдено. Проверьте название или ISIN.';
  if (start) rows[0].querySelector('button').focus();
}

function filter(count = pageSize) {
  found = searchBonds(items, search.value);
  list.replaceChildren();
  appendBonds(count);
}

$('archive-date').addEventListener('change', event => {
  const params = new URLSearchParams({ date: event.target.value });
  if (search.value.trim()) params.set('q', search.value.trim());
  // При возврате кнопкой браузера выбранная дата должна соответствовать списку этой страницы.
  event.target.value = date || '';
  location.search = params;
});
search.addEventListener('input', () => filter());
more.addEventListener('click', () => appendBonds());
restoreWatches(() => {
  list.querySelectorAll('button').forEach((button, index) => renderWatch(button, found[index]));
});

startArchive((data, refresh) => {
  date = data.snapshot.market_date;
  items = data.instruments;
  if (!refresh) {
    search.value = new URLSearchParams(location.search).get('q')?.slice(0, 80) ?? '';
    search.disabled = false;
  }
  const activeId = list.contains(document.activeElement) && document.activeElement.id;
  filter(Math.max(pageSize, list.childElementCount));
  if (activeId) $(activeId)?.focus({ preventScroll: true });
});
