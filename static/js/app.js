'use strict';

/* =========================================================================
   Баланс — трекер бюджета. Фронтенд: hash-роутинг, разделы «Обзор»,
   «Операции», «Аналитика», «Планирование», «Настройки», экраны входа.
   ========================================================================= */

const MONTHS = ['январь', 'февраль', 'март', 'апрель', 'май', 'июнь',
  'июль', 'август', 'сентябрь', 'октябрь', 'ноябрь', 'декабрь'];
const MONTHS_SHORT = ['янв', 'фев', 'мар', 'апр', 'май', 'июн',
  'июл', 'авг', 'сен', 'окт', 'ноя', 'дек'];

const STATUS_TEXT = {
  ok: 'В пределах лимита',
  near: 'Приближается к лимиту',
  over: 'Лимит превышен',
};

const PUBLIC_ROUTES = new Set(['login', 'register', 'forgot-password', 'reset-password']);

const state = {
  month: currentMonth(),
  opTab: 'expense',
  editTx: null,
  opItems: [],
  opPage: 1,
  budgetItems: [],
  hist: { from: '', to: '', type: '', category: '', q: '', page: 1, items: [], total: 0, pages: 1 },
  user: null,
  analytics: { months: 12, catType: 'expense', cmp: null, cmpResult: null },
  chat: { open: false, messages: [], busy: false },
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

function monthShortLabel(month) {
  const yy = month.slice(2, 4);
  return `${MONTHS_SHORT[+month.slice(5, 7) - 1]} ${yy}`;
}

function dateLabel(iso) {
  return `${iso.slice(8, 10)}.${iso.slice(5, 7)}.${iso.slice(0, 4)}`;
}

function fmtMoney(n) {
  const negative = n < 0;
  const [int, frac] = Math.abs(n).toFixed(2).split('.');
  const grouped = int.replace(/\B(?=(\d{3})+(?!\d))/g, ' ');
  const body = frac === '00' ? grouped : `${grouped},${frac}`;
  return `${negative ? '−' : ''}${body} ₽`;
}

function fmtCompact(n) {
  const abs = Math.abs(n);
  if (abs >= 1e6) return `${(n / 1e6).toFixed(abs % 1e6 === 0 ? 0 : 1).replace('.', ',')} млн`;
  if (abs >= 1e3) return `${Math.round(n / 1e3)} тыс.`;
  return String(Math.round(n));
}

function toast(message, isError = false) {
  const el = $('#toast');
  el.textContent = message;
  el.classList.toggle('error', isError);
  el.classList.add('show');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.remove('show'), 3600);
}

/* --------------------------- API --------------------------- */

function csrfToken() {
  return $('meta[name="csrf-token"]')?.content || '';
}

function setCsrfToken(token) {
  if (!token) return;
  const meta = $('meta[name="csrf-token"]');
  if (meta) meta.content = token;
}

