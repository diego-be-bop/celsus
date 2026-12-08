{
  const $ = (s) => document.querySelector(s);
  const q = $('#q'), list = $('#list'), code = $('#code'), editor = $('#editor');
  const header = $('#header'), listTitle = $('#list-title'), status = $('#status');
  const btnOpen = $('#btn-open'), btnEdit = $('#btn-edit'), btnSave = $('#btn-save');

  const HELP = 'Enter open in editor   ·   Ctrl+E edit here   ·   Esc hide   ·   Ctrl+T skin   ·   Ctrl+Q quit';
  const HELP_EDIT = 'Editing   ·   Ctrl+S save to file   ·   Esc discard changes';

  let items = [], kind = 'recent', sel = -1, terms = [], editing = false;
  let seq = 0, timer = null, info = {theme: 'frost', themes: ['frost']}, message = null;

  const api = () => window.pywebview.api;
  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => (
    {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));

  function highlight(text) {
    const words = terms.filter((t) => t.length >= 3);
    if (!words.length) return esc(text);
    const re = new RegExp('(' + words.join('|') + ')', 'gi');
    return String(text).split(re).map((part, i) => i % 2 ? `<mark>${esc(part)}</mark>` : esc(part)).join('');
  }

  function setStatus(text, tone) {
    status.textContent = text;
    status.dataset.tone = tone || '';
  }
  function idleStatus() {
    if (editing) return setStatus(HELP_EDIT, 'warn');
    if (message) return setStatus(message.text, message.tone);
    setStatus(HELP);
  }
  function flash(text, tone) {
    message = {text, tone};
    idleStatus();
    clearTimeout(flash.t);
    flash.t = setTimeout(() => { message = null; idleStatus(); }, 6000);
  }

  function renderList() {
    list.innerHTML = items.map((it, i) => kind === 'recent'
      ? `<li role="option" class="recent${i === sel ? ' on' : ''}" data-i="${i}"><span class="name">${esc(it)}</span><span class="where">again</span></li>`
      : `<li role="option" class="${i === sel ? 'on' : ''}" data-i="${i}"><span class="name">${esc(it.name)}</span><span class="where">${esc(it.where)}</span></li>`
    ).join('');
    const on = list.querySelector('.on');
    if (on) on.scrollIntoView({block: 'nearest'});
    $('#m-hits').textContent = kind === 'results' ? String(items.length) : '0';
    renderPreview();
  }

  function renderPreview() {
    if (editing) return;
    const it = items[sel];
    const isResult = kind === 'results' && it;
    btnOpen.disabled = btnEdit.disabled = !isResult;
    btnSave.disabled = true;
    if (!it) { header.textContent = ''; code.innerHTML = ''; return; }
    if (!isResult) { header.textContent = 'Press Enter to run this search again'; code.innerHTML = ''; return; }
    header.innerHTML = `<b>${esc(it.kind)}</b> · ${esc(it.file)} · ${esc(it.location)} <span class="dir">${esc(it.dir)}</span>`;
    code.innerHTML = highlight(it.text);
    code.scrollTop = 0;
  }

  async function showRecent() {
    const recent = await api().recent();
    if (editing || q.value.trim()) return;
    items = recent; kind = 'recent'; sel = items.length ? 0 : -1; terms = [];
    listTitle.textContent = items.length ? 'Recent searches' : 'Type to search your memory';
    renderList();
  }

  async function runSearch() {
    clearTimeout(timer);
    const text = q.value.trim();
    if (!text) return showRecent();
    const mine = ++seq;
    const found = await api().search(text);
    if (mine !== seq || editing) return;
    items = found.items; terms = found.terms; kind = 'results'; sel = items.length ? 0 : -1;
    listTitle.textContent = items.length ? `${items.length} results` : 'No matches';
    renderList();
  }

  function schedule() { clearTimeout(timer); timer = setTimeout(runSearch, 160); }

  function move(step) {
    if (!items.length || editing) return;
    sel = Math.max(0, Math.min(items.length - 1, sel + step));
    renderList();
  }

  function remember() { if (kind === 'results' && items.length) api().remember(q.value); }

  async function activate() {
    const it = items[sel];
    if (!it || editing) return;
    if (kind === 'recent') { q.value = it; q.focus(); return runSearch(); }
    remember();
    await api().open(it);
  }

  async function beginEdit() {
    const it = items[sel];
    if (editing || kind !== 'results' || !it) return;
    if (it.kind === 'cell') return flash('Notebook cells are read-only here. Press Enter to open the notebook instead.', 'warn');
    const res = await api().begin_edit(it);
    if (!res.ok) return flash(res.error, 'warn');
    remember();
    editing = true;
    document.body.classList.add('editing');
    header.innerHTML = `<b>editing</b> · ${esc(it.file)} · lines ${res.start}-${res.end} <span class="dir">${esc(it.dir)}</span>`;
    code.hidden = true; editor.hidden = false;
    editor.value = res.text;
    q.disabled = true; btnOpen.disabled = btnEdit.disabled = true; btnSave.disabled = false;
    editor.focus(); editor.setSelectionRange(0, 0); editor.scrollTop = 0;
    idleStatus();
  }

  function leaveEdit() {
    editing = false;
    document.body.classList.remove('editing');
    editor.hidden = true; code.hidden = false; q.disabled = false;
    q.focus();
  }

  async function saveEdit() {
    if (!editing) return;
    const res = await api().save_edit(editor.value);
    if (!res.ok) return flash(res.error, 'warn');
    leaveEdit();
    flash(`Saved ${res.file} (lines ${res.start}-${res.end}). Updating the index...`, 'ok');
    renderPreview();
  }

  function cancelEdit() { api().cancel_edit(); leaveEdit(); renderPreview(); idleStatus(); }

  function hide() { if (editing) return cancelEdit(); remember(); api().hide(); }

  function applyTheme(name) {
    document.documentElement.dataset.theme = name;
    $('#skin').href = `themes/${name}.css`;
  }
  async function cycleTheme() {
    const list = info.themes, next = list[(list.indexOf(info.theme) + 1) % list.length];
    info.theme = await api().set_theme(next);
    applyTheme(info.theme);
    flash(`Skin: ${info.theme}`, 'ok');
  }

  async function loadInfo() {
    info = await api().info();
    applyTheme(info.theme);
    $('#hotkey').textContent = info.hotkey ? `${info.hotkey}  show / hide` : '';
    $('#m-model').textContent = info.model;
    if (info.model === 'keywords only') flash('Semantic search unavailable; matching words only.', 'warn');
    idleStatus();
  }

  q.addEventListener('input', schedule);
  list.addEventListener('click', (e) => {
    const li = e.target.closest('li'); if (!li) return;
    sel = Number(li.dataset.i); renderList();
  });
  list.addEventListener('dblclick', activate);
  btnOpen.addEventListener('click', activate);
  btnEdit.addEventListener('click', beginEdit);
  btnSave.addEventListener('click', saveEdit);
  $('#btn-hide').addEventListener('click', hide);
  $('#btn-quit').addEventListener('click', () => api().quit());
  $('#btn-skin').addEventListener('click', cycleTheme);

  editor.addEventListener('keydown', (e) => {
    if (e.key !== 'Tab') return;
    e.preventDefault();
    editor.setRangeText('    ', editor.selectionStart, editor.selectionEnd, 'end');
  });

  document.addEventListener('keydown', (e) => {
    const ctrl = e.ctrlKey || e.metaKey, k = e.key.toLowerCase();
    if (ctrl && k === 's') { e.preventDefault(); return saveEdit(); }
    if (ctrl && k === 'e') { e.preventDefault(); return beginEdit(); }
    if (ctrl && k === 'q') { e.preventDefault(); return api().quit(); }
    if (ctrl && k === 't') { e.preventDefault(); return cycleTheme(); }
    if (e.key === 'Escape') { e.preventDefault(); return hide(); }
    if (editing) return;
    if (e.key === 'ArrowDown') { e.preventDefault(); return move(1); }
    if (e.key === 'ArrowUp') { e.preventDefault(); return move(-1); }
    if (e.key === 'Enter') { e.preventDefault(); return activate(); }
  });

  window.celsus = {
    onShow() {
      if (editing) return editor.focus();
      q.focus(); q.select();
      if (!q.value.trim()) showRecent();
    },
    onEvent(event) {
      if (event === 'status') loadInfo().then(() => { if (!editing && q.value.trim()) runSearch(); });
      if (event === 'index' && !editing) q.value.trim() ? runSearch() : showRecent();
    },
    state() {
      return {query: q.value, kind, sel, editing, theme: info.theme, model: info.model,
              items: items.map((it) => (typeof it === 'string' ? it : it.name)),
              status: status.textContent, editor: editing ? editor.value : null};
    },
    type(text) { q.value = text; return runSearch(); },
    pick(i) { sel = i; renderList(); },
    activate, beginEdit, saveEdit, cancelEdit, cycleTheme,
    edit(text) { editor.value = text; },
  };

  window.addEventListener('pywebviewready', async () => {
    await loadInfo();
    await showRecent();
    q.focus();
  });
}
