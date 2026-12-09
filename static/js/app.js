'use strict';

/* =========================================================================
   Баланс — трекер бюджета. Фронтенд: hash-роутинг, четыре раздела.
   Соответствует ТЗ info/budget-tracker-spec.md (разделы 4–5).
   ========================================================================= */

const MONTHS = ['январь', 'февраль', 'март', 'апрель', 'май', 'июнь',
  'июль', 'август', 'сентябрь', 'октябрь', 'ноябрь', 'декабрь'];

const STATUS_TEXT = {
  ok: 'В пределах лимита',
  near: 'Приближается к лимиту',
  over: 'Лимит превышен',
};

const state = {
  month: currentMonth(),
  opTab: 'expense',
  editTx: null,
  opItems: [],
  opPage: 1,
  budgetItems: [],
  hist: { from: '', to: '', type: '', category: '', q: '', page: 1, items: [], total: 0, pages: 1 },
};

/* --------------------------- Утилиты --------------------------- */

const $ = (sel, root = document) => root.querySelector(sel);

function esc(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function currentMonth() {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`;
}

function shiftMonth(month, delta) {
  let year = +month.slice(0, 4);
  let mon = +month.slice(5, 7) + delta;
  if (mon < 1) { mon = 12; year -= 1; }
  if (mon > 12) { mon = 1; year += 1; }
  return `${year}-${String(mon).padStart(2, '0')}`;
}

function monthBounds(month) {
  const year = +month.slice(0, 4);
  const mon = +month.slice(5, 7);
  const last = new Date(year, mon, 0).getDate();
  return [`${month}-01`, `${month}-${String(last).padStart(2, '0')}`];
}

function monthLabel(month) {
  return `${MONTHS[+month.slice(5, 7) - 1]} ${month.slice(0, 4)}`;
}

function dateLabel(iso) {
  return `${iso.slice(8, 10)}.${iso.slice(5, 7)}.${iso.slice(0, 4)}`;
}

function fmtMoney(n) {
  const negative = n < 0;
  const [int, frac] = Math.abs(n).toFixed(2).split('.');
  const grouped = int.replace(/\B(?=(\d{3})+(?!\d))/g, '\u00a0');
  const body = frac === '00' ? grouped : `${grouped},${frac}`;
  return `${negative ? '−' : ''}${body}\u00a0₽`;
}

function toast(message, isError = false) {
  const el = $('#toast');
  el.textContent = message;
  el.classList.toggle('error', isError);
  el.classList.add('show');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.remove('show'), 3200);
}

/* --------------------------- API --------------------------- */

let tokenPromise = null;

function ensureToken() {
  const saved = localStorage.getItem('bt_token');
  if (saved) return Promise.resolve(saved);
  if (!tokenPromise) {
    tokenPromise = fetch('/api/auth/session', { method: 'POST' })
      .then((r) => r.json())
      .then((payload) => {
        localStorage.setItem('bt_token', payload.data.token);
        tokenPromise = null;
        return payload.data.token;
      })
      .catch((err) => { tokenPromise = null; throw err; });
  }
  return tokenPromise;
}

function forgetToken() {
  localStorage.removeItem('bt_token');
  tokenPromise = null;
}

async function api(path, { method = 'GET', body } = {}, isRetry = false) {
  const token = await ensureToken();
  let res;
  try {
    res = await fetch(path, {
      method,
      headers: {
        Authorization: `Bearer ${token}`,
        ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}),
      },
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  } catch {
    throw new Error('Нет связи с сервером, попробуйте ещё раз');
  }

  // Сохранённый токен больше не действителен (например, базу пересоздали):
  // забываем его, заводим новый и повторяем запрос один раз.
  if (res.status === 401 && !isRetry) {
    forgetToken();
    return api(path, { method, body }, true);
  }

  let payload = null;
  try { payload = await res.json(); } catch { /* не JSON — считаем пустым */ }
  if (!res.ok) {
    const err = new Error(payload?.error?.message || 'Не удалось выполнить запрос');
    err.fields = payload?.error?.fields || {};
    err.status = res.status;
    throw err;
  }
  return payload;
}

async function downloadCsv(params = {}, isRetry = false) {
  const token = await ensureToken();
  const qs = new URLSearchParams(
    Object.entries(params).filter(([, v]) => v !== '' && v != null),
  ).toString();
  const res = await fetch(`/api/export.csv${qs ? `?${qs}` : ''}`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (res.status === 401 && !isRetry) {
    forgetToken();
    return downloadCsv(params, true);
  }
  if (!res.ok) { toast('Не удалось выгрузить данные', true); return; }
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = 'operations.csv';
  a.click();
  URL.revokeObjectURL(url);
  toast('Файл operations.csv сохранён');
}

/* --------------------------- Роутинг --------------------------- */

const routes = {
  overview: renderOverview,
  transactions: renderTransactions,
  planning: renderPlanning,
  settings: renderSettings,
};

function currentRoute() {
  const name = location.hash.replace(/^#\//, '').split('?')[0];
  return routes[name] ? name : 'overview';
}

async function render() {
  const name = currentRoute();
  document.querySelectorAll('[data-nav]').forEach((a) => {
    a.classList.toggle('active', a.dataset.nav === name);
  });
  const view = $('#view');
  view.innerHTML = '<div class="empty"><p>Загрузка…</p></div>';
  try {
    await routes[name]();
  } catch (err) {
    view.innerHTML = '';
    toast(err.message, true);
  }
}

window.addEventListener('hashchange', render);

/* --------------------------- Общие блоки --------------------------- */

function monthSwitchHtml() {
  return `
    <div class="month-switch" role="group" aria-label="Выбор месяца">
      <button type="button" data-shift="-1" aria-label="Предыдущий месяц">←</button>
      <span class="month-label">${monthLabel(state.month)}</span>
      <button type="button" data-shift="1" aria-label="Следующий месяц">→</button>
    </div>`;
}

function bindMonthSwitch(root) {
  root.querySelectorAll('[data-shift]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.month = shiftMonth(state.month, +btn.dataset.shift);
      state.opPage = 1;
      state.opItems = [];
      render();
    });
  });
}

function progressHtml(pct, { dark = false, status = 'ok' } = {}) {
  const width = Math.min(pct ?? 0, 100);
  const cls = ['progress'];
  if (dark) cls.push('on-dark');
  if (status === 'near') cls.push('is-near');
  if (status === 'over') cls.push('is-over');
  return `<div class="${cls.join(' ')}"><i style="width:${width}%"></i></div>`;
}

/* --------------------------- Раздел: Обзор --------------------------- */

async function renderOverview() {
  const data = (await api(`/api/summary/${state.month}`)).data;
  const view = $('#view');
  const plan = data.plan;

  const planHtml = plan.has_limits ? `
    <div class="plan-panel">
      <div class="section-label">План месяца</div>
      <div class="plan-row">
        <div class="plan-figures">
          <div><span>Лимит</span><strong>${fmtMoney(plan.total)}</strong></div>
          <div><span>Потрачено</span><strong>${fmtMoney(plan.fact)}</strong></div>
          <div><span>${plan.left >= 0 ? 'Остаток' : 'Превышение'}</span><strong>${fmtMoney(Math.abs(plan.left))}</strong></div>
        </div>
        <div class="plan-pct">${plan.pct ?? 0}%</div>
      </div>
      ${progressHtml(plan.pct ?? 0, {
        dark: true,
        status: plan.pct > 100 ? 'over' : plan.pct > 80 ? 'near' : 'ok',
      })}
      <div class="plan-note">${plan.left >= 0
        ? `Осталось распределить <strong>${fmtMoney(plan.left)}</strong>`
        : `Лимит превышен на <strong>${fmtMoney(Math.abs(plan.left))}</strong>`}</div>
    </div>` : `
    <div class="plan-panel">
      <div class="section-label">План месяца</div>
      <div class="plan-row">
        <div>
          <strong style="font-family:var(--font-display);font-size:22px">Лимиты пока не заданы</strong>
          <div class="plan-note">Задайте лимиты по категориям — и здесь появится прогресс месяца.</div>
        </div>
        <a class="btn btn-ghost" href="#/planning">К планированию</a>
      </div>
    </div>`;

  const catsHtml = data.categories.length ? `
    <div class="cat-list">
      ${data.categories.map((c) => `
        <div class="cat-row">
          <div class="cat-row-head">
            <span class="cat-name">${esc(c.name)}</span>
            <span class="cat-figures"><b>${fmtMoney(c.fact)}</b> / ${fmtMoney(c.limit)}</span>
          </div>
          ${progressHtml(c.pct ?? 0, { status: c.status })}
          <span class="cat-status ${c.status}">${STATUS_TEXT[c.status]}${c.pct != null ? ` · ${c.pct}%` : ''}</span>
        </div>`).join('')}
    </div>` : `
    <div class="empty">
      <div class="empty-mark">◫</div>
      <h3>Нет лимитов в этом месяце</h3>
      <p>Добавьте лимиты хотя бы для нескольких категорий.</p>
      <a class="btn btn-primary" href="#/planning">Задать лимиты</a>
    </div>`;

  const lastHtml = data.last.length ? `
    <div class="table-wrap">
      <div class="last-list">
        ${data.last.map((t) => `
          <div class="last-item">
            <span class="last-dot ${t.type}">${t.type === 'income' ? '+' : '−'}</span>
            <span class="last-main">
              <b>${esc(t.note || t.category_name)}</b>
              <span>${dateLabel(t.date)} · ${esc(t.category_name)}</span>
            </span>
            <span class="last-amount ${t.type}">${t.type === 'income' ? '+' : '−'}${fmtMoney(t.amount)}</span>
          </div>`).join('')}
      </div>
    </div>` : `
    <div class="empty">
      <div class="empty-mark">∅</div>
      <h3>Операций пока нет</h3>
      <p>Добавьте первую запись о доходе или расходе.</p>
      <a class="btn btn-primary" href="#/transactions">Добавить операцию</a>
    </div>`;

  view.innerHTML = `
    <div class="page-head">
      <div>
        <h1 class="page-title">Обзор</h1>
        <p class="page-sub">Состояние бюджета за ${monthLabel(state.month)}</p>
      </div>
      ${monthSwitchHtml()}
    </div>

    <div class="stat-grid">
      <div class="stat-card is-income">
        <div class="stat-label">Доходы</div>
        <div class="stat-value is-positive">${fmtMoney(data.incomes)}</div>
        <div class="stat-hint">за ${monthLabel(state.month)}</div>
      </div>
      <div class="stat-card is-expense">
        <div class="stat-label">Расходы</div>
        <div class="stat-value is-negative">${fmtMoney(data.expenses)}</div>
        <div class="stat-hint">за ${monthLabel(state.month)}</div>
      </div>
      <div class="stat-card is-balance">
        <div class="stat-label">Баланс</div>
        <div class="stat-value ${data.balance < 0 ? 'is-negative' : 'is-positive'}">${fmtMoney(data.balance)}</div>
        <div class="stat-hint">доходы минус расходы</div>
      </div>
    </div>

    <div style="margin-top:16px">${planHtml}</div>

    <div class="section-label">Категории с лимитами</div>
    ${catsHtml}

    <div class="section-label">Последние операции</div>
    ${lastHtml}
  `;
  bindMonthSwitch(view);
}

/* --------------------------- Раздел: Операции --------------------------- */

async function renderTransactions() {
  const view = $('#view');
  const tabs = `
    <div class="tabs" role="tablist">
      <button type="button" data-tab="expense" class="${state.opTab === 'expense' ? 'active' : ''}">Расходы</button>
      <button type="button" data-tab="income" class="${state.opTab === 'income' ? 'active' : ''}">Доходы</button>
      <button type="button" data-tab="history" class="${state.opTab === 'history' ? 'active' : ''}">История</button>
    </div>`;

  view.innerHTML = `
    <div class="page-head">
      <div>
        <h1 class="page-title">Операции</h1>
        <p class="page-sub">Доходы, расходы и история за месяц</p>
      </div>
      ${state.opTab === 'history' ? '' : monthSwitchHtml()}
    </div>
    ${tabs}
    <div id="tab-body"></div>
  `;

  view.querySelectorAll('[data-tab]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.opTab = btn.dataset.tab;
      state.editTx = null;
      render();
    });
  });
  bindMonthSwitch(view);

  if (state.opTab === 'history') {
    await renderHistoryTab();
  } else {
    await renderOpTab();
  }
}

async function renderOpTab() {
  const kind = state.opTab; // expense | income
  const body = $('#tab-body');
  const [dateFrom, dateTo] = monthBounds(state.month);

  const [catsPayload, txPayload, budgetPayload] = await Promise.all([
    api(`/api/categories?kind=${kind}`),
    api(`/api/transactions?type=${kind}&from=${dateFrom}&to=${dateTo}`),
    kind === 'expense' ? api(`/api/budget/${state.month}`) : Promise.resolve({ data: { items: [] } }),
  ]);
  const categories = catsPayload.data;
  state.budgetItems = budgetPayload.data.items;

  if (state.editTx && state.editTx.type !== kind) state.editTx = null;
  const edit = state.editTx;
  const title = kind === 'expense' ? 'Новый расход' : 'Новый доход';

  body.innerHTML = `
    <div class="panel" style="margin-bottom:24px">
      <h3 style="margin:0 0 16px;font-family:var(--font-display);font-size:21px">
        ${edit ? 'Редактирование операции' : title}
      </h3>
      <form id="tx-form" class="form-grid" novalidate>
        <div class="field" data-field="amount">
          <label for="f-amount">Сумма, ₽</label>
          <input id="f-amount" name="amount" type="text" inputmode="decimal"
                 placeholder="0,00" autocomplete="off"
                 value="${edit ? String(edit.amount).replace('.', ',') : ''}">
          <span class="error-text"></span>
        </div>
        <div class="field" data-field="date">
          <label for="f-date">Дата</label>
          <input id="f-date" name="date" type="date" value="${edit ? edit.date : new Date().toISOString().slice(0, 10)}">
          <span class="error-text"></span>
        </div>
        <div class="field" data-field="category_id">
          <label for="f-category">Категория</label>
          <select id="f-category" name="category_id">
            ${categories.map((c) => `<option value="${c.id}" ${edit && edit.category_id === c.id ? 'selected' : ''}>${esc(c.name)}</option>`).join('')}
          </select>
          <span class="field-hint" id="cat-hint"></span>
          <span class="error-text"></span>
        </div>
        <div class="field wide" data-field="note">
          <label for="f-note">Описание</label>
          <input id="f-note" name="note" type="text" maxlength="200" placeholder="Необязательно"
                 value="${edit ? esc(edit.note) : ''}">
          <span class="error-text"></span>
        </div>
        <div class="field" style="flex-direction:row;gap:10px">
          <button class="btn btn-primary" type="submit">${edit ? 'Сохранить' : 'Добавить'}</button>
          ${edit ? '<button class="btn btn-ghost" type="button" id="tx-cancel">Отмена</button>' : ''}
        </div>
      </form>
    </div>

    <div class="section-label">${kind === 'expense' ? 'Расходы' : 'Доходы'} за ${monthLabel(state.month)}</div>
    <div id="op-list"></div>
  `;

  updateCatHint();
  $('#f-category').addEventListener('change', updateCatHint);

  $('#tx-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    clearFieldErrors();
    const form = e.target;
    const payload = {
      type: kind,
      amount: form.amount.value.trim(),
      date: form.date.value,
      category_id: form.category_id.value,
      note: form.note.value.trim(),
    };
    try {
      if (edit) {
        await api(`/api/transactions/${edit.id}`, { method: 'PUT', body: payload });
        toast('Операция обновлена');
      } else {
        await api('/api/transactions', { method: 'POST', body: payload });
        toast(kind === 'expense' ? 'Расход добавлен' : 'Доход добавлен');
      }
      state.editTx = null;
      await renderOpTab();
      renderOverviewQuiet();
    } catch (err) {
      showFieldErrors(err);
      toast(err.message, true);
    }
  });

  const cancelBtn = $('#tx-cancel');
  if (cancelBtn) {
    cancelBtn.addEventListener('click', () => { state.editTx = null; renderOpTab(); });
  }

  await renderOpList(kind);
}

function updateCatHint() {
  const hint = $('#cat-hint');
  if (!hint) return;
  const select = $('#f-category');
  const item = state.budgetItems.find((b) => b.category_id === select.value);
  if (state.opTab !== 'expense') { hint.textContent = ''; return; }
  if (!item) {
    hint.textContent = 'Лимит на эту категорию не задан';
    hint.classList.remove('over');
    return;
  }
  const over = item.fact > item.limit;
  hint.textContent = `Израсходовано ${fmtMoney(item.fact)} из ${fmtMoney(item.limit)}`;
  hint.classList.toggle('over', over);
}

async function renderOpList(kind) {
  const [dateFrom, dateTo] = monthBounds(state.month);
  const payload = await api(
    `/api/transactions?type=${kind}&from=${dateFrom}&to=${dateTo}&page=${state.opPage}`,
  );
  if (state.opPage === 1) state.opItems = payload.data;
  else state.opItems = state.opItems.concat(payload.data);

  const list = $('#op-list');
  if (!list) return;
  const meta = payload.meta;

  if (!state.opItems.length) {
    list.innerHTML = `
      <div class="empty">
        <div class="empty-mark">∅</div>
        <h3>${kind === 'expense' ? 'Расходов' : 'Доходов'} пока нет</h3>
        <p>${kind === 'expense' ? 'Запишите первую трату' : 'Запишите первый доход'} — форма выше.</p>
      </div>`;
    return;
  }

  list.innerHTML = `
    <div class="table-wrap">
      <table class="data">
        <thead>
          <tr>
            <th>Дата</th><th>Категория</th><th>Описание</th>
            <th class="num">Сумма</th><th class="num">Действия</th>
          </tr>
        </thead>
        <tbody>
          ${state.opItems.map((t) => `
            <tr>
              <td>${dateLabel(t.date)}</td>
              <td>${esc(t.category_name)}</td>
              <td>${esc(t.note) || '<span style="color:var(--ink-faint)">—</span>'}</td>
              <td class="num amount ${t.type}">${t.type === 'income' ? '+' : '−'}${fmtMoney(t.amount)}</td>
              <td class="num">
                <button class="icon-btn" data-edit="${t.id}" title="Редактировать" aria-label="Редактировать">✎</button>
                <button class="icon-btn danger" data-del="${t.id}" title="Удалить" aria-label="Удалить">✕</button>
              </td>
            </tr>`).join('')}
        </tbody>
      </table>
    </div>
    ${state.opItems.length < meta.total
      ? `<div style="margin-top:14px;text-align:center">
           <button class="btn btn-ghost" id="op-more">Показать ещё (${state.opItems.length} из ${meta.total})</button>
         </div>` : ''}
  `;

  list.querySelectorAll('[data-edit]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.editTx = state.opItems.find((t) => t.id === btn.dataset.edit);
      renderOpTab();
      $('#f-amount')?.focus();
    });
  });

  list.querySelectorAll('[data-del]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      if (!confirm('Удалить запись? Отменить нельзя')) return;
      try {
        await api(`/api/transactions/${btn.dataset.del}`, { method: 'DELETE' });
        toast('Запись удалена');
        state.opPage = 1;
        await renderOpTab();
      } catch (err) {
        toast(err.message, true);
      }
    });
  });

  $('#op-more')?.addEventListener('click', () => {
    state.opPage += 1;
    renderOpTab().catch((err) => toast(err.message, true));
  });
}

/* --------------------------- Раздел: История --------------------------- */

async function renderHistoryTab() {
  const body = $('#tab-body');
  if (!state.hist.from) {
    const [from, to] = monthBounds(state.month);
    state.hist.from = from;
    state.hist.to = to;
  }

  const [catsPayload] = await Promise.all([api('/api/categories')]);
  const categories = catsPayload.data;
  const h = state.hist;

  body.innerHTML = `
    <div class="filters">
      <div class="field">
        <label for="h-from">С даты</label>
        <input id="h-from" type="date" value="${h.from}">
      </div>
      <div class="field">
        <label for="h-to">По дату</label>
        <input id="h-to" type="date" value="${h.to}">
      </div>
      <div class="field">
        <label for="h-type">Тип</label>
        <select id="h-type">
          <option value="">Все</option>
          <option value="income" ${h.type === 'income' ? 'selected' : ''}>Доходы</option>
          <option value="expense" ${h.type === 'expense' ? 'selected' : ''}>Расходы</option>
        </select>
      </div>
      <div class="field">
        <label for="h-category">Категория</label>
        <select id="h-category">
          <option value="">Любая</option>
          ${categories.map((c) => `<option value="${c.id}" ${h.category === c.id ? 'selected' : ''}>${esc(c.name)}</option>`).join('')}
        </select>
      </div>
      <div class="field">
        <label for="h-q">Поиск по описанию</label>
        <input id="h-q" type="text" value="${esc(h.q)}" placeholder="Текст описания">
      </div>
      <div class="actions">
        <button class="btn btn-primary" id="h-apply">Применить</button>
        <button class="btn btn-ghost" id="h-reset">Сбросить</button>
      </div>
    </div>

    <div class="page-head" style="margin-bottom:14px">
      <div class="section-label" style="margin:0;flex:1">Найдено записей: <span id="h-total">${h.total}</span></div>
      <button class="btn btn-ghost btn-sm" id="h-export">Выгрузить CSV</button>
    </div>

    <div id="h-list"></div>
  `;

  const applyFilters = () => {
    h.from = $('#h-from').value;
    h.to = $('#h-to').value;
    h.type = $('#h-type').value;
    h.category = $('#h-category').value;
    h.q = $('#h-q').value.trim();
    h.page = 1;
    h.items = [];
    loadHistory().catch((err) => toast(err.message, true));
  };

  $('#h-apply').addEventListener('click', applyFilters);
  $('#h-q').addEventListener('keydown', (e) => { if (e.key === 'Enter') applyFilters(); });
  $('#h-reset').addEventListener('click', () => {
    const [from, to] = monthBounds(state.month);
    Object.assign(h, { from, to, type: '', category: '', q: '', page: 1, items: [] });
    renderHistoryTab().catch((err) => toast(err.message, true));
  });
  $('#h-export').addEventListener('click', () => {
    downloadCsv({ from: h.from, to: h.to, type: h.type, category: h.category, q: h.q })
      .catch(() => toast('Не удалось выгрузить данные', true));
  });

  await loadHistory();
}

function historyQuery(page) {
  const h = state.hist;
  const params = new URLSearchParams({ from: h.from, to: h.to, page: String(page) });
  if (h.type) params.set('type', h.type);
  if (h.category) params.set('category', h.category);
  if (h.q) params.set('q', h.q);
  return `/api/transactions?${params}`;
}

async function loadHistory() {
  const h = state.hist;
  const payload = await api(historyQuery(h.page));
  h.items = h.page === 1 ? payload.data : h.items.concat(payload.data);
  h.total = payload.meta.total;
  h.pages = payload.meta.pages;

  const list = $('#h-list');
  if (!list) return;
  $('#h-total').textContent = h.total;

  if (!h.items.length) {
    list.innerHTML = `
      <div class="empty">
        <div class="empty-mark">∅</div>
        <h3>Ничего не найдено</h3>
        <p>Измените фильтры или добавьте новые операции.</p>
      </div>`;
    return;
  }

  const incomeSum = payload.meta.incomes ?? 0;
  const expenseSum = payload.meta.expenses ?? 0;

  list.innerHTML = `
    <div class="table-wrap">
      <table class="data">
        <thead>
          <tr>
            <th>Дата</th><th>Тип</th><th>Категория</th><th>Описание</th>
            <th class="num">Сумма</th><th class="num">Действия</th>
          </tr>
        </thead>
        <tbody>
          ${h.items.map((t) => `
            <tr>
              <td>${dateLabel(t.date)}</td>
              <td><span class="badge ${t.type}">${t.type === 'income' ? 'Доход' : 'Расход'}</span></td>
              <td>${esc(t.category_name)}</td>
              <td>${esc(t.note) || '<span style="color:var(--ink-faint)">—</span>'}</td>
              <td class="num amount ${t.type}">${t.type === 'income' ? '+' : '−'}${fmtMoney(t.amount)}</td>
              <td class="num">
                <button class="icon-btn danger" data-del="${t.id}" title="Удалить" aria-label="Удалить">✕</button>
              </td>
            </tr>`).join('')}
          <tr class="total-row">
            <td colspan="4">Итог по выборке: доходы ${fmtMoney(incomeSum)} · расходы ${fmtMoney(expenseSum)}</td>
            <td class="num amount ${incomeSum - expenseSum < 0 ? 'expense' : 'income'}">${fmtMoney(incomeSum - expenseSum)}</td>
            <td></td>
          </tr>
        </tbody>
      </table>
    </div>
    ${h.items.length < h.total
      ? `<div style="margin-top:14px;text-align:center">
           <button class="btn btn-ghost" id="h-more">Показать ещё 50 (${h.items.length} из ${h.total})</button>
         </div>` : ''}
  `;

  list.querySelectorAll('[data-del]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      if (!confirm('Удалить запись? Отменить нельзя')) return;
      try {
        await api(`/api/transactions/${btn.dataset.del}`, { method: 'DELETE' });
        toast('Запись удалена');
        h.page = 1;
        h.items = [];
        await loadHistory();
      } catch (err) {
        toast(err.message, true);
      }
    });
  });

  $('#h-more')?.addEventListener('click', async () => {
    h.page += 1;
    try { await loadHistory(); } catch (err) { toast(err.message, true); }
  });
}

/* --------------------------- Раздел: Планирование --------------------------- */

async function renderPlanning() {
  const view = $('#view');
  const [budgetPayload, catsPayload] = await Promise.all([
    api(`/api/budget/${state.month}`),
    api('/api/categories?kind=expense'),
  ]);
  const budget = budgetPayload.data;
  const allExpense = catsPayload.data;
  const withLimit = new Set(budget.items.map((i) => i.category_id));
  const available = allExpense.filter((c) => !withLimit.has(c.id));

  const rowsHtml = budget.items.length ? `
    <div class="table-wrap">
      <table class="data">
        <thead>
          <tr>
            <th>Категория</th>
            <th class="num">Лимит на месяц</th>
            <th class="num">Факт</th>
            <th class="num">Остаток</th>
            <th>Статус</th>
            <th class="num">Действия</th>
          </tr>
        </thead>
        <tbody>
          ${budget.items.map((i) => `
            <tr>
              <td><b>${esc(i.name)}</b></td>
              <td class="num">
                <input class="limit-input" data-cat="${i.category_id}" type="text" inputmode="decimal"
                       value="${String(i.limit).replace('.', ',')}"
                       style="width:110px;text-align:right;font-family:var(--font-body);font-size:15px;
                              padding:7px 9px;border:1px solid var(--line-strong);border-radius:8px;
                              background:var(--paper);color:var(--ink)"
                       aria-label="Лимит категории ${esc(i.name)}">
              </td>
              <td class="num">${fmtMoney(i.fact)}</td>
              <td class="num" style="color:${i.left < 0 ? 'var(--rust)' : 'inherit'}">${fmtMoney(i.left)}</td>
              <td><span class="badge ${i.status}">${STATUS_TEXT[i.status]}</span></td>
              <td class="num">
                <button class="icon-btn danger" data-del-limit="${i.category_id}" title="Удалить лимит" aria-label="Удалить лимит">✕</button>
              </td>
            </tr>`).join('')}
          <tr class="total-row">
            <td>Итого</td>
            <td class="num">${fmtMoney(budget.totals.plan)}</td>
            <td class="num">${fmtMoney(budget.totals.fact)}</td>
            <td class="num" style="color:${budget.totals.left < 0 ? 'var(--rust)' : 'inherit'}">${fmtMoney(budget.totals.left)}</td>
            <td colspan="2"></td>
          </tr>
        </tbody>
      </table>
    </div>` : `
    <div class="empty">
      <div class="empty-mark">◫</div>
      <h3>Лимиты не заданы</h3>
      <p>Добавьте первую категорию с лимитом ниже — или скопируйте лимиты с прошлого месяца.</p>
    </div>`;

  view.innerHTML = `
    <div class="page-head">
      <div>
        <h1 class="page-title">Планирование</h1>
        <p class="page-sub">Лимиты расходов по категориям · ${monthLabel(state.month)}</p>
      </div>
      <div style="display:flex;gap:10px;flex-wrap:wrap">
        <button class="btn btn-ghost btn-sm" id="copy-limits">Скопировать с прошлого месяца</button>
        ${monthSwitchHtml()}
      </div>
    </div>

    ${rowsHtml}

    <div class="section-label">Добавить лимит</div>
    <div class="panel">
      ${available.length ? `
        <form id="add-limit" class="inline-form">
          <div class="field">
            <label for="l-cat">Категория</label>
            <select id="l-cat">
              ${available.map((c) => `<option value="${c.id}">${esc(c.name)}</option>`).join('')}
            </select>
          </div>
          <div class="field">
            <label for="l-amount">Лимит, ₽</label>
            <input id="l-amount" type="text" inputmode="decimal" placeholder="0,00" style="width:140px">
          </div>
          <button class="btn btn-primary" type="submit">Добавить</button>
        </form>` : `
        <p style="margin:0;color:var(--ink-soft)">Все категории расходов уже имеют лимит в этом месяце.</p>`}
    </div>
  `;

  bindMonthSwitch(view);

  $('#copy-limits').addEventListener('click', async () => {
    if (budget.items.length && !confirm('Лимиты этого месяца будут заменены. Продолжить?')) return;
    try {
      const res = await api(`/api/budget/${state.month}/copy-from-prev`, { method: 'POST', body: {} });
      toast(`Скопировано лимитов: ${res.data.copied}`);
      renderPlanning();
    } catch (err) {
      toast(err.message, true);
    }
  });

  view.querySelectorAll('.limit-input').forEach((input) => {
    const save = async () => {
      try {
        await api(`/api/budget/${state.month}/${input.dataset.cat}`, {
          method: 'PUT',
          body: { limit_amount: input.value.trim() },
        });
        toast('Лимит сохранён');
        renderPlanning();
      } catch (err) {
        toast(err.message, true);
        input.value = String(
          budget.items.find((i) => i.category_id === input.dataset.cat).limit,
        ).replace('.', ',');
      }
    };
    input.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); save(); } });
    input.addEventListener('blur', save);
  });

  view.querySelectorAll('[data-del-limit]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      if (!confirm('Удалить лимит этой категории? Операции не затрагиваются.')) return;
      try {
        await api(`/api/budget/${state.month}/${btn.dataset.delLimit}`, { method: 'DELETE' });
        toast('Лимит удалён');
        renderPlanning();
      } catch (err) {
        toast(err.message, true);
      }
    });
  });

  const addForm = $('#add-limit');
  if (addForm) {
    addForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      try {
        await api(`/api/budget/${state.month}/${$('#l-cat').value}`, {
          method: 'PUT',
          body: { limit_amount: $('#l-amount').value.trim() || '0' },
        });
        toast('Лимит добавлен');
        renderPlanning();
      } catch (err) {
        toast(err.message, true);
      }
    });
  }
}

/* --------------------------- Раздел: Настройки --------------------------- */

async function renderSettings() {
  const view = $('#view');
  const catsPayload = await api('/api/categories');
  const categories = catsPayload.data;
  const token = localStorage.getItem('bt_token') || '';

  const chipHtml = (c) => `
    <span class="chip">
      <button class="chip-edit" data-rename="${c.id}" data-name="${esc(c.name)}" title="Переименовать">${esc(c.name)}</button>
      <button class="chip-del" data-del-cat="${c.id}" title="Удалить" aria-label="Удалить категорию">✕</button>
    </span>`;

  const expenseCats = categories.filter((c) => c.kind === 'expense');
  const incomeCats = categories.filter((c) => c.kind === 'income');

  view.innerHTML = `
    <div class="page-head">
      <div>
        <h1 class="page-title">Настройки</h1>
        <p class="page-sub">Категории, данные и доступ</p>
      </div>
    </div>

    <div class="settings-grid">
      <div class="panel">
        <h3>Категории расходов</h3>
        <p class="panel-sub">Нажмите на название, чтобы переименовать.</p>
        <div class="chip-list">${expenseCats.map(chipHtml).join('') || '<span class="panel-sub">Нет категорий</span>'}</div>
        <h3 style="margin-top:24px">Категории доходов</h3>
        <div class="chip-list" style="margin-top:10px">${incomeCats.map(chipHtml).join('') || '<span class="panel-sub">Нет категорий</span>'}</div>

        <form id="add-cat" class="inline-form" style="margin-top:18px">
          <div class="field">
            <label for="c-name">Название</label>
            <input id="c-name" type="text" maxlength="40" placeholder="Например, Кафе" style="width:180px">
          </div>
          <div class="field">
            <label for="c-kind">Тип</label>
            <select id="c-kind" style="width:140px">
              <option value="expense">Расход</option>
              <option value="income">Доход</option>
            </select>
          </div>
          <button class="btn btn-primary" type="submit">Добавить</button>
        </form>
      </div>

      <div class="panel">
        <h3>Доступ к данным</h3>
        <p class="panel-sub">
          Регистрация не нужна: сервис запоминает этот браузер по токену.
          Данные хранятся на сервере и переживают очистку истории браузера.
        </p>
        <div class="token-box">${esc(token)}</div>

        <div style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:22px">
          <button class="btn btn-ghost" id="export-all">Экспорт всех данных (CSV)</button>
        </div>

        <h3>Сброс браузера</h3>
        <p class="panel-sub">
          Удаляет токен этого браузера. Данные на сервере останутся,
          но открыть их с этого браузера без токена будет нельзя.
        </p>
        <button class="btn btn-danger" id="reset-browser">Сбросить данные этого браузера</button>
      </div>
    </div>
  `;

  view.querySelectorAll('[data-rename]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const name = prompt('Новое название категории:', btn.dataset.name);
      if (name === null) return;
      try {
        await api(`/api/categories/${btn.dataset.rename}`, {
          method: 'PUT',
          body: { name: name.trim() },
        });
        toast('Категория переименована');
        renderSettings();
      } catch (err) {
        toast(err.message, true);
      }
    });
  });

  view.querySelectorAll('[data-del-cat]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      if (!confirm('Удалить категорию? Если по ней есть записи, удаление будет запрещено.')) return;
      try {
        await api(`/api/categories/${btn.dataset.delCat}`, { method: 'DELETE' });
        toast('Категория удалена');
        renderSettings();
      } catch (err) {
        toast(err.message, true);
      }
    });
  });

  $('#add-cat').addEventListener('submit', async (e) => {
    e.preventDefault();
    const name = $('#c-name').value.trim();
    if (!name) { toast('Укажите название категории', true); return; }
    try {
      await api('/api/categories', {
        method: 'POST',
        body: { name, kind: $('#c-kind').value },
      });
      toast('Категория добавлена');
      renderSettings();
    } catch (err) {
      toast(err.message, true);
    }
  });

  $('#export-all').addEventListener('click', () => {
    downloadCsv().catch(() => toast('Не удалось выгрузить данные', true));
  });

  $('#reset-browser').addEventListener('click', () => {
    if (!confirm('Удалить токен этого браузера? Данные на сервере останутся, но без токена к ним не будет доступа.')) return;
    localStorage.removeItem('bt_token');
    toast('Токен удалён, создаётся новый доступ…');
    setTimeout(() => location.reload(), 800);
  });
}

/* --------------------------- Ошибки полей --------------------------- */

function clearFieldErrors() {
  document.querySelectorAll('.field.has-error').forEach((f) => {
    f.classList.remove('has-error');
    const e = $('.error-text', f);
    if (e) e.textContent = '';
  });
}

function showFieldErrors(err) {
  if (!err.fields || !Object.keys(err.fields).length) return;
  clearFieldErrors();
  Object.entries(err.fields).forEach(([name, message]) => {
    const field = document.querySelector(`.field[data-field="${name}"]`);
    if (!field) return;
    field.classList.add('has-error');
    const slot = $('.error-text', field);
    if (slot) slot.textContent = message;
  });
}

/* --------------------------- Тихое обновление обзора --------------------------- */

function renderOverviewQuiet() {
  // Обзор обновится при следующем переходе; здесь — ничего не делаем,
  // чтобы не сбивать фокус с формы.
}

/* --------------------------- Старт --------------------------- */

render();