async function api(path, { method = 'GET', body, retry = true } = {}) {
  const headers = {};
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (method !== 'GET' && method !== 'HEAD') headers['X-CSRF-Token'] = csrfToken();

  let res;
  try {
    res = await fetch(path, {
      method,
      headers,
      credentials: 'same-origin',
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  } catch {
    throw new Error('Нет связи с сервером, попробуйте ещё раз');
  }

  // Сессия пропала (например, истёк срок): заводим гостевую и повторяем один раз.
  const isAuthCall = path.startsWith('/api/auth/') || path.startsWith('/api/profile');
  if (res.status === 401 && retry && !isAuthCall) {
    const guestOk = await ensureGuest();
    if (guestOk) return api(path, { method, body, retry: false });
  }

  let payload = null;
  try { payload = await res.json(); } catch { /* не JSON — считаем пустым */ }
  if (!res.ok) {
    const err = new Error(payload?.error?.message || 'Не удалось выполнить запрос');
    err.code = payload?.error?.code;
    err.fields = payload?.error?.fields || {};
    err.status = res.status;
    throw err;
  }
  return payload;
}

async function downloadCsv(params = {}) {
  const qs = new URLSearchParams(
    Object.entries(params).filter(([, v]) => v !== '' && v != null),
  ).toString();
  let res;
  try {
    res = await fetch(`/api/export.csv${qs ? `?${qs}` : ''}`, { credentials: 'same-origin' });
  } catch {
    toast('Не удалось выгрузить данные', true);
    return;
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

/* --------------------------- Пользователь и сессия --------------------------- */

function applyAuthPayload(data) {
  if (!data) return;
  if (data.csrf_token) setCsrfToken(data.csrf_token);
  if (data.user !== undefined) state.user = data.user;
  renderUserMenu();
  renderGuestBanner();
}

async function ensureGuest() {
  try {
    const payload = await api('/api/auth/guest', { method: 'POST', body: {}, retry: false });
    applyAuthPayload(payload.data);
    return true;
  } catch (err) {
    toast(err.message, true);
    return false;
  }
}

async function refreshMe() {
  try {
    const payload = await api('/api/auth/me', { retry: false });
    applyAuthPayload(payload.data);
  } catch { /* не критично для текущего экрана */ }
}

function renderUserMenu() {
  const el = $('#user-menu');
  if (!el) return;
  const u = state.user;
  const route = currentRoute();
  if (!u || PUBLIC_ROUTES.has(route)) { el.innerHTML = ''; return; }

  if (u.is_guest) {
    el.innerHTML = `
      <a class="user-link" href="#/login">Войти</a>
      <a class="btn btn-primary btn-sm" href="#/register">Регистрация</a>`;
    return;
  }

  const name = u.display_name || u.email || 'Профиль';
  el.innerHTML = `
    <span class="user-name" title="${esc(u.email || '')}">${esc(name)}</span>
    <a class="user-link" href="#/settings">Профиль</a>
    <button class="btn btn-ghost btn-sm" id="logout-btn" type="button">Выйти</button>`;

  $('#logout-btn').addEventListener('click', async () => {
    try {
      const payload = await api('/api/auth/logout', { method: 'POST', body: {} });
      setCsrfToken(payload.data.csrf_token);
      state.user = null;
      resetChat();
      await ensureGuest();
      toast('Вы вышли из аккаунта');
      if (location.hash === '#/login') render();
      else location.hash = '#/login';
    } catch (err) {
      toast(err.message, true);
    }
  });
}

function renderGuestBanner() {
  const el = $('#guest-banner');
  if (!el) return;
  const u = state.user;
  const route = currentRoute();
  if (!u || !u.is_guest || PUBLIC_ROUTES.has(route)) {
    el.hidden = true;
    el.innerHTML = '';
    return;
  }
  const g = u.guest || { left: 0, limit: 10 };
  el.hidden = false;
  el.innerHTML = `
    <div class="guest-banner-inner">
      <span>Гостевой режим: осталось <b>${g.left}</b> из ${g.limit} операций.
        Зарегистрируйтесь, чтобы сохранить данные.</span>
      <a class="btn btn-primary btn-sm" href="#/register">Зарегистрироваться</a>
    </div>`;
}

/* --------------------------- Роутинг --------------------------- */

const routes = {
  overview: renderOverview,
  transactions: renderTransactions,
  analytics: renderAnalytics,
  planning: renderPlanning,
  settings: renderSettings,
  login: renderLogin,
  register: renderRegister,
  'forgot-password': renderForgotPassword,
  'reset-password': renderResetPassword,
};

function currentRoute() {
  const name = location.hash.replace(/^#\//, '').split('?')[0];
  return routes[name] ? name : 'overview';
}

function routeParams() {
  const query = location.hash.split('?')[1] || '';
  return new URLSearchParams(query);
}

async function render(options = {}) {
  const keepScroll = Boolean(options && options.keepScroll);
  const name = currentRoute();
  const isPublic = PUBLIC_ROUTES.has(name);
  document.body.classList.toggle('is-auth', isPublic);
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
    if (err.status === 401 && !isPublic) {
      location.hash = '#/login';
      return;
    }
  }
  renderUserMenu();
  renderGuestBanner();
  updateChatVisibility();
  if (!keepScroll) window.scrollTo(0, 0);
}

window.addEventListener('hashchange', () => render());

/* --------------------------- Экраны входа и регистрации --------------------------- */

function authShell({ title, sub, body, wide = false }) {
  return `
    <section class="auth-wrap${wide ? ' wide' : ''}">
      <div class="panel auth-card">
        <a class="auth-logo" href="#/overview">
          <span class="wordmark-mark">₽</span>
          <span class="wordmark-text">Баланс<em>трекер бюджета</em></span>
        </a>
        <h1 class="auth-title">${title}</h1>
        ${sub ? `<p class="panel-sub">${sub}</p>` : ''}
        <div id="auth-error" class="auth-error" role="alert" hidden></div>
        ${body}
      </div>
    </section>`;
}

function showAuthError(message) {
  const box = $('#auth-error');
  if (!box) return;
  if (!message) { box.hidden = true; box.textContent = ''; return; }
  box.hidden = false;
  box.textContent = message;
}

function setFormBusy(form, busy) {
  form.querySelectorAll('button, input, select').forEach((el) => { el.disabled = busy; });
}

function renderLogin() {
  const view = $('#view');
  view.innerHTML = authShell({
    title: 'Вход',
    sub: 'Войдите, чтобы открыть свои операции с любого устройства.',
    body: `
      <form id="login-form" class="auth-form" novalidate>
        <div class="field" data-field="email">
          <label for="a-email">Email</label>
          <input id="a-email" name="email" type="email" autocomplete="email" placeholder="name@example.com">
          <span class="error-text"></span>
        </div>
        <div class="field" data-field="password">
          <label for="a-password">Пароль</label>
          <input id="a-password" name="password" type="password" autocomplete="current-password">
          <span class="error-text"></span>
        </div>
        <button class="btn btn-primary auth-submit" type="submit">Войти</button>
      </form>
      <div class="auth-links">
        <a href="#/forgot-password">Забыли пароль?</a>
        <span>Нет аккаунта? <a href="#/register">Зарегистрироваться</a></span>
      </div>
      <p class="auth-note">Можно продолжить без регистрации —
        <a href="#/overview">вернуться в гостевой режим</a>.</p>`,
  });

  const form = $('#login-form');
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    clearFieldErrors();
    showAuthError('');
    const payload = { email: form.email.value.trim(), password: form.password.value };
    setFormBusy(form, true);
    try {
      const res = await api('/api/auth/login', { method: 'POST', body: payload, retry: false });
      applyAuthPayload(res.data);
      toast('Вы вошли в аккаунт');
      location.hash = '#/overview';
    } catch (err) {
      showFieldErrors(err);
      if (!Object.keys(err.fields || {}).length) showAuthError(err.message);
      setFormBusy(form, false);
    }
  });
}

function renderRegister() {
  const isGuest = state.user?.is_guest;
  const view = $('#view');
  view.innerHTML = authShell({
    title: 'Регистрация',
    sub: isGuest
      ? 'Аккаунт создаётся на основе гостевого: все операции и лимиты сохранятся.'
      : 'Email и пароль — всё, что нужно для начала.',
    wide: true,
    body: `
      <form id="register-form" class="auth-form" novalidate>
        <div class="field" data-field="display_name">
          <label for="r-name">Имя (необязательно)</label>
          <input id="r-name" name="display_name" type="text" maxlength="60" autocomplete="name" placeholder="Как к вам обращаться">
          <span class="error-text"></span>
        </div>
        <div class="field" data-field="email">
          <label for="r-email">Email</label>
          <input id="r-email" name="email" type="email" autocomplete="email" placeholder="name@example.com">
          <span class="error-text"></span>
        </div>
        <div class="field" data-field="password">
          <label for="r-password">Пароль</label>
          <input id="r-password" name="password" type="password" autocomplete="new-password" minlength="8" placeholder="Не короче 8 символов">
          <span class="error-text"></span>
        </div>
        <div class="field field-check" data-field="consent">
          <label class="check-label">
            <input type="checkbox" name="consent" id="r-consent">
            <span>Согласен(на) на обработку персональных данных в соответствии с 152-ФЗ</span>
          </label>
          <span class="error-text"></span>
        </div>
        <button class="btn btn-primary auth-submit" type="submit">Создать аккаунт</button>
      </form>
      <div class="auth-links">
        <span>Уже есть аккаунт? <a href="#/login">Войти</a></span>
      </div>`,
  });

  const form = $('#register-form');
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    clearFieldErrors();
    showAuthError('');
    const payload = {
      display_name: form.display_name.value.trim(),
      email: form.email.value.trim(),
      password: form.password.value,
      consent: form.consent.checked,
    };
    setFormBusy(form, true);
    try {
      const res = await api('/api/auth/register', { method: 'POST', body: payload, retry: false });
      applyAuthPayload(res.data);
      toast('Аккаунт создан');
      location.hash = '#/overview';
    } catch (err) {
      showFieldErrors(err);
      if (!Object.keys(err.fields || {}).length) showAuthError(err.message);
      setFormBusy(form, false);
    }
  });
}

