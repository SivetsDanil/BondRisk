import {
  $, isValidIsin, node, number, request, restoreWatches, searchBonds, setWatch, shortDate, startArchive, watches,
} from './archive.js';

(function () {
  'use strict';

  const currency = new Intl.NumberFormat('ru-RU', { style: 'currency', currency: 'RUB' });
  const money = value => currency.format(Math.abs(value) < 0.005 ? 0 : value);
  const signedMoney = value => value >= 0.005 ? `+${money(value)}` : money(value);
  const maxPositions = Number(document.body.dataset.maxPositions);
  const moex = document.body.dataset.dataset === 'moex';
  const bondPicker = $('bond-picker');
  const bondSearch = $('bond-search');
  const watchButton = $('watch-bond');
  const archive = new Map();
  const instruments = new Map();
  const pendingQuotes = new Map();
  const findInstrument = isin => instruments.get(isin);
  let positions = [];
  let editing = -1;
  let revision = 0;
  let result = null;
  let calculating = false;
  let loading = true;
  let saving = false;
  let marketRevision = null;
  let marketDate;
  let refreshingWatches = false;

  function showLookupStatus(message) {
    $('isin-status').textContent = message;
    $('isin-status').hidden = !message;
  }

  function rememberQuote({ instrument, ...metadata }) {
    if (metadata.quote_date !== marketDate) throw new Error('Дата котировки не совпадает с датой расчёта.');
    instruments.set(instrument.isin, { ...instrument, ...metadata });
  }

  const fetchQuote = isin => request(`/api/instruments/${isin}?date=${marketDate}`);

  async function loadQuote(isin) {
    if (instruments.has(isin)) return;
    const bond = archive.get(isin);
    if (!bond) throw new Error(`Выпуска нет в справочнике за ${shortDate(marketDate)}.`);
    if (bond.available === false) throw new Error(bond.issue || 'Недостаточно данных для расчёта DV01.');
    if (!pendingQuotes.has(isin)) {
      pendingQuotes.set(isin, fetchQuote(isin)
        .then(rememberQuote).finally(() => pendingQuotes.delete(isin)));
    }
    await pendingQuotes.get(isin);
  }

  async function lookupIsin() {
    const isin = $('isin').value.trim().toUpperCase();
    showLookupStatus('');
    syncFields();
    if (!moex || !marketDate || !isValidIsin(isin) || instruments.has(isin)) return;
    showLookupStatus(`Загружаем данные за ${shortDate(marketDate)}…`);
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

  function quoteDetails(instrument) {
    if (!instrument.quote_date) return '';
    return `цена закрытия ${shortDate(instrument.quote_date)}`;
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
      watchButton.disabled = watched || !archive.has(isin);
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

  function previewValue(position) {
    const instrument = findInstrument(position.isin);
    if (position.mode === 'rub') return Number(position.amount);
    return Number(position.amount) * instrument.face_value * (instrument.quote_percent / 100) * instrument.fx_to_rub;
  }

  function resetForm() {
    $('position-form').reset();
    if (bondPicker) bondPicker.open = false;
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
    if (moex) {
      saving = true;
      $('save-position').disabled = true;
      let errorMessage = '';
      try {
        await loadQuote(isin);
      } catch (error) {
        errorMessage = error.message;
      } finally {
        saving = false;
        $('save-position').disabled = loading;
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
        body: JSON.stringify({ positions, revision: marketRevision, date: marketDate }),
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
    $('isin').value = instrument.isin;
    if (bondPicker) bondPicker.open = false;
    clearError();
    lookupIsin();
    $('amount').focus();
  }

  function renderCatalog(items) {
    const visible = moex ? items : items.slice(0, 6);
    $('catalog').replaceChildren(...visible.map(instrument => {
      const button = node('button', undefined, 'catalog-item');
      button.type = 'button';
      button.id = `pick-${instrument.isin}`;
      const label = node('span');
      const quote = moex && instrument.quote_percent != null ? ` · ${number.format(instrument.quote_percent)}%` : '';
      label.append(node('strong', instrument.name), node('span', instrument.isin + quote, 'isin-id'));
      if (instrument.available === false) label.append(node('span', 'Только наблюдение', 'hint'));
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

  function filterBonds() {
    if (!bondPicker.open) return;
    if (!marketDate) return catalogMessage('catalog-hint', 'Выберите доступную дату в справочнике.');
    const found = searchBonds([...archive.values()], bondSearch.value);
    renderCatalog(found);
    catalogMessage('catalog-hint', found.length ? '' : 'Облигации не найдены.');
  }

  function addWatch() {
    const isin = $('isin').value.trim().toUpperCase();
    if (!archive.has(isin) || watches.has(isin)) return;
    setWatch(isin, archive.get(isin).name);
    watchesChanged();
  }

  function removeWatch(isin) {
    setWatch(isin, null);
    syncFields();
    renderWatches();
    if (!watches.size) catalogMessage('watch-status', '');
  }

  function watchesChanged() {
    syncFields();
    renderWatches();
    refreshWatches();
  }

  function renderWatches() {
    $('watch-empty').hidden = watches.size > 0;
    $('watch-refresh').disabled = refreshingWatches || !watches.size || !marketDate;
    $('watch-list').replaceChildren(...Array.from(watches.values(), bond => {
      const item = node('li');
      const { quote } = bond;
      const select = node('button', bond.name, 'row-button watch-name');
      select.type = 'button';
      select.disabled = !archive.has(bond.isin);
      select.title = 'Открыть в калькуляторе';
      select.addEventListener('click', () => chooseBond(bond));
      const price = quote?.quote_percent != null ? `${number.format(quote.quote_percent)}%` : '—';
      const detail = quote ? quoteDetails(quote) : (marketDate ? `Нет цены за ${shortDate(marketDate)}` : 'Дата не выбрана');
      const change = quote?.change_pp == null ? '' :
        ` · ${Number(quote.change_pp) > 0 ? '+' : ''}${number.format(quote.change_pp)} п.п. к предыдущим торгам`;
      const remove = node('button', 'Убрать', 'row-button remove');
      remove.type = 'button';
      remove.setAttribute('aria-label', `Убрать из наблюдения ${bond.name}`);
      remove.addEventListener('click', () => removeWatch(bond.isin));
      item.append(select, node('strong', price, 'watch-price'), node('p', `${detail}${change}`, 'isin-id watch-detail'),
        node('p', bond.error || '', 'hint watch-note'), remove);
      return item;
    }));
  }

  async function refreshWatches() {
    if (refreshingWatches || !watches.size || !marketDate) return;
    refreshingWatches = true;
    $('watch-refresh').disabled = true;
    catalogMessage('watch-status', 'Обновляем котировки…');
    let warning = '';
    try {
      for (const [isin, bond] of watches) {
        if (!archive.has(isin)) continue;
        try {
          const quote = await request(`/api/instruments/${isin}/quote?date=${marketDate}`, { cache: 'no-store' });
          if (watches.get(isin) !== bond) continue;
          if (quote.quote_date !== marketDate) throw new Error('Дата котировки не совпадает с датой расчёта.');
          bond.quote = quote;
          bond.error = '';
          bond.name = quote.name;
        } catch (error) {
          if (error.status === 503 || !error.status) {
            warning = error.message;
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

  async function updateArchive(snapshot, items, sync) {
    const revised = snapshot.revision !== marketRevision;
    if (revised) {
      // После повторного импорта за тот же день пересчитываем предпросмотр уже введённых позиций.
      loading = true;
      $('save-position').disabled = true;
      positionsChanged();
      try {
        const used = new Set(positions.map(position => position.isin));
        const quotes = await Promise.all([...used].map(fetchQuote));
        if (quotes.some(quote => quote.quote_date !== marketDate)) throw new Error('Проверьте дату расчёта.');
        instruments.clear();
        quotes.forEach(rememberQuote);
        marketRevision = snapshot.revision;
      } finally {
        loading = false;
        $('save-position').disabled = saving;
        render();
      }
    }
    archive.clear();
    for (const bond of items) archive.set(bond.isin, bond);
    const focused = $('catalog').contains(document.activeElement) && document.activeElement.id;
    filterBonds();
    if (focused) $(focused)?.focus({ preventScroll: true });
    lookupIsin();
    if (revised || !sync.running) refreshWatches();
  }

  function useCatalog({ dataset, snapshot, instruments: items, sync }, refresh) {
    if (refresh) return updateArchive(snapshot, items, sync);
    if (!items.length) throw new Error('Рыночный справочник пуст. Импортируйте CSV и обновите страницу.');
    if (snapshot) {
      marketRevision = snapshot.revision;
      if (moex) marketDate = snapshot.market_date;
      else $('dataset-label').textContent = `Рыночный снимок ${shortDate(snapshot.market_date)}`;
    }
    const catalog = moex ? archive : instruments;
    for (const instrument of items) catalog.set(instrument.isin, instrument);
    const selectedIsin = new URLSearchParams(location.search).get('isin')?.trim().toUpperCase();
    if (catalog.has(selectedIsin) || (moex && selectedIsin && isValidIsin(selectedIsin))) {
      $('isin').value = selectedIsin;
    }
    loading = false;
    $('save-position').disabled = false;
    $('load-example').hidden = dataset !== 'demo';
    $('load-example').disabled = dataset !== 'demo';
    if (moex) {
      filterBonds();
      renderWatches();
      refreshWatches();
    } else {
      if (items.length > 6) $('catalog-hint').textContent = 'Выберите бумагу из списка или введите другой ISIN из справочника.';
      renderCatalog(items);
    }
    lookupIsin();
    render();
  }

  async function start() {
    $('save-position').disabled = true;
    $('load-example').disabled = true;
    if (moex) return startArchive(useCatalog);
    try {
      useCatalog(await request('/api/instruments'));
    } catch (error) {
      catalogMessage('catalog-error', error.message || 'Не удалось загрузить справочник.');
    }
  }

  $('position-form').addEventListener('submit', addOrUpdate);
  if (bondPicker) {
    bondPicker.addEventListener('toggle', filterBonds);
    bondSearch.addEventListener('input', () => { clearError(); filterBonds(); });
    bondSearch.addEventListener('keydown', event => {
      if (event.key !== 'Enter') return;
      event.preventDefault();
      $('catalog').querySelector('button')?.focus();
    });
  }
  if (watchButton) {
    restoreWatches(watchesChanged);
    renderWatches();
    watchButton.addEventListener('click', addWatch);
    $('watch-refresh').addEventListener('click', refreshWatches);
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
