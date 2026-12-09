(function () {
  'use strict';

  const $ = id => document.getElementById(id);
  const currency = new Intl.NumberFormat('ru-RU', { style: 'currency', currency: 'RUB' });
  const number = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 4 });
  const money = value => currency.format(Math.abs(value) < 0.005 ? 0 : value);
  const signedMoney = value => value >= 0.005 ? `+${money(value)}` : money(value);
  const maxPositions = Number(document.body.dataset.maxPositions);
  const liveMarket = document.body.dataset.dataset === 'moex';
  const bondPicker = $('bond-picker');
  const bondSearch = $('bond-search');
  const watchButton = $('watch-bond');
  const watches = new Map();
  const watchPrefix = 'bondrisk.watch.';
  const watchQuotePrefix = 'bondrisk.watch-quote.';
  const instruments = new Map();
  const pendingQuotes = new Map();
  const quoteTimes = new Map();
  const findInstrument = isin => instruments.get(isin);
  let positions = [];
  let editing = -1;
  let revision = 0;
  let result = null;
  let calculating = false;
  let loading = true;
  let saving = false;
  let marketRevision = null;
  let quickBonds = [];
  let defaultBonds = null;
  let searchTimer;
  let searchRequest;
  let selectedBond = null;
  let refreshingWatches = false;

  async function request(path, options) {
    const response = await fetch(path, options);
    if (!response.ok && !response.headers.get('Content-Type')?.includes('application/json')) {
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

  function node(tag, label, className) {
    const element = document.createElement(tag);
    if (label !== undefined) element.textContent = label;
    if (className) element.className = className;
    return element;
  }

  function showLookupStatus(message) {
    $('isin-status').textContent = message;
    $('isin-status').hidden = !message;
  }

  function rememberQuote({ instrument, ...metadata }) {
    instruments.set(instrument.isin, { ...instrument, ...metadata });
    quoteTimes.set(instrument.isin, Date.now());
  }

  async function loadQuote(isin) {
    if (Date.now() - quoteTimes.get(isin) < 60_000) return;
    if (!pendingQuotes.has(isin)) {
      pendingQuotes.set(isin, request(`/api/instruments/${isin}`)
        .then(rememberQuote).finally(() => pendingQuotes.delete(isin)));
    }
    await pendingQuotes.get(isin);
  }

  async function lookupIsin() {
    const isin = $('isin').value.trim().toUpperCase();
    showLookupStatus('');
    syncFields();
    if (!liveMarket || !isValidIsin(isin)) return;
    if (Date.now() - quoteTimes.get(isin) < 60_000) return;
    showLookupStatus('Загружаем данные Московской биржи…');
    let message = '';
    try {
      await loadQuote(isin);
    } catch (error) {
      message = error.message;
    }
    if (isin === $('isin').value.trim().toUpperCase()) {
      showLookupStatus(message);
      syncFields();
    }
  }

  const shortDate = date => date.split('-').reverse().join('.');

  function quoteDetails(instrument) {
    if (!instrument.quote_date) return '';
    const kind = instrument.quote_type === 'last' ? 'последняя сделка' : 'цена предыдущих торгов';
    const time = instrument.quote_time ? ` ${instrument.quote_time} МСК` : '';
    return `${kind} ${shortDate(instrument.quote_date)}${time}`;
  }

  function syncFields() {
    const isin = $('isin').value.trim().toUpperCase();
    const instrument = findInstrument(isin);
    const rubMode = $('mode').value === 'rub';
    $('amount-label').textContent = rubMode ? 'Стоимость позиции, ₽' : 'Количество бумаг';
    $('amount').placeholder = rubMode ? 'Например, 9 500' : 'Например, 10';
    $('instrument-info').hidden = !instrument;
    $('position-preview').hidden = true;
    if (watchButton) {
      const watched = watches.has(isin);
      watchButton.textContent = watched ? 'Облигация под наблюдением' : 'Отслеживать облигацию';
      watchButton.disabled = watched || !isValidIsin(isin);
    }
    if (!instrument) return;

    $('instrument-name').textContent = instrument.name;
    const coupon = instrument.coupon_type === 'floating'
      ? `Плавающий купон · выплат в год: ${instrument.payments_per_year}` : 'Фиксированный купон';
    const quote = `${number.format(instrument.quote_percent)}%`;
    const face = `${number.format(instrument.face_value)} ${instrument.currency}`;
    const fxDate = instrument.fx_date ? ` (ЦБ РФ, ${shortDate(instrument.fx_date)})` : '';
    const fx = `${number.format(instrument.fx_to_rub)} ₽${fxDate}`;
    const source = instrument.source ? ` · ${instrument.source}` : '';
    const quoted = instrument.quote_date ? ` (${quoteDetails(instrument)})` : '';
    $('instrument-terms').textContent = `${coupon} · номинал ${face} · котировка ${quote}${quoted} · курс ${fx}${source}`;
    const amount = parseAmount();
    if (!rubMode && isValidAmount(amount, 'quantity')) {
      const position = { isin, mode: 'quantity', amount };
      $('position-preview').textContent = `Стоимость позиции ${money(previewValue(position))}`;
      $('position-preview').hidden = false;
    }
  }

  function clearError() {
    $('form-error').hidden = true;
    $('isin').removeAttribute('aria-invalid');
    $('amount').removeAttribute('aria-invalid');
    bondSearch?.removeAttribute('aria-invalid');
  }

  function showFormError(message, field) {
    $('form-error').textContent = message;
    $('form-error').hidden = false;
    if (field) {
      field.setAttribute('aria-invalid', 'true');
      field.focus();
    }
  }

  function parseAmount() {
    const raw = $('amount').value.trim().replace(/^−/, '-');
    if (!/^[+-]?(?:\d+|\d{1,3}(?:[ \u00a0\u202f]\d{3})+)(?:[.,]\d+)?$/.test(raw)) return '';
    return raw.replace(/[ \u00a0\u202f]/g, '').replace(',', '.');
  }

  function isValidAmount(amount, mode) {
    if (!amount || Number(amount) === 0 || Math.abs(Number(amount)) > 1e12) return false;
    const fraction = (amount.split('.')[1] ?? '').replace(/0+$/, '');
    return fraction.length <= (mode === 'quantity' ? 0 : 2);
  }

  function isValidIsin(isin) {
    if (!/^[A-Z]{2}[A-Z0-9]{9}[0-9]$/.test(isin)) return false;
    const digits = isin.replace(/[A-Z]/g, letter => String(letter.charCodeAt(0) - 55));
    const total = Array.from(digits).reverse().reduce((sum, digit, index) => {
      const value = Number(digit) * (index % 2 ? 2 : 1);
      return sum + (value > 9 ? value - 9 : value);
    }, 0);
    return total % 10 === 0;
  }

  function previewValue(position) {
    const instrument = findInstrument(position.isin);
    if (position.mode === 'rub') return Number(position.amount);
    return Number(position.amount) * instrument.face_value * (instrument.quote_percent / 100) * instrument.fx_to_rub;
  }

  function resetForm() {
    $('position-form').reset();
    if (bondPicker) bondPicker.open = false;
    selectedBond = null;
    editing = -1;
    $('form-heading').textContent = 'Новая позиция';
    $('save-position').textContent = 'Добавить позицию';
    $('cancel-edit').hidden = true;
    clearError();
    showLookupStatus('');
    syncFields();
    renderResult();
  }

  async function addOrUpdate(event) {
    event.preventDefault();
    if (loading || saving) return;
    clearError();
    const isin = $('isin').value.trim().toUpperCase();
    if (bondPicker && !isin) {
      bondPicker.open = true;
      return showFormError('Выберите облигацию из списка или введите ISIN.', bondSearch);
    }
    if (!isValidIsin(isin)) return showFormError('Проверьте ISIN и его контрольную цифру.', $('isin'));
    if (editing === -1 && positions.length >= maxPositions) {
      return showFormError(`Допустимо до ${maxPositions} позиций.`);
    }

    const position = { isin, mode: $('mode').value, amount: parseAmount() };
    if (!isValidAmount(position.amount, position.mode)) {
      const message = position.mode === 'quantity'
        ? 'Введите целое ненулевое количество бумаг по модулю не больше 10¹².'
        : 'Введите ненулевую сумму с точностью до копеек по модулю не больше 10¹².';
      return showFormError(message, $('amount'));
    }
    const activeEdit = editing;
    const activeRevision = revision;
    if (liveMarket) {
      saving = true;
      $('save-position').disabled = true;
      let errorMessage = '';
      try {
        await loadQuote(isin);
      } catch (error) {
        errorMessage = error.message;
      } finally {
        saving = false;
        $('save-position').disabled = false;
      }
      if (activeEdit !== editing || activeRevision !== revision || isin !== $('isin').value.trim().toUpperCase()
          || position.amount !== parseAmount() || position.mode !== $('mode').value) return;
      if (errorMessage) {
        showLookupStatus('');
        return showFormError(errorMessage, $('isin'));
      }
    }
    if (!findInstrument(isin)) return showFormError('В выбранном справочнике нет бумаги с таким ISIN.', $('isin'));
    if (editing === -1) positions.push(position);
    else positions[editing] = position;
    resetForm();
    positionsChanged();
    $('isin').focus();
  }

  function editPosition(index) {
    editing = index;
    const position = positions[index];
    $('isin').value = position.isin;
    $('mode').value = position.mode;
    $('amount').value = String(position.amount).replace('.', ',');
    $('form-heading').textContent = 'Редактирование позиции';
    $('save-position').textContent = 'Сохранить изменения';
    $('cancel-edit').hidden = false;
    clearError();
    lookupIsin();
    renderResult();
    $('isin').focus();
  }

  function removePosition(index) {
    positions.splice(index, 1);
    if (editing === index) resetForm();
    else if (editing > index) editing -= 1;
    positionsChanged();
    $('isin').focus();
  }

  function positionsChanged() {
    revision += 1;
    result = null;
    render();
  }

  function render() {
    $('position-count').textContent = positions.length;
    $('position-count').setAttribute('aria-label', `Количество позиций: ${positions.length}`);
    $('positions-empty').hidden = positions.length > 0;
    $('table-wrapper').hidden = positions.length === 0;
    renderResult();

    $('position-rows').replaceChildren(...positions.map((position, index) => {
      const instrument = findInstrument(position.isin);
      const row = node('tr');
      const bond = node('td');
      bond.append(node('span', instrument.name, 'name'), node('span', position.isin, 'isin-id'));
      if (instrument.quote_date) {
        bond.append(node('span', `${number.format(instrument.quote_percent)}% · ${quoteDetails(instrument)}`, 'isin-id'));
      }
      const amount = position.mode === 'quantity' ? `${number.format(position.amount)} шт.` : 'Прямой ввод';
      const side = position.amount < 0 ? 'Шорт' : 'Лонг';
      const input = node('td');
      input.dataset.label = 'Позиция';
      input.append(node('span', amount, 'num'), node('span', side, 'isin-id'));
      const values = result?.rows[index];
      const actions = node('td');
      actions.dataset.label = 'Действия';
      const group = node('div', undefined, 'row-actions');
      const edit = node('button', 'Изменить', 'row-button');
      edit.type = 'button';
      edit.setAttribute('aria-label', `Изменить позицию ${index + 1}, ${position.isin}`);
      edit.addEventListener('click', () => editPosition(index));
      const remove = node('button', 'Удалить', 'row-button remove');
      remove.type = 'button';
      remove.setAttribute('aria-label', `Удалить позицию ${index + 1}, ${position.isin}`);
      remove.addEventListener('click', () => removePosition(index));
      group.append(edit, remove);
      actions.append(group);
      const cost = node('td', money(values?.fairValue ?? previewValue(position)), 'num');
      cost.dataset.label = 'Стоимость';
      const dv01 = node('td', values ? signedMoney(values.dv01) : '—', 'num');
      dv01.dataset.label = 'DV01';
      row.append(bond, input, cost, dv01, actions);
      return row;
    }));
  }

  function renderResult() {
    $('calculate').disabled = loading || calculating || editing !== -1 || positions.length === 0;
    const value = $('result-value');
    const detail = $('result-detail');
    value.textContent = result ? signedMoney(result.total) : '—';
    value.dataset.sign = result?.total <= -0.005 ? 'negative' : '';

    if (calculating) detail.textContent = 'Выполняется расчёт…';
    else if (editing !== -1) detail.textContent = 'Сохраните или отмените правку перед расчётом.';
    else if (result?.total >= 0.005) detail.textContent = 'Оценка роста стоимости введённых позиций.';
    else if (result?.total <= -0.005) detail.textContent = 'Оценка снижения стоимости введённых позиций.';
    else if (result) detail.textContent = 'Изменение стоимости меньше 0,005 ₽ по модулю.';
    else if (positions.length) detail.textContent = 'Запустите расчёт для текущих позиций.';
    else detail.textContent = 'Добавьте позицию и запустите расчёт.';
  }

  async function runCalculation() {
    const activeRevision = revision;
    calculating = true;
    render();
    let errorMessage;
    try {
      const calculated = await request('/api/calculate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ positions, revision: marketRevision }),
      });
      if (activeRevision === revision) {
        for (const quote of calculated.quotes ?? []) rememberQuote(quote);
        result = calculated;
        syncFields();
      }
    } catch (error) {
      result = null;
      errorMessage = error.message;
    } finally {
      calculating = false;
      render();
      if (activeRevision === revision && errorMessage) {
        $('result-detail').textContent = `Расчёт не выполнен. ${errorMessage}`;
      }
    }
  }

  function chooseBond(instrument) {
    selectedBond = instrument;
    $('isin').value = instrument.isin;
    if (bondPicker) bondPicker.open = false;
    clearError();
    lookupIsin();
    $('amount').focus();
  }

  function renderCatalog(items) {
    const visible = liveMarket ? items : items.slice(0, 6);
    $('catalog').replaceChildren(...visible.map(instrument => {
      const button = node('button', undefined, 'catalog-item');
      button.type = 'button';
      const label = node('span');
      label.append(node('strong', instrument.name), node('span', instrument.isin, 'isin-id'));
      button.append(label);
      if (instrument.currency) button.append(node('span', instrument.currency, 'currency'));
      button.addEventListener('click', () => chooseBond(instrument));
      return button;
    }));
  }

  function catalogMessage(id, message) {
    $(id).textContent = message;
    $(id).hidden = !message;
  }

  function queueBondSearch() {
    clearTimeout(searchTimer);
    searchRequest?.abort();
    if (!bondPicker.open) return;

    const query = bondSearch.value.trim();
    catalogMessage('catalog-error', '');
    catalogMessage('catalog-hint', '');
    renderCatalog(query ? [] : defaultBonds ?? quickBonds);
    if (!query && defaultBonds) return;
    if (query && query.length < 3) {
      catalogMessage('catalog-hint', 'Введите хотя бы 3 символа.');
      return;
    }
    catalogMessage('catalog-hint', query ? 'Ищем облигации…' : 'Загружаем список облигаций…');
    searchTimer = setTimeout(() => searchBonds(query), query ? 300 : 0);
  }

  async function searchBonds(query) {
    const controller = new AbortController();
    searchRequest = controller;
    try {
      const { instruments: found } = await request(`/api/instruments/search?q=${encodeURIComponent(query)}`,
        { signal: controller.signal });
      if (controller.signal.aborted) return;
      if (!query) {
        const quickIsins = new Set(quickBonds.map(bond => bond.isin));
        defaultBonds = [...quickBonds, ...found.filter(bond => !quickIsins.has(bond.isin))];
      }
      const items = query ? found : defaultBonds;
      renderCatalog(items);
      catalogMessage('catalog-hint', items.length ? '' : 'Облигации не найдены.');
    } catch (error) {
      if (controller.signal.aborted) return;
      catalogMessage('catalog-hint', '');
      if (query) {
        renderCatalog(quickBonds.filter(bond =>
          `${bond.name} ${bond.isin}`.toLowerCase().includes(query.toLowerCase())));
      }
      catalogMessage('catalog-error', error.message || 'Не удалось загрузить список облигаций.');
    }
  }

  function saveWatchData(key, value) {
    try {
      if (value === null) localStorage.removeItem(key);
      else localStorage.setItem(key, value);
    } catch {
      catalogMessage('watch-storage-error', 'Браузер не смог сохранить список наблюдения.');
    }
  }

  function restoreWatches() {
    try {
      for (let index = 0; index < localStorage.length; index += 1) {
        const key = localStorage.key(index);
        if (!key?.startsWith(watchPrefix)) continue;
        const isin = key.slice(watchPrefix.length);
        if (!isValidIsin(isin)) continue;
        const quote = JSON.parse(localStorage.getItem(watchQuotePrefix + isin));
        const name = localStorage.getItem(key);
        const label = name && name !== isin ? name : quote?.name || isin;
        watches.set(isin, { isin, name: label, quote, fresh: false });
      }
    } catch {
      catalogMessage('watch-storage-error', 'Браузер не смог восстановить список наблюдения.');
    }
  }

  function addWatch() {
    const isin = $('isin').value.trim().toUpperCase();
    if (!isValidIsin(isin) || watches.has(isin)) return;
    const instrument = findInstrument(isin);
    const name = instrument?.name ?? (selectedBond?.isin === isin ? selectedBond.name : isin);
    const quote = instrument?.quote_date ? {
      name, quote_percent: instrument.quote_percent, quote_date: instrument.quote_date,
      quote_time: instrument.quote_time, quote_type: instrument.quote_type, change_pp: instrument.change_pp,
    } : null;
    const fresh = Date.now() - quoteTimes.get(isin) < 60_000;
    watches.set(isin, { isin, name, quote, fresh });
    saveWatchData(watchPrefix + isin, name);
    if (quote) saveWatchData(watchQuotePrefix + isin, JSON.stringify(quote));
    syncFields();
    renderWatches();
    refreshWatches();
  }

  function removeWatch(isin) {
    watches.delete(isin);
    saveWatchData(watchPrefix + isin, null);
    saveWatchData(watchQuotePrefix + isin, null);
    syncFields();
    renderWatches();
    if (!watches.size) catalogMessage('watch-status', '');
  }

  function renderWatches() {
    $('watch-empty').hidden = watches.size > 0;
    $('watch-refresh').disabled = refreshingWatches || !watches.size;
    $('watch-list').replaceChildren(...Array.from(watches.values(), bond => {
      const item = node('li');
      const { quote } = bond;
      const select = node('button', bond.name, 'row-button watch-name');
      select.type = 'button';
      select.title = 'Открыть в калькуляторе';
      select.addEventListener('click', () => chooseBond(bond));
      const price = quote ? `${number.format(quote.quote_percent)}%` : '—';
      const detail = quote ? quoteDetails(quote) : 'Котировка пока не получена';
      const change = quote?.change_pp == null ? '' :
        ` · ${Number(quote.change_pp) > 0 ? '+' : ''}${number.format(quote.change_pp)} п.п. к предыдущим торгам`;
      const note = [quote && !bond.fresh && 'Сохранённая цена', bond.error].filter(Boolean).join(' · ');
      const remove = node('button', 'Убрать', 'row-button remove');
      remove.type = 'button';
      remove.setAttribute('aria-label', `Убрать из наблюдения ${bond.name}`);
      remove.addEventListener('click', () => removeWatch(bond.isin));
      item.append(select, node('strong', price, 'watch-price'), node('p', `${detail}${change}`, 'isin-id watch-detail'),
        node('p', note, 'hint watch-note'), remove);
      return item;
    }));
  }

  async function refreshWatches() {
    if (refreshingWatches || !watches.size) return;
    refreshingWatches = true;
    $('watch-refresh').disabled = true;
    catalogMessage('watch-status', 'Обновляем котировки…');
    let warning = '';
    try {
      for (const [isin, bond] of watches) {
        try {
          const quote = await request(`/api/instruments/${isin}/quote`, { cache: 'no-store' });
          if (watches.get(isin) !== bond) continue;
          bond.quote = quote;
          bond.fresh = true;
          bond.error = '';
          if (bond.name === isin) bond.name = quote.name;
          saveWatchData(watchQuotePrefix + isin, JSON.stringify(quote));
        } catch (error) {
          bond.fresh = false;
          if (error.status === 503 || error instanceof TypeError) {
            warning = error.status === 503 ? error.message : 'Не удалось связаться с сервером калькулятора.';
            for (const item of watches.values()) item.fresh = false;
            break;
          }
          bond.error = error.message;
        }
      }
    } finally {
      refreshingWatches = false;
      renderWatches();
      catalogMessage('watch-status', watches.size ? warning : '');
    }
  }

  async function start() {
    $('save-position').disabled = true;
    $('load-example').disabled = true;
    try {
      const { dataset, snapshot, instruments: items, examples } = await request('/api/instruments');
      if (!items.length && !liveMarket) throw new Error('Рыночный справочник пуст. Импортируйте CSV и обновите страницу.');
      for (const instrument of items) instruments.set(instrument.isin, instrument);
      const selectedIsin = new URLSearchParams(window.location.search).get('isin')?.trim().toUpperCase();
      if (instruments.has(selectedIsin) || (liveMarket && selectedIsin && isValidIsin(selectedIsin))) {
        $('isin').value = selectedIsin;
        lookupIsin();
      }
      if (snapshot) {
        marketRevision = snapshot.revision;
        $('dataset-label').textContent = `Рыночный снимок ${shortDate(snapshot.market_date)}`;
      }
      if (items.length > 6) $('catalog-hint').textContent = 'Выберите бумагу из списка или введите другой ISIN из справочника.';
      quickBonds = examples ?? items;
      if (bondPicker?.open) queueBondSearch();
      else renderCatalog(quickBonds);
      loading = false;
      $('save-position').disabled = false;
      $('load-example').hidden = dataset !== 'demo';
      $('load-example').disabled = dataset !== 'demo';
      render();
    } catch (error) {
      $('catalog-error').hidden = false;
      $('catalog-error').textContent = error.message || 'Не удалось загрузить справочник.';
      if (liveMarket) showLookupStatus($('catalog-error').textContent);
    }
  }

  $('position-form').addEventListener('submit', addOrUpdate);
  if (bondPicker) {
    bondPicker.addEventListener('toggle', queueBondSearch);
    bondSearch.addEventListener('input', () => { clearError(); queueBondSearch(); });
    bondSearch.addEventListener('keydown', event => {
      if (event.key !== 'Enter') return;
      event.preventDefault();
      $('catalog').querySelector('button')?.focus();
    });
  }
  if (watchButton) {
    restoreWatches();
    renderWatches();
    watchButton.addEventListener('click', addWatch);
    $('watch-refresh').addEventListener('click', refreshWatches);
    setInterval(() => {
      if (!document.hidden) refreshWatches();
    }, 60_000);
    refreshWatches();
  }
  $('isin').addEventListener('input', () => { clearError(); lookupIsin(); });
  $('amount').addEventListener('input', () => { clearError(); syncFields(); });
  $('mode').addEventListener('change', () => { clearError(); syncFields(); });
  $('cancel-edit').addEventListener('click', () => { resetForm(); $('isin').focus(); });
  $('calculate').addEventListener('click', runCalculation);
  $('load-example').addEventListener('click', () => {
    if (positions.length && !confirm('Заменить текущие позиции демонстрационным примером?')) return;
    positions = [
      { isin: 'RUDEMO000016', mode: 'quantity', amount: '10' },
      { isin: 'XSDEMO000020', mode: 'quantity', amount: '-2' },
    ];
    resetForm();
    positionsChanged();
  });

  start();
})();