function renderForgotPassword() {
  const view = $('#view');
  view.innerHTML = authShell({
    title: 'Восстановление пароля',
    sub: 'Укажите email аккаунта — пришлём ссылку для задания нового пароля. Ссылка действует 30 минут.',
    body: `
      <form id="forgot-form" class="auth-form" novalidate>
        <div class="field" data-field="email">
          <label for="f-email">Email</label>
          <input id="f-email" name="email" type="email" autocomplete="email" placeholder="name@example.com">
          <span class="error-text"></span>
        </div>
        <button class="btn btn-primary auth-submit" type="submit">Отправить ссылку</button>
      </form>
      <div id="forgot-done" class="auth-done" hidden></div>
      <div class="auth-links">
        <a href="#/login">Вернуться ко входу</a>
      </div>`,
  });

  const form = $('#forgot-form');
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    clearFieldErrors();
    showAuthError('');
    setFormBusy(form, true);
    try {
      const res = await api('/api/auth/forgot-password', {
        method: 'POST', body: { email: form.email.value.trim() }, retry: false,
      });
      form.hidden = true;
      const done = $('#forgot-done');
      done.hidden = false;
      done.textContent = res.data.message;
    } catch (err) {
      showFieldErrors(err);
      if (!Object.keys(err.fields || {}).length) showAuthError(err.message);
      setFormBusy(form, false);
    }
  });
}

function renderResetPassword() {
  const token = routeParams().get('token') || '';
  const view = $('#view');
  view.innerHTML = authShell({
    title: 'Новый пароль',
    sub: 'Придумайте новый пароль для входа в аккаунт.',
    body: `
      <form id="reset-form" class="auth-form" novalidate>
        <div class="field" data-field="password">
          <label for="p-password">Новый пароль</label>
          <input id="p-password" name="password" type="password" autocomplete="new-password" minlength="8" placeholder="Не короче 8 символов">
          <span class="error-text"></span>
        </div>
        <div class="field" data-field="password2">
          <label for="p-password2">Повторите пароль</label>
          <input id="p-password2" name="password2" type="password" autocomplete="new-password">
          <span class="error-text"></span>
        </div>
        <button class="btn btn-primary auth-submit" type="submit">Сохранить пароль</button>
      </form>
      <div class="auth-links">
        <a href="#/forgot-password">Запросить новую ссылку</a>
        <a href="#/login">Ко входу</a>
      </div>`,
  });

  const form = $('#reset-form');
  if (!token) {
    showAuthError('В ссылке нет токена. Запросите восстановление пароля ещё раз.');
  }
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    clearFieldErrors();
    showAuthError('');
    if (form.password.value !== form.password2.value) {
      showFieldErrors({ fields: { password2: 'Пароли не совпадают' } });
      return;
    }
    setFormBusy(form, true);
    try {
      const res = await api('/api/auth/reset-password', {
        method: 'POST', body: { token, password: form.password.value }, retry: false,
      });
      applyAuthPayload(res.data);
      toast('Пароль изменён, вы вошли в аккаунт');
      location.hash = '#/overview';
    } catch (err) {
      showFieldErrors(err);
      if (!Object.keys(err.fields || {}).length) showAuthError(err.message);
      setFormBusy(form, false);
    }
  });
}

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

/* --------------------------- Раздел: Обзор --------------------------- */

// Список категорий с долями — общий блок для «Обзора» и «Аналитики»
function catShareHtml(cats, type) {
  const maxShare = Math.max(1, ...cats.items.map((i) => i.share));
  return cats.items.length ? `
    <div class="cat-share-list">
      ${cats.items.map((i) => `
        <div class="cat-share-row">
          <div class="cat-row-head">
            <span class="cat-name">${esc(i.name)}</span>
            <span class="cat-figures"><b>${fmtMoney(i.amount)}</b> · ${i.share}%</span>
          </div>
          <div class="share-bar"><i class="${type}" style="width:${(i.share / maxShare * 100).toFixed(1)}%"></i></div>
          <span class="cat-count">Операций: ${i.count}</span>
        </div>`).join('')}
    </div>` : `
    <div class="empty">
      <div class="empty-mark">∅</div>
      <h3>${type === 'expense' ? 'Расходов' : 'Доходов'} за этот месяц нет</h3>
      <p>Выберите другой месяц или добавьте операции.</p>
    </div>`;
}

