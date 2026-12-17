export const $ = id => document.getElementById(id);
export const number = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 4 });
export const shortDate = date => date.split('-').reverse().join('.');

export function node(tag, label, className) {
  const element = document.createElement(tag);
  if (label !== undefined) element.textContent = label;
  if (className) element.className = className;
  return element;
}

export async function request(path, options) {
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error('Не удалось связаться с сервером калькулятора. Проверьте подключение.');
  }
  if (!response.headers.get('Content-Type')?.includes('application/json')) {
    throw new Error('Сервер сейчас недоступен. Повторите попытку.');
  }
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(data.error ?? 'Ошибка сервера.');
    error.status = response.status;
    throw error;
  }
  return data;
}

export function isValidIsin(isin) {
  if (!/^[A-Z]{2}[A-Z0-9]{9}[0-9]$/.test(isin)) return false;
  const digits = isin.replace(/[A-Z]/g, letter => String(letter.charCodeAt(0) - 55));
  const total = Array.from(digits).reverse().reduce((sum, digit, index) => {
    const value = Number(digit) * (index % 2 ? 2 : 1);
    return sum + (value > 9 ? value - 9 : value);
  }, 0);
  return total % 10 === 0;
}

export function searchBonds(bonds, text) {
  const normalize = value => value.toLowerCase().replace(/ё/g, 'е').replace(/\s/g, '');
  const query = normalize(text);
  return query ? bonds.filter(bond => normalize(bond.name).includes(query) || normalize(bond.isin).includes(query)) : bonds;
}

// Список выпусков общий для всех дат. Цены загружаются заново для выбранного дня.
const watchPrefix = 'bondrisk.watch.';
export const watches = new Map();

function storageError() {
  $('watch-storage-error').textContent = 'Браузер ограничил доступ к списку наблюдения. Изменения могут не сохраниться.';
  $('watch-storage-error').hidden = false;
}

export function restoreWatches(onChange) {
  function read() {
    try {
      watches.clear();
      for (let index = 0; index < localStorage.length; index += 1) {
        const key = localStorage.key(index);
        if (!key?.startsWith(watchPrefix)) continue;
        const isin = key.slice(watchPrefix.length);
        if (isValidIsin(isin)) watches.set(isin, { isin, name: localStorage.getItem(key) || isin });
      }
    } catch {
      storageError();
    }
  }
  read();
  window.addEventListener('storage', event => {
    if (event.key && !event.key.startsWith(watchPrefix)) return;
    read();
    onChange();
  });
  window.addEventListener('pageshow', event => {
    if (!event.persisted) return;
    read();
    onChange();
  });
}

export function setWatch(isin, name) {
  if (name) watches.set(isin, { isin, name });
  else watches.delete(isin);
  try {
    if (name) localStorage.setItem(watchPrefix + isin, name);
    else localStorage.removeItem(watchPrefix + isin);
  } catch {
    storageError();
  }
}

function showDates(dates, date) {
  const select = $('archive-date');
  if (!select) return;
  const selected = dates.includes(date) ? date : '';
  if (select.dataset.days === dates.join() && select.value === selected) return;
  select.dataset.days = dates.join();
  const choices = dates.map(day => new Option(shortDate(day), day));
  if (!selected) {
    const empty = new Option(dates.length ? 'Выберите дату' : 'Нет данных', '');
    empty.disabled = true;
    choices.unshift(empty);
  }
  select.replaceChildren(...choices);
  select.value = selected;
  select.disabled = dates.length === 0;
}

function bindDate(date) {
  if ($('market-date')) $('market-date').textContent = shortDate(date);
  for (const link of document.querySelectorAll('[data-market-link]')) {
    const url = new URL(link.href);
    url.searchParams.set('date', date);
    link.href = url.href;
  }
}

export function startArchive(onReady) {
  const status = $('sync-status');
  const retry = $('sync-retry');
  const source = $('archive-source');
  let date = new URLSearchParams(location.search).get('date');
  let previous;

  async function load(restart = false) {
    retry.hidden = true;
    try {
      if (restart) {
        status.textContent = 'Повторяем загрузку итогов торгов…';
        await request('/api/sync', { method: 'POST' });
      }
      const path = date ? `/api/instruments?date=${encodeURIComponent(date)}` : '/api/instruments';
      const data = await request(path, { cache: 'no-store' });
      const { dates, snapshot, instruments, sync } = data;
      const day = snapshot?.market_date;
      const waiting = !date && sync.running && !sync.target_checked && day !== sync.target;
      const ready = !waiting && Boolean(day) && (!date || date === day) && instruments.length > 0;
      const target = shortDate(sync.target);
      const messages = [];
      if (sync.running && !sync.note) messages.push('Обновляем архив и графики выплат…');
      if (!sync.running && sync.error) messages.push(sync.error);
      if (sync.note) messages.push(sync.note);

      showDates(dates, ready ? day : date);
      if (ready) {
        // После открытия сценария фоновая загрузка не меняет его дату.
        if (!previous) bindDate(day);
        date = day;
        const current = JSON.stringify([snapshot.revision, instruments]);
        if (previous !== current || !sync.running) await onReady(data, Boolean(previous));
        previous = current;
        if (day !== sync.target) messages.push(`Показаны данные за ${shortDate(day)}.`);
        else if (!messages.length) messages.push(`Итоги торгов за ${target}.`);
      } else if (!sync.running || date) {
        messages.push(date ? 'За выбранную дату нет котировок.' : 'В архиве пока нет котировок.');
        if (dates.length) messages.push('Выберите другую дату в справочнике.');
      }
      status.textContent = messages.join(' ');
      status.classList.toggle('sync-error', Boolean(sync.error && !sync.running));
      source.textContent = ['ОФЗ', 'режим TQOB', sync.source].filter(Boolean).join(' · ');
      if (sync.running) window.setTimeout(load, 2500);
      else {
        retry.textContent = ready && !sync.error ? 'Обновить архив' : 'Повторить загрузку';
        retry.hidden = false;
      }
    } catch (error) {
      status.textContent = error.message;
      status.classList.add('sync-error');
      if (error.status === 400 && date) {
        const reset = node('a', 'Выбрать доступную дату');
        reset.href = '/instruments/';
        status.append(' ', reset);
      } else {
        retry.hidden = false;
      }
    }
  }
  retry.addEventListener('click', () => load(true));
  load();
}