async function renderOverview() {
  const [dateFrom, dateTo] = monthBounds(state.month);
  const [summaryPayload, catsPayload] = await Promise.all([
    api(`/api/summary/${state.month}`),
    api(`/api/analytics/categories?from=${dateFrom}&to=${dateTo}&type=expense`),
  ]);
  const data = summaryPayload.data;
  const cats = catsPayload.data;
  const view = $('#view');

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

    <div class="section-label">Структура: расходы за ${monthLabel(state.month)}</div>
    <div class="cat-total">Всего: <b>${fmtMoney(cats.total)}</b></div>
    ${catShareHtml(cats, 'expense')}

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
        <div class="field form-actions" style="flex-direction:row;gap:10px">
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
      await refreshMe();
      await renderOpTab();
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
        await refreshMe();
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
        await refreshMe();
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

/* --------------------------- Раздел: Аналитика --------------------------- */

function niceStep(maxValue) {
  const raw = maxValue / 4;
  const pow = Math.pow(10, Math.floor(Math.log10(raw || 1)));
  const norm = raw / pow;
  let mult = 1;
  if (norm > 5) mult = 10;
  else if (norm > 2) mult = 5;
  else if (norm > 1) mult = 2;
  return mult * pow;
}

function buildMonthlyChart(items) {
  const W = 720, H = 270, padL = 58, padR = 12, padT = 16, padB = 38;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const maxValue = Math.max(1, ...items.map((i) => Math.max(i.income, i.expense)));
  const step = niceStep(maxValue);
  const top = Math.ceil(maxValue / step) * step;
  const ticks = [];
  for (let v = 0; v <= top + step * 0.001; v += step) ticks.push(v);

  const grid = ticks.map((v) => {
    const y = padT + plotH - (v / top) * plotH;
    return `
      <line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" class="chart-grid"/>
      <text x="${padL - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end" class="chart-axis">${esc(fmtCompact(v))}</text>`;
  }).join('');

  const groupW = plotW / items.length;
  const barW = Math.min(18, Math.max(3, groupW * 0.3));
  const labelEvery = items.length > 16 ? 2 : 1;

  const bars = items.map((item, idx) => {
    const cx = padL + groupW * idx + groupW / 2;
    const hInc = (item.income / top) * plotH;
    const hExp = (item.expense / top) * plotH;
    const yInc = padT + plotH - hInc;
    const yExp = padT + plotH - hExp;
    const label = idx % labelEvery === 0
      ? `<text x="${cx.toFixed(1)}" y="${H - 14}" text-anchor="middle" class="chart-axis">${monthShortLabel(item.month)}</text>`
      : '';
    const title = `${monthLabel(item.month)}: доходы ${fmtMoney(item.income)}, расходы ${fmtMoney(item.expense)}`;
    return `
      <g>
        <title>${esc(title)}</title>
        <rect x="${(cx - barW - 1).toFixed(1)}" y="${yInc.toFixed(1)}" width="${barW.toFixed(1)}"
              height="${Math.max(hInc, 0).toFixed(1)}" rx="3" class="chart-bar income"></rect>
        <rect x="${(cx + 1).toFixed(1)}" y="${yExp.toFixed(1)}" width="${barW.toFixed(1)}"
              height="${Math.max(hExp, 0).toFixed(1)}" rx="3" class="chart-bar expense"></rect>
        ${label}
      </g>`;
  }).join('');

  return `
    <svg class="chart-svg" viewBox="0 0 ${W} ${H}" role="img"
         aria-label="Динамика доходов и расходов по месяцам" preserveAspectRatio="xMidYMid meet">
      ${grid}
      <line x1="${padL}" y1="${padT + plotH}" x2="${W - padR}" y2="${padT + plotH}" class="chart-base"/>
      ${bars}
    </svg>`;
}

async function renderAnalytics() {
  const view = $('#view');
  const an = state.analytics;
  if (!an.cmp) {
    const prev = shiftMonth(state.month, -1);
    const [pf, pt] = monthBounds(prev);
    const [cf, ct] = monthBounds(state.month);
    an.cmp = { from1: pf, to1: pt, from2: cf, to2: ct };
  }
  const [dateFrom, dateTo] = monthBounds(state.month);
  const cmp = an.cmp;

  const [monthlyPayload, catsPayload, cmpPayload] = await Promise.all([
    api(`/api/analytics/monthly?months=${an.months}&to=${state.month}`),
    api(`/api/analytics/categories?from=${dateFrom}&to=${dateTo}&type=${an.catType}`),
    api(`/api/analytics/compare?from1=${cmp.from1}&to1=${cmp.to1}&from2=${cmp.from2}&to2=${cmp.to2}`),
  ]);
  const monthly = monthlyPayload.data;
  const cats = catsPayload.data;
  const compare = cmpPayload.data;
  an.cmpResult = compare;

  const hasMonthlyData = monthly.items.some((i) => i.income > 0 || i.expense > 0);
  const monthlyBlock = hasMonthlyData ? `
    <div class="panel">
      <div class="panel-head">
        <div class="chart-legend">
          <span><i class="legend-dot income"></i>Доходы</span>
          <span><i class="legend-dot expense"></i>Расходы</span>
        </div>
        <label class="inline-select">Период
          <select id="an-months">
            ${[6, 12, 24].map((m) => `<option value="${m}" ${an.months === m ? 'selected' : ''}>${m} мес.</option>`).join('')}
          </select>
        </label>
      </div>
      <div class="chart-scroll">${buildMonthlyChart(monthly.items)}</div>
    </div>
    <div class="table-wrap" style="margin-top:14px">
      <table class="data">
        <thead>
          <tr><th>Месяц</th><th class="num">Доходы</th><th class="num">Расходы</th>
              <th class="num">Баланс</th><th class="num">Норма сбережений</th></tr>
        </thead>
        <tbody>
          ${monthly.items.map((i) => `
            <tr>
              <td style="text-transform:capitalize">${monthLabel(i.month)}</td>
              <td class="num amount income">${fmtMoney(i.income)}</td>
              <td class="num amount expense">${fmtMoney(i.expense)}</td>
              <td class="num" style="color:${i.balance < 0 ? 'var(--rust)' : 'var(--green)'};font-weight:600">${fmtMoney(i.balance)}</td>
              <td class="num">${i.savings_rate == null ? '—' : `${i.savings_rate}%`}</td>
            </tr>`).join('')}
        </tbody>
      </table>
    </div>` : `
    <div class="empty">
      <div class="empty-mark">◔</div>
      <h3>Данных для графика пока нет</h3>
      <p>Добавьте доходы и расходы — динамика появится автоматически.</p>
      <a class="btn btn-primary" href="#/transactions">Добавить операцию</a>
    </div>`;

  const catsBlock = catShareHtml(cats, an.catType);

  const diffClass = (v) => (v > 0 ? 'is-up' : v < 0 ? 'is-down' : '');
  const pctText = (item) => {
    if (item.pct == null) return item.diff === 0 ? '—' : 'новое';
    const sign = item.pct > 0 ? '+' : '';
    return `${sign}${item.pct}%`;
  };
  const deltaBlock = (title, items, emptyText) => `
    <div class="delta-col">
      <div class="section-label" style="margin-top:0">${title}</div>
      ${items.length ? items.map((i) => `
        <div class="delta-row">
          <span>${esc(i.name)} <small>${i.type === 'income' ? 'доход' : 'расход'}</small></span>
          <b class="${diffClass(i.diff)}">${i.diff > 0 ? '+' : '−'}${fmtMoney(Math.abs(i.diff))}</b>
        </div>`).join('') : `<p class="panel-sub">${emptyText}</p>`}
    </div>`;

  view.innerHTML = `
    <div class="page-head">
      <div>
        <h1 class="page-title">Аналитика</h1>
        <p class="page-sub">Динамика по месяцам, структура категорий и сравнение периодов</p>
      </div>
      ${monthSwitchHtml()}
    </div>

    <div class="section-label" style="margin-top:0">Динамика по месяцам</div>
    ${monthlyBlock}

    <div class="section-label">Структура: ${an.catType === 'expense' ? 'расходы' : 'доходы'} за ${monthLabel(state.month)}</div>
    <div class="tabs" role="tablist" style="margin-bottom:14px">
      <button type="button" data-cat-type="expense" class="${an.catType === 'expense' ? 'active' : ''}">Расходы</button>
      <button type="button" data-cat-type="income" class="${an.catType === 'income' ? 'active' : ''}">Доходы</button>
    </div>
    <div class="cat-total">Всего: <b>${fmtMoney(cats.total)}</b></div>
    ${catsBlock}

    <div class="section-label">Сравнение периодов</div>
    <div class="panel">
      <form id="cmp-form" class="cmp-form" novalidate>
        <fieldset class="cmp-period">
          <legend>Период 1 (было)</legend>
          <div class="field"><label for="c-from1">С</label><input id="c-from1" type="date" value="${cmp.from1}"></div>
          <div class="field"><label for="c-to1">По</label><input id="c-to1" type="date" value="${cmp.to1}"></div>
        </fieldset>
        <fieldset class="cmp-period">
          <legend>Период 2 (стало)</legend>
          <div class="field"><label for="c-from2">С</label><input id="c-from2" type="date" value="${cmp.from2}"></div>
          <div class="field"><label for="c-to2">По</label><input id="c-to2" type="date" value="${cmp.to2}"></div>
        </fieldset>
        <button class="btn btn-primary" type="submit" style="align-self:flex-end">Сравнить</button>
      </form>

      <div class="stat-grid" style="margin-top:20px">
        <div class="stat-card is-income">
          <div class="stat-label">Доходы</div>
          <div class="stat-value is-positive" style="font-size:24px">${fmtMoney(compare.period2.income)}</div>
          <div class="stat-hint">было ${fmtMoney(compare.period1.income)} · изменение ${fmtMoney(compare.period2.income - compare.period1.income)}</div>
        </div>
        <div class="stat-card is-expense">
          <div class="stat-label">Расходы</div>
          <div class="stat-value is-negative" style="font-size:24px">${fmtMoney(compare.period2.expense)}</div>
          <div class="stat-hint">было ${fmtMoney(compare.period1.expense)} · изменение ${fmtMoney(compare.period2.expense - compare.period1.expense)}</div>
        </div>
        <div class="stat-card is-balance">
          <div class="stat-label">Баланс</div>
          <div class="stat-value ${compare.period2.balance < 0 ? 'is-negative' : 'is-positive'}" style="font-size:24px">${fmtMoney(compare.period2.balance)}</div>
          <div class="stat-hint">было ${fmtMoney(compare.period1.balance)} · изменение ${fmtMoney(compare.period2.balance - compare.period1.balance)}</div>
        </div>
      </div>

      ${compare.categories.length ? `
        <div class="table-wrap" style="margin-top:18px">
          <table class="data">
            <thead>
              <tr><th>Категория</th><th>Тип</th><th class="num">Было</th><th class="num">Стало</th>
                  <th class="num">Изменение</th><th class="num">%</th></tr>
            </thead>
            <tbody>
              ${compare.categories.map((c) => `
                <tr>
                  <td><b>${esc(c.name)}</b></td>
                  <td><span class="badge ${c.type}">${c.type === 'income' ? 'Доход' : 'Расход'}</span></td>
                  <td class="num">${fmtMoney(c.amount1)}</td>
                  <td class="num">${fmtMoney(c.amount2)}</td>
                  <td class="num ${diffClass(c.diff)}" style="font-weight:600">${c.diff > 0 ? '+' : c.diff < 0 ? '−' : ''}${fmtMoney(Math.abs(c.diff))}</td>
                  <td class="num ${diffClass(c.diff)}">${pctText(c)}</td>
                </tr>`).join('')}
            </tbody>
          </table>
        </div>
        <div class="delta-grid">
          ${deltaBlock('Сильнее всего выросли', compare.growth, 'Роста по категориям нет.')}
          ${deltaBlock('Сильнее всего снизились', compare.decline, 'Снижения по категориям нет.')}
        </div>` : `
        <p class="panel-sub" style="margin-top:18px">В выбранных периодах операций нет — сравнивать пока нечего.</p>`}
    </div>
  `;

  // Переключатель месяца меняет и период сравнения по умолчанию
  view.querySelectorAll('[data-shift]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.month = shiftMonth(state.month, +btn.dataset.shift);
      state.analytics.cmp = null;
      render();
    });
  });

  const monthsSelect = $('#an-months');
  if (monthsSelect) {
    monthsSelect.addEventListener('change', (e) => {
      an.months = +e.target.value;
      renderAnalytics().catch((err) => toast(err.message, true));
    });
  }

  view.querySelectorAll('[data-cat-type]').forEach((btn) => {
    btn.addEventListener('click', () => {
      an.catType = btn.dataset.catType;
      renderAnalytics().catch((err) => toast(err.message, true));
    });
  });

  $('#cmp-form').addEventListener('submit', (e) => {
    e.preventDefault();
    an.cmp = {
      from1: $('#c-from1').value,
      to1: $('#c-to1').value,
      from2: $('#c-from2').value,
      to2: $('#c-to2').value,
    };
    renderAnalytics().catch((err) => toast(err.message, true));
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

function categoriesPanelHtml(categories, isGuest) {
  const chipHtml = (c) => (isGuest
    ? `<span class="chip chip-readonly">${esc(c.name)}</span>`
    : `<span class="chip">
         <button class="chip-edit" data-rename="${c.id}" data-name="${esc(c.name)}" title="Переименовать">${esc(c.name)}</button>
         <button class="chip-del" data-del-cat="${c.id}" title="Удалить" aria-label="Удалить категорию">✕</button>
       </span>`);

  const expenseCats = categories.filter((c) => c.kind === 'expense');
  const incomeCats = categories.filter((c) => c.kind === 'income');

  return `
    <div class="panel">
      <h3>Категории расходов</h3>
      <p class="panel-sub">${isGuest
        ? 'В гостевом режиме используются стандартные категории — менять их нельзя.'
        : 'Нажмите на название, чтобы переименовать.'}</p>
      <div class="chip-list">${expenseCats.map(chipHtml).join('') || '<span class="panel-sub">Нет категорий</span>'}</div>
      <h3 style="margin-top:24px">Категории доходов</h3>
      <div class="chip-list" style="margin-top:10px">${incomeCats.map(chipHtml).join('') || '<span class="panel-sub">Нет категорий</span>'}</div>
      ${isGuest ? `
        <p class="panel-sub" style="margin:14px 0 0">
          <a href="#/register">Зарегистрируйтесь</a>, чтобы добавлять и переименовывать категории.
        </p>` : `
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
        </form>`}
    </div>`;
}

function guestProfileHtml() {
  const g = state.user?.guest || { left: 0, limit: 10, used: 0 };
  return `
    <div class="panel">
      <h3>Гостевой режим</h3>
      <p class="panel-sub">
        Вы работаете без регистрации: доступно не более ${g.limit} операций, осталось <b>${g.left}</b>.
        Гостевые данные хранятся 30 дней с последней активности.
      </p>
      <div class="profile-actions">
        <a class="btn btn-primary" href="#/register">Зарегистрироваться</a>
        <a class="btn btn-ghost" href="#/login">Войти в аккаунт</a>
      </div>
      <p class="panel-sub" style="margin-top:14px">
        При регистрации все операции и лимиты перейдут в аккаунт автоматически.
      </p>

      <h3 style="margin-top:24px">Экспорт данных</h3>
      <p class="panel-sub">Скачать все операции в CSV (Excel, «;», UTF-8 с BOM).</p>
      <button class="btn btn-ghost" id="export-all">Экспорт всех данных (CSV)</button>
    </div>`;
}

function accountProfileHtml(user) {
  return `
    <div class="panel">
      <h3>Профиль</h3>
      <p class="panel-sub">Email: <b>${esc(user.email)}</b></p>
      <form id="profile-form" class="inline-form">
        <div class="field" data-field="display_name" style="flex:1;min-width:180px">
          <label for="p-name">Имя</label>
          <input id="p-name" type="text" maxlength="60" value="${esc(user.display_name || '')}" placeholder="Как к вам обращаться">
          <span class="error-text"></span>
        </div>
        <button class="btn btn-primary" type="submit">Сохранить</button>
      </form>

      <h3 style="margin-top:26px">Смена пароля</h3>
      <p class="panel-sub">После смены пароля входы на других устройствах завершатся.</p>
      <form id="password-form" class="auth-form" style="max-width:none">
        <div class="field" data-field="current_password">
          <label for="p-current">Текущий пароль</label>
          <input id="p-current" type="password" autocomplete="current-password">
          <span class="error-text"></span>
        </div>
        <div class="field" data-field="new_password">
          <label for="p-new">Новый пароль</label>
          <input id="p-new" type="password" autocomplete="new-password" minlength="8" placeholder="Не короче 8 символов">
          <span class="error-text"></span>
        </div>
        <button class="btn btn-primary" type="submit">Изменить пароль</button>
      </form>

      <h3 style="margin-top:26px">Экспорт данных</h3>
      <p class="panel-sub">Скачать все операции в CSV (Excel, «;», UTF-8 с BOM).</p>
      <button class="btn btn-ghost" id="export-all">Экспорт всех данных (CSV)</button>

      <h3 style="margin-top:26px">Удаление аккаунта</h3>
      <p class="panel-sub">
        Аккаунт, операции, категории и лимиты будут удалены без возможности восстановления.
      </p>
      <form id="delete-form" class="inline-form">
        <div class="field" data-field="password" style="flex:1;min-width:180px">
          <label for="p-del-pass">Пароль для подтверждения</label>
          <input id="p-del-pass" type="password" autocomplete="current-password">
          <span class="error-text"></span>
        </div>
        <button class="btn btn-danger" type="submit">Удалить аккаунт</button>
      </form>
    </div>`;
}

async function renderSettings() {
  const view = $('#view');
  const catsPayload = await api('/api/categories');
  const categories = catsPayload.data;
  const user = state.user || {};
  const isGuest = !!user.is_guest;

  view.innerHTML = `
    <div class="page-head">
      <div>
        <h1 class="page-title">Настройки</h1>
        <p class="page-sub">${isGuest ? 'Категории, гостевой доступ и экспорт' : 'Категории, профиль и безопасность'}</p>
      </div>
    </div>

    <div class="settings-grid">
      ${categoriesPanelHtml(categories, isGuest)}
      ${isGuest ? guestProfileHtml() : accountProfileHtml(user)}
    </div>
  `;

  // --- категории (только для зарегистрированных) ---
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

  const addCatForm = $('#add-cat');
  if (addCatForm) {
    addCatForm.addEventListener('submit', async (e) => {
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
  }

  // --- экспорт ---
  $('#export-all').addEventListener('click', () => {
    downloadCsv().catch(() => toast('Не удалось выгрузить данные', true));
  });

  if (isGuest) return;

  // --- профиль: имя ---
  $('#profile-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    clearFieldErrors();
    const name = $('#p-name').value.trim();
    try {
      const res = await api('/api/profile', { method: 'PUT', body: { display_name: name } });
      applyAuthPayload(res.data);
      toast('Имя сохранено');
      renderSettings();
    } catch (err) {
      showFieldErrors(err);
      toast(err.message, true);
    }
  });

  // --- смена пароля ---
  $('#password-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    clearFieldErrors();
    const payload = {
      current_password: $('#p-current').value,
      new_password: $('#p-new').value,
    };
    try {
      const res = await api('/api/profile/password', { method: 'POST', body: payload });
      applyAuthPayload(res.data);
      toast('Пароль изменён');
      renderSettings();
    } catch (err) {
      showFieldErrors(err);
      toast(err.message, true);
    }
  });

  // --- удаление аккаунта ---
  $('#delete-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    clearFieldErrors();
    const password = $('#p-del-pass').value;
    if (!password) {
      showFieldErrors({ fields: { password: 'Введите пароль' } });
      return;
    }
    if (!confirm('Удалить аккаунт и все данные? Отменить будет нельзя.')) return;
    try {
      const res = await api('/api/profile', { method: 'DELETE', body: { password }, retry: false });
      setCsrfToken(res.data.csrf_token);
      state.user = null;
      resetChat();
      await ensureGuest();
      toast('Аккаунт и данные удалены');
      location.hash = '#/overview';
    } catch (err) {
      showFieldErrors(err);
      toast(err.message, true);
    }
  });
}

/* --------------------------- ИИ-помощник (чат) --------------------------- */

const CHAT_SUGGESTIONS = ['−450 такси', '+50000 зарплата', 'итоги за декабрь', 'структура расходов'];

function chatHistoryForServer() {
  return state.chat.messages
    .filter((m) => !m.isError && (m.role === 'user' || (m.role === 'assistant' && m.text)))
    .slice(-10)
    .map((m) => ({ role: m.role, content: m.text }));
}

function chatMessageHtml(m, idx) {
  if (m.role === 'user') {
    return `<div class="chat-msg user"><div class="chat-bubble">${esc(m.text)}</div></div>`;
  }
  const engineLabel = m.engine === 'ai' || m.engine === 'confirm'
    ? 'ИИ-помощник'
    : m.engine === 'local' ? 'Без ИИ · быстрый разбор'
      : m.engine === 'fallback' ? 'Без ИИ' : '';

  const actions = (m.actions || []).map((a, ai) => {
    const undo = a.undo
      ? (a.undone
        ? '<span class="chat-undone">отменено</span>'
        : `<button type="button" class="chat-undo" data-undo-msg="${idx}" data-undo-action="${ai}">${esc(a.undo.label || 'Отменить')}</button>`)
      : '';
    return `<div class="chat-action">
      <span class="chat-action-mark" aria-hidden="true">✓</span>
      <span class="chat-action-text">${esc(a.summary)}</span>${undo}
    </div>`;
  }).join('');

  let pending = '';
  if (m.pending) {
    const p = m.pending;
    if (p.resolved === 'confirmed') {
      pending = '<div class="chat-pending is-resolved"><span class="chat-pending-note">Подтверждено</span></div>';
    } else if (p.resolved === 'cancelled') {
      pending = '<div class="chat-pending is-resolved"><span class="chat-pending-note">Отменено</span></div>';
    } else {
      pending = `<div class="chat-pending">
        <div class="chat-pending-text">${esc(p.description)}</div>
        <div class="chat-pending-actions">
          <button type="button" class="btn btn-danger btn-sm" data-confirm-msg="${idx}">Подтвердить</button>
          <button type="button" class="btn btn-ghost btn-sm" data-cancel-msg="${idx}">Отмена</button>
        </div>
      </div>`;
    }
  }

  return `<div class="chat-msg assistant">
    <div class="chat-bubble${m.isError ? ' is-error' : ''}">${esc(m.text)}</div>
    ${actions ? `<div class="chat-actions">${actions}</div>` : ''}
    ${pending}
    ${engineLabel ? `<div class="chat-engine">${engineLabel}</div>` : ''}
  </div>`;
}

function renderChat() {
  const panel = $('#chat-panel');
  const fab = $('#chat-fab');
  if (!panel || !fab) return;
  const visible = state.chat.open && !fab.hidden;
  panel.hidden = !visible;
  fab.setAttribute('aria-expanded', visible ? 'true' : 'false');
  if (!visible) return;

  const box = $('#chat-messages');
  const msgs = state.chat.messages;
  const greeting = `Здравствуйте! Помогу записать расход или доход, создать категорию, поставить лимит и посмотреть аналитику.
Напишите, например: «−450 такси», «+50000 зарплата», «итоги за декабрь» — или задайте вопрос своими словами.`;

  box.innerHTML = `
    <div class="chat-msg assistant"><div class="chat-bubble">${esc(greeting)}</div></div>
    ${msgs.length ? '' : `<div class="chat-suggestions">
      ${CHAT_SUGGESTIONS.map((s) => `<button type="button" class="chat-suggest" data-suggest="${esc(s)}">${esc(s)}</button>`).join('')}
    </div>`}
    ${msgs.map((m, i) => chatMessageHtml(m, i)).join('')}
    ${state.chat.busy ? '<div class="chat-msg assistant"><div class="chat-bubble chat-typing">Печатаю…</div></div>' : ''}
  `;

  box.querySelectorAll('[data-suggest]').forEach((btn) => {
    btn.addEventListener('click', () => sendChatMessage(btn.dataset.suggest));
  });
  box.querySelectorAll('[data-undo-msg]').forEach((btn) => {
    btn.addEventListener('click', () => undoChatAction(+btn.dataset.undoMsg, +btn.dataset.undoAction));
  });
  box.querySelectorAll('[data-confirm-msg]').forEach((btn) => {
    btn.addEventListener('click', () => confirmChatAction(+btn.dataset.confirmMsg));
  });
  box.querySelectorAll('[data-cancel-msg]').forEach((btn) => {
    btn.addEventListener('click', () => cancelChatAction(+btn.dataset.cancelMsg));
  });
  box.scrollTop = box.scrollHeight;
}

let chatRefreshTimer = null;

// Обновить текущий экран после действия из чата, не сбрасывая прокрутку
function scheduleChatRefresh() {
  clearTimeout(chatRefreshTimer);
  chatRefreshTimer = setTimeout(async () => {
    try {
      await refreshMe();
      await render({ keepScroll: true });
    } catch { /* обновление экрана не критично */ }
  }, 0);
}

function applyChatResponse(data) {
  state.chat.messages.push({
    role: 'assistant',
    text: data.reply || '',
    engine: data.engine || null,
    actions: data.actions || [],
    pending: data.pending || null,
  });
  if (data.refresh) scheduleChatRefresh();
}

function pushChatError(message) {
  state.chat.messages.push({
    role: 'assistant',
    text: message || 'Не удалось получить ответ',
    engine: null,
    actions: [],
    pending: null,
    isError: true,
  });
}

async function sendChatMessage(text) {
  const clean = String(text || '').trim();
  if (!clean || state.chat.busy) return;
  const history = chatHistoryForServer();
  state.chat.messages.push({ role: 'user', text: clean, actions: [], pending: null, engine: null });
  state.chat.busy = true;
  renderChat();
  try {
    const payload = await api('/api/ai/chat', { method: 'POST', body: { message: clean, history } });
    applyChatResponse(payload.data);
  } catch (err) {
    pushChatError(err.message);
  } finally {
    state.chat.busy = false;
    renderChat();
  }
}

async function confirmChatAction(msgIndex) {
  const msg = state.chat.messages[msgIndex];
  if (!msg || !msg.pending || msg.pending.resolved || state.chat.busy) return;
  state.chat.busy = true;
  renderChat();
  try {
    const payload = await api('/api/ai/chat', { method: 'POST', body: { confirm_token: msg.pending.token } });
    msg.pending.resolved = 'confirmed';
    applyChatResponse(payload.data);
  } catch (err) {
    pushChatError(err.message);
  } finally {
    state.chat.busy = false;
    renderChat();
  }
}

function cancelChatAction(msgIndex) {
  const msg = state.chat.messages[msgIndex];
  if (!msg || !msg.pending || msg.pending.resolved) return;
  msg.pending.resolved = 'cancelled';
  state.chat.messages.push({
    role: 'assistant', text: 'Действие отменено.', engine: null, actions: [], pending: null,
  });
  renderChat();
}

async function undoChatAction(msgIndex, actionIndex) {
  const msg = state.chat.messages[msgIndex];
  const action = msg && msg.actions ? msg.actions[actionIndex] : null;
  if (!action || !action.undo || action.undone) return;
  try {
    await api(action.undo.url, { method: action.undo.method || 'DELETE' });
    action.undone = true;
    toast('Операция отменена');
    renderChat();
    await refreshMe();
    await render({ keepScroll: true });
  } catch (err) {
    toast(err.message, true);
  }
}

function resetChat() {
  state.chat = { open: false, messages: [], busy: false };
  renderChat();
}

function updateChatVisibility() {
  const fab = $('#chat-fab');
  if (!fab) return;
  const hide = PUBLIC_ROUTES.has(currentRoute());
  fab.hidden = hide;
  if (hide) state.chat.open = false;
  renderChat();
}

function resizeChatInput() {
  const input = $('#chat-input');
  if (!input) return;
  input.style.height = 'auto';
  input.style.height = `${Math.min(input.scrollHeight, 110)}px`;
}

function initChat() {
  const fab = $('#chat-fab');
  const form = $('#chat-form');
  const input = $('#chat-input');
  const closeBtn = $('#chat-close');
  if (!fab || !form || !input || !closeBtn) return;

  fab.addEventListener('click', () => {
    state.chat.open = !state.chat.open;
    renderChat();
    if (state.chat.open) setTimeout(() => input.focus(), 0);
  });
  closeBtn.addEventListener('click', () => {
    state.chat.open = false;
    renderChat();
    fab.focus();
  });
  form.addEventListener('submit', (e) => {
    e.preventDefault();
    if (state.chat.busy) return;
    const text = input.value;
    input.value = '';
    resizeChatInput();
    sendChatMessage(text);
  });
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      form.requestSubmit();
    }
  });
  input.addEventListener('input', resizeChatInput);
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && state.chat.open) {
      state.chat.open = false;
      renderChat();
      fab.focus();
    }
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

/* --------------------------- Старт --------------------------- */

async function init() {
  try {
    const payload = await api('/api/auth/me', { retry: false });
    applyAuthPayload(payload.data);
  } catch (err) {
    if (err.status === 401) {
      await ensureGuest();
    } else {
      toast(err.message, true);
    }
  }
  initChat();
  render();
}

init();
