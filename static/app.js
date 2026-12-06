'use strict';
// freee Tag Switcher v2 — フロント
const TOKEN = document.querySelector('meta[name="fts-token"]').content;
// ページを復元した場合も、新しい接続として数える。
let disconnectBrowser;
window.addEventListener('pageshow', () => {
  if ('SharedWorker' in window) {
    const worker = new SharedWorker('/static/browser-connection.js', TOKEN);
    worker.port.postMessage({token: TOKEN});
    disconnectBrowser = () => worker.port.postMessage({closed: true});
  } else {
    const worker = new Worker('/static/browser-connection.js');
    worker.postMessage({token: TOKEN});
    disconnectBrowser = () => worker.terminate();
  }
});
window.addEventListener('pagehide', () => disconnectBrowser?.());

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const yen = (n) => (n == null ? '' : '¥' + Number(n).toLocaleString());

const TARGETS = [
  ['partner_both', '取引先（ヘッダ＋明細行）', 'partners'],
  ['partner', '取引先（取引ヘッダのみ）', 'partners'],
  ['partner_detail', '取引先（明細行のみ）', 'partners'],
  ['item', '品目', 'items'],
  ['section', '部門', 'sections'],
  ['tag', 'メモタグ', 'tags'],
  ['segment_1', 'セグメント1', 'seg1'],
  ['segment_2', 'セグメント2', 'seg2'],
  ['segment_3', 'セグメント3', 'seg3'],
];
const S = { status: null, masters: null, names: {}, deals: [], selected: new Set(), job: null, lastSpec: null };

// ---------------- 通信 ----------------
async function call(path, body, method) {
  const res = await fetch(path, {
    method: method || (body ? 'POST' : 'GET'),
    headers: { 'Content-Type': 'application/json', 'X-FTS-Token': TOKEN },
    body: body ? JSON.stringify(body) : undefined,
  });
  const j = await res.json().catch(() => ({ error: `HTTP ${res.status}` }));
  if (!res.ok) {
    if (j.auth) { toast('freee との連携が切れました。再連携してください', 'err'); show('settings'); }
    throw new Error(j.error || `HTTP ${res.status}`);
  }
  return j;
}
function toast(msg, kind = 'ok') {
  const t = document.createElement('div');
  t.className = 'toast ' + kind; t.textContent = msg;
  $('#toast').append(t); setTimeout(() => t.remove(), kind === 'err' ? 7000 : 3500);
}
async function busy(btn, fn) {
  const label = btn.innerHTML; btn.disabled = true; btn.innerHTML = '<span class="spin"></span>' + label;
  try { return await fn(); } catch (e) { toast(e.message, 'err'); } finally { btn.disabled = false; btn.innerHTML = label; }
}
function confirmModal(title, html, yes = 'OK', danger = false) {
  return new Promise((resolve) => {
    $('#modalTitle').textContent = title; $('#modalBody').innerHTML = html;
    const y = $('#modalYes'); y.textContent = yes; y.className = danger ? 'danger-btn' : 'primary';
    $('#modal').hidden = false;
    const done = (v) => { $('#modal').hidden = true; y.onclick = $('#modalNo').onclick = null; resolve(v); };
    y.onclick = () => done(true); $('#modalNo').onclick = () => done(false);
  });
}
function show(v) {
  $$('.view').forEach((el) => (el.hidden = el.id !== 'v-' + v));
  $$('.tab').forEach((t) => t.classList.toggle('active', t.dataset.view === v || (v === 'job' && t.dataset.view === 'main')));
  syncRunbar();
  if (v === 'history') loadHistory();
  if (v === 'settings') loadSettings();
}

// ---------------- ステップ・実行バー ----------------
function setStep(n) {
  $$('#stepper li').forEach((li) => {
    const k = Number(li.dataset.step);
    li.classList.toggle('done', k < n); li.classList.toggle('active', k === n);
  });
}
function refreshStep() {
  if ($('#page2').hidden) return setStep(1);
  setStep($('#resultCard').hidden ? 2 : 3);
}
function syncRunbar() { $('#runbar').hidden = $('#v-main').hidden || $('#page2').hidden || $('#resultCard').hidden; }
function specOk() { try { currentSpec(); return true; } catch { return false; } }
function goPage(n) {
  if (n === 2) {
    const spec = currentSpec(); // 未入力ならここでエラー表示
    const t = TARGETS.find((x) => x[0] === spec.target)[1];
    const f = fieldOf(spec.target);
    const mode = spec.target === 'tag' ? `（${$('#tagMode').selectedOptions[0].textContent}）` : '';
    $('#specText').innerHTML = `<span class="spec-kind">${esc(t)}${esc(mode)}</span>
      <span class="before">${esc(nameOf(f, spec.from))}</span><span class="spec-arrow">→</span><span class="after">${esc(nameOf(f, spec.to))}</span>`;
  }
  $('#page1').hidden = n !== 1; $('#page2').hidden = n !== 2;
  syncRunbar(); refreshStep(); window.scrollTo({ top: 0, behavior: 'smooth' });
}
function updateSpecCheck() {
  $('#toSearch').disabled = !specOk();
  $('#specCheck').textContent = specOk() ? '' : '変更前と変更後を選ぶと、次へ進めます。';
}
$('#toSearch').onclick = () => { try { goPage(2); } catch (e) { toast(e.message, 'err'); } };
$('#backToSpec').onclick = () => goPage(1);
$$('#stepper li').forEach((li) => { li.onclick = () => {
  const k = Number(li.dataset.step);
  if (k === 1) goPage(1);
  else if (k <= 3 && specOk()) goPage(2);
}; });
function hideResults() { $('#resultCard').hidden = true; syncRunbar(); refreshStep(); updateSpecCheck(); }
function setMode(dry) {
  $('#dryRun').checked = dry;
  document.body.classList.toggle('mode-real', !dry); document.body.classList.toggle('mode-dry', dry);
  $('#modeDry').classList.toggle('on', dry); $('#modeReal').classList.toggle('on', !dry);
  $('#modeDry').setAttribute('aria-checked', String(dry)); $('#modeReal').setAttribute('aria-checked', String(!dry));
  counts();
}
$('#modeDry').onclick = () => setMode(true);
$('#modeReal').onclick = () => setMode(false);

// ---------------- 選択ピッカー（名前・ショートカットで検索できるコンボボックス） ----------------
class Picker {
  constructor(el, { allowEmpty = true, emptyLabel = '（空欄）' } = {}) {
    this.el = el; this.items = []; this.value = undefined; this.allowEmpty = allowEmpty; this.emptyLabel = emptyLabel;
    el.innerHTML = '<input class="pick-in" placeholder="名前で検索…"><ul class="pick-list" hidden></ul>';
    this.input = $('input', el); this.list = $('ul', el);
    this.input.addEventListener('focus', () => this.open());
    this.input.addEventListener('input', () => { this.value = undefined; this.open(); this.onchange?.(); });
    this.input.addEventListener('blur', () => setTimeout(() => (this.list.hidden = true), 150));
    this.input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { const f = $('li', this.list); if (f) f.dispatchEvent(new Event('mousedown')); e.preventDefault(); }
    });
  }
  setItems(items) { this.items = items || []; this.set(undefined); }
  open() {
    const q = this.input.value.trim().toLowerCase();
    const opts = (this.allowEmpty ? [{ id: null, name: this.emptyLabel }] : []).concat(this.items)
      .filter((x) => !q || x.name.toLowerCase().includes(q) || (x.shortcut || '').toLowerCase().includes(q) || String(x.id) === q)
      .slice(0, 80);
    this.list.innerHTML = opts.map((x, i) => `<li data-i="${i}">${esc(x.name)}${x.id ? `<small>${esc(x.id)}</small>` : ''}</li>`).join('')
      || '<li class="none">該当なし</li>';
    $$('li[data-i]', this.list).forEach((li) => li.addEventListener('mousedown', () => { this.set(opts[li.dataset.i].id); this.onchange?.(); }));
    this.list.hidden = false;
  }
  set(id) {
    this.value = id;
    this.input.value = id === undefined ? '' : id === null ? this.emptyLabel : (this.items.find((x) => x.id === id)?.name ?? String(id));
    this.el.classList.toggle('chosen', id !== undefined);
  }
}
const fromPick = new Picker($('#fromPick'));
const toPick = new Picker($('#toPick'));
const accountPick = new Picker($('#accountPick'), { emptyLabel: '（指定しない）' });

// ---------------- 設定・連携 ----------------
async function loadStatus() {
  S.status = await call('/api/status');
  const s = S.status;
  $('#companyLabel').textContent = s.linked ? (s.companyName || '事業所未選択') : '未連携';
  $('#companyLabel').classList.toggle('muted', !(s.linked && s.companyId));
  $('#companyLabel').parentElement.classList.toggle('on', !!(s.linked && s.companyId));
  return s;
}
async function loadSettings() {
  const s = await loadStatus();
  $('#redirectUri').textContent = s.redirectUri;
  $('#clientId').value = s.clientId || '';
  $('#linkState').textContent = s.linked ? '✅ 連携済みです（リフレッシュトークンはキーチェーンに保存）'
    : s.hasCredentials ? '未連携です。「freee と連携する」を押してください。' : 'まず Client ID / Secret を保存してください。';
  $('#companySel').innerHTML = '';
  if (s.linked) {
    try {
      const { companies } = await call('/api/companies');
      $('#companySel').innerHTML = companies.map((c) =>
        `<option value="${esc(c.id)}" ${c.id === s.companyId ? 'selected' : ''}>${esc(c.name)}（${esc(c.id)}）</option>`).join('');
    } catch (e) { toast(e.message, 'err'); }
  }
}
$('#copyRedirect').onclick = () => navigator.clipboard.writeText($('#redirectUri').textContent).then(() => toast('コピーしました'));
$('#saveCred').onclick = (e) => busy(e.currentTarget, async () => {
  await call('/api/credentials', { clientId: $('#clientId').value, clientSecret: $('#clientSecret').value });
  $('#clientSecret').value = ''; toast('保存しました'); loadSettings();
});
$('#authAuto').onclick = (e) => busy(e.currentTarget, async () => { location.href = (await call('/api/auth/start', { mode: 'auto' })).url; });
$('#authOobToggle').onclick = () => ($('#oobBox').hidden = !$('#oobBox').hidden);
$('#authOob').onclick = (e) => busy(e.currentTarget, async () => window.open((await call('/api/auth/start', { mode: 'oob' })).url, '_blank', 'noopener'));
$('#oobSubmit').onclick = (e) => busy(e.currentTarget, async () => {
  await call('/api/auth/code', { code: $('#oobCode').value }); $('#oobCode').value = ''; toast('連携しました🎉'); loadSettings();
});
$('#companySave').onclick = (e) => busy(e.currentTarget, async () => {
  const o = $('#companySel').selectedOptions[0]; if (!o) return;
  await call('/api/company', { id: Number(o.value), name: o.textContent.replace(/（\d+）$/, '') });
  S.masters = null; await loadStatus(); toast('事業所を切り替えました'); await enterMain();
});
$('#logout').onclick = async () => {
  if (!(await confirmModal('連携を解除しますか？', '<p>リフレッシュトークンを削除します。Client ID / Secret は残ります。</p>'))) return;
  await call('/api/logout', {}); toast('解除しました'); loadSettings();
};
$('#forget').onclick = async () => {
  if (!(await confirmModal('すべて消去しますか？', '<p>Client ID / Secret・トークン・事業所の選択を削除します（実行履歴は残ります）。</p>', '消去する', true))) return;
  await call('/api/forget', {}); toast('消去しました'); loadSettings();
};

// ---------------- メイン ----------------
async function enterMain() {
  const s = await loadStatus();
  if (!s.linked || !s.companyId) return show('settings');
  show('main');
  if (!S.masters) { await loadMasters(false); goPage(1); }
  renderPresets();
}
async function loadMasters(reload) {
  // 再読込でも選択中の内容は残す（消えたマスタだけ外れる）
  const keep = S.masters ? { target: $('#target').value, tagMode: $('#tagMode').value,
    from: fromPick.value, to: toPick.value, account: accountPick.value } : null;
  toast(reload ? 'freee からマスタを読み直しています…' : 'マスタを読み込んでいます…');
  let m;
  try { m = await call('/api/masters' + (reload ? '?reload=1' : '')); } catch (e) { toast(e.message, 'err'); return; }
  S.masters = m;
  m.seg1 = m.segments['1']; m.seg2 = m.segments['2']; m.seg3 = m.segments['3'];
  S.names = {};
  for (const [, , key] of TARGETS) S.names[key] = Object.fromEntries((m[key] || []).map((x) => [x.id, x.name]));
  S.names.accountItems = Object.fromEntries(m.accountItems.map((x) => [x.id, x.name]));
  $('#target').innerHTML = TARGETS.map(([v, l, key]) => `<option value="${v}" ${m[key] ? '' : 'disabled'}>${l}${m[key] ? '' : '（利用不可）'}</option>`).join('');
  accountPick.setItems(m.accountItems);
  if (keep && m[TARGETS.find((t) => t[0] === keep.target)[2]]) {
    $('#target').value = keep.target; onTarget(); $('#tagMode').value = keep.tagMode;
    const has = (list, id) => id === undefined || id === null || list.some((x) => x.id === id);
    const list = m[targetKey()];
    if (has(list, keep.from)) fromPick.set(keep.from);
    if (has(list, keep.to)) toPick.set(keep.to);
    if (has(m.accountItems, keep.account)) accountPick.set(keep.account);
  } else {
    // 前回選んだタグ種別を復元（このタブを開いている間だけ記憶）
    const last = sessionStorage.getItem('fts.target');
    if (last && m[TARGETS.find((t) => t[0] === last)?.[2]]) $('#target').value = last;
    onTarget();
    const lastMode = sessionStorage.getItem('fts.tagMode');
    if (lastMode && $('#target').value === 'tag') $('#tagMode').value = lastMode;
  }
  if (reload) {
    const n = ['partners', 'items', 'sections', 'tags'].reduce((a, k) => a + m[k].length, 0);
    toast(`マスタを読み直しました（取引先・品目・部門・メモタグ 計${n}件）`);
  }
}
$('#reloadMasters').onclick = (e) => busy(e.currentTarget, () => loadMasters(true));
function targetKey() { return TARGETS.find((t) => t[0] === $('#target').value)[2]; }
function onTarget() {
  const items = S.masters[targetKey()] || [];
  fromPick.setItems(items); toPick.setItems(items);
  const isTag = $('#target').value === 'tag';
  $('#tagModeWrap').hidden = !isTag;
  fromPick.emptyLabel = isTag ? '（すべての明細行）' : '（空欄）';
  toPick.emptyLabel = isTag ? '（なし）' : '（空欄にする）';
  fromPick.set(undefined); toPick.set(undefined);
  hideResults();
}
$('#target').onchange = () => { sessionStorage.setItem('fts.target', $('#target').value); onTarget(); };
$('#tagMode').onchange = () => { sessionStorage.setItem('fts.tagMode', $('#tagMode').value); hideResults(); };
fromPick.onchange = toPick.onchange = hideResults;
$('#swap').onclick = () => { const a = fromPick.value; fromPick.set(toPick.value); toPick.set(a); hideResults(); };

function currentSpec() {
  if (fromPick.value === undefined) throw new Error('「変更前」を選んでください');
  const target = $('#target').value, tagMode = $('#tagMode').value;
  if (toPick.value === undefined && !(target === 'tag' && tagMode === 'remove')) throw new Error('「変更後」を選んでください');
  return { target, tagMode, from: fromPick.value, to: toPick.value ?? null };
}
function nameOf(field, id) {
  if (id == null) return '（空欄）';
  const key = { partner_id: 'partners', item_id: 'items', section_id: 'sections',
    segment_1_tag_id: 'seg1', segment_2_tag_id: 'seg2', segment_3_tag_id: 'seg3', tag_ids: 'tags' }[field];
  if (Array.isArray(id)) return id.length ? id.map((t) => S.names.tags[t] ?? t).join('、') : '（なし）';
  return S.names[key]?.[id] ?? `#${id}`;
}
function changeHtml(c) {
  return `<div class="chg"><b>${esc(c.label)}</b> <span class="before">${esc(nameOf(c.field, c.before))}</span> → <span class="after">${esc(nameOf(c.field, c.after))}</span></div>`;
}

$('#search').onclick = (e) => busy(e.currentTarget, async () => {
  const spec = currentSpec();
  $('#resultCard').hidden = false; $('#truncNote').hidden = true; syncRunbar(); setStep(2);
  $('#dealTable tbody').innerHTML = Array.from({ length: 5 }, () => `<tr class="skeleton">${'<td><span></span></td>'.repeat(6)}</tr>`).join('');
  let r;
  try { r = await call('/api/search', {
    spec, startDate: $('#startDate').value, endDate: $('#endDate').value, type: $('#type').value,
    status: $('#status').value, accountItemId: accountPick.value || null, keyword: $('#keyword').value,
    onlyMatching: $('#onlyMatching').checked,
  }); } catch (err) { hideResults(); throw err; }
  S.deals = r.deals; S.lastSpec = spec;
  S.selected = new Set(r.deals.filter((d) => d.changes.length && !d.locked).map((d) => d.id));
  $('#truncNote').hidden = !r.truncated;
  $('#truncNote').textContent = `⚠️ 取得上限（${r.fetched}件）に達しました。期間などで絞り込んでください。`;
  $('#tableFilter').value = '';
  setMode(true); renderDeals(); setStep(3);
  $('#resultCard').scrollIntoView({ behavior: 'smooth', block: 'start' });
  toast(`${r.fetched}件中 ${r.deals.length}件 が該当しました`);
});
function renderDeals() {
  const q = $('#tableFilter').value.trim();
  const rows = S.deals.filter((d) => !q || JSON.stringify(d).includes(q) || (S.names.partners[d.partnerId] || '').includes(q));
  $('#dealTable tbody').innerHTML = rows.map((d) => {
    const desc = [...new Set(d.details.map((x) => S.names.accountItems[x.accountItemId]).filter(Boolean))].join('・');
    const memo = d.details.map((x) => x.description).filter(Boolean).join(' / ');
    const can = d.changes.length && !d.locked;
    return `<tr class="${can ? '' : 'dim'}">
      <td><input type="checkbox" data-id="${esc(d.id)}" ${S.selected.has(d.id) ? 'checked' : ''} ${can ? '' : 'disabled'}></td>
      <td>${esc(d.issueDate)}<br><small>${d.type === 'income' ? '収入' : '支出'}・#${esc(d.id)}</small></td>
      <td>${esc(S.names.partners[d.partnerId] || '')}</td>
      <td class="num">${yen(d.amount)}</td>
      <td>${esc(desc)}<br><small>${esc(memo)}</small></td>
      <td>${d.locked ? '<span class="warn">+更新行ありのため更新不可</span>' : d.changes.map(changeHtml).join('') || '<small class="muted">変更なし</small>'}</td></tr>`;
  }).join('') || '<tr><td colspan="6" class="empty">🔍 該当する取引はありません。期間や絞り込み条件を変えてみてください。</td></tr>';
  $$('#dealTable tbody input').forEach((cb) => cb.addEventListener('change', () => {
    const id = Number(cb.dataset.id); cb.checked ? S.selected.add(id) : S.selected.delete(id); counts();
  }));
  counts();
}
function counts() {
  $('#selCount').textContent = S.selected.size;
  $('#hitCount').textContent = S.deals.filter((d) => d.changes.length && !d.locked).length;
  const dry = $('#dryRun').checked;
  const n = S.selected.size;
  $('#run').textContent = dry ? '▶ ドライラン実行' : `⚠️ ${n}件を本番で変更`;
  $('#run').className = (dry ? 'primary' : 'danger-btn') + ' big-btn';
  $('#run').disabled = !n;
  $('#runSummary').innerHTML = !n ? '取引を選んでください'
    : dry ? `<b>${n}件</b> を試しに付け替えます。freee は変更されず、結果は CSV で保存されます。`
      : `<b>${n}件</b> の取引を freee 上で変更します。実行後は履歴から元に戻せます。`;
}
$('#tableFilter').oninput = renderDeals;
$('#selAll').onclick = () => { $$('#dealTable tbody input:not(:disabled)').forEach((cb) => S.selected.add(Number(cb.dataset.id))); renderDeals(); };
$('#selNone').onclick = () => { S.selected.clear(); renderDeals(); };

$('#run').onclick = (e) => busy(e.currentTarget, async () => {
  if (!S.selected.size) return toast('取引を選択してください', 'err');
  const dry = $('#dryRun').checked;
  const spec = S.lastSpec;
  const tl = TARGETS.find((t) => t[0] === spec.target)[1];
  const ok = await confirmModal(dry ? 'ドライランを実行します' : '⚠️ freee のデータを変更します',
    `<p><b>${esc(tl)}</b>：${esc(nameOf(fieldOf(spec.target), spec.from))} → ${esc(nameOf(fieldOf(spec.target), spec.to))}</p>
     <p>対象：<b>${S.selected.size}件</b></p>${dry ? '<p class="muted">freee は変更されません。</p>' : '<p class="warn">実行後は「履歴」から元に戻せます。</p>'}`,
    dry ? '実行' : '変更する', !dry);
  if (!ok) return;
  const ids = [...S.selected];
  // 本番は、画面で確認した差分と一致する取引だけをサーバーが更新する
  const expected = dry ? undefined : Object.fromEntries(S.deals.filter((d) => S.selected.has(d.id)).map((d) => [d.id, d.changes]));
  const { jobId } = await call('/api/run', { spec, dealIds: ids, dryRun: dry, companyId: S.status.companyId, expected });
  watchJob(jobId, dry ? 'ドライラン' : '付け替え実行', { spec, ids });
});
function fieldOf(target) {
  return target === 'tag' ? 'tag_ids' : target.startsWith('partner') ? 'partner_id'
    : target.startsWith('segment') ? `${target}_tag_id` : `${target}_id`;
}

// ---------------- ジョブ監視 ----------------
const STATUS = { OK: ['成功', 'ok'], DRY: ['ドライラン', 'dry'], SKIP: ['対象外', 'muted'], ERROR: ['エラー', 'err'], UNKNOWN: ['結果不明', 'err'], PENDING: ['処理中', 'muted'], STALE: ['要再確認', 'err'] };
let watchSeq = 0; // 新しい監視を始めたら古いループは止める
async function downloadCsv(runId) {
  // 合言葉は URL に載せずヘッダで送る（閲覧履歴・ダウンロード履歴に残さない）
  const res = await fetch(`/api/history/${encodeURIComponent(runId)}/csv`, { headers: { 'X-FTS-Token': TOKEN } });
  if (!res.ok) { toast(`CSVを取得できませんでした (HTTP ${res.status})`, 'err'); return false; }
  const url = URL.createObjectURL(await res.blob());
  Object.assign(document.createElement('a'), { href: url, download: `freee_tag_${runId}.csv` }).click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  return true;
}
async function watchJob(jobId, title, ctx) {
  const seq = ++watchSeq;
  let autoSaved = false;
  show('job'); $('#jobTitle').textContent = title; $('#jobActions').innerHTML = ''; $('#jobCancel').hidden = false;
  $('#jobCounts').innerHTML = ''; $('#jobTable tbody').innerHTML = ''; $('#bar').style.width = '0';
  $('#jobCancel').onclick = () => call(`/api/jobs/${encodeURIComponent(jobId)}/cancel`, {}).catch((e) => toast(e.message, 'err'));
  let fails = 0;
  for (;;) {
    if (seq !== watchSeq || $('#v-job').hidden) return; // 別の監視が始まった・画面を離れた
    let j;
    try { j = await call(`/api/jobs/${encodeURIComponent(jobId)}`); fails = 0; } catch (e) {
      if (++fails >= 5) {
        $('#jobText').textContent = '⚠️ アプリと通信できません。アプリが動いているか確認し、🕘 履歴で結果を確認してください。';
        return toast(e.message, 'err');
      }
      await new Promise((r) => setTimeout(r, 2000)); continue;
    }
    if (seq !== watchSeq) return;
    $('#jobMode').textContent = j.dryRun ? 'ドライラン（freee は変更していません）' : '本番（freee を変更）';
    $('#jobMode').classList.toggle('real', !j.dryRun);
    $('#bar').style.width = (j.total ? (j.done / j.total) * 100 : 100) + '%';
    $('#jobText').textContent = `${j.done} / ${j.total} 件` + (j.finished ? (j.halted ? '　⛔ 安全のため途中で停止しました' : j.cancelled ? '　中止しました' : '　完了') : '　処理中…');
    $('#jobCounts').innerHTML = Object.entries(j.counts).map(([k, n]) => `<div class="tile ${STATUS[k]?.[1] || ''}"><b>${esc(n)}</b><span>${STATUS[k]?.[0] || esc(k)}</span></div>`).join('');
    $('#jobTable tbody').innerHTML = j.results.map((r) => `<tr>
      <td>#${esc(r.dealId)}</td><td>${esc(r.issueDate)}</td>
      <td><span class="pill ${STATUS[r.status]?.[1] || ''}">${STATUS[r.status]?.[0] || esc(r.status)}</span></td>
      <td>${r.changes.map(changeHtml).join('')}${r.error ? `<div class="warn">${esc(r.error)}</div>` : ''}</td></tr>`).join('');
    if (j.finished) {
      $('#jobCancel').hidden = true;
      const acts = [
        ...(j.dryRun ? [] : ['<button class="primary" id="jaTop">トップに戻る（新しい付け替え）</button>']),
        `<button class="ghost" id="jaBack">← 付け替え画面へ</button>`,
        '<button class="ghost" id="jaCsv">⬇ CSVログ</button>'];
      const clean = !j.halted && !j.cancelled && !j.counts.ERROR && !j.counts.UNKNOWN;
      if (j.warning) toast(j.warning, 'err');
      // ドライランが終わったら、結果の CSV を自動で保存する
      if (j.dryRun && j.kind === 'apply' && !autoSaved && j.results.length) {
        autoSaved = true;
        downloadCsv(jobId).then((ok) => ok && toast('ドライランの結果を CSV で保存しました')).catch((e) => toast(e.message, 'err'));
      }
      if (j.counts.STALE) toast(`${j.counts.STALE}件は確認後に内容が変わっていたため、更新していません`, 'err');
      if (j.dryRun && j.kind === 'apply' && clean && j.counts.DRY) acts.push('<button class="danger-btn" id="jaReal">⚠️ この内容で本番実行</button>');
      if (j.dryRun && j.kind === 'undo' && clean && j.counts.DRY) acts.push('<button class="danger-btn" id="jaRealUndo">⚠️ 本当に元に戻す</button>');
      if (!j.dryRun && j.kind === 'apply' && j.counts.OK) acts.push('<button class="ghost" id="jaUndo">↩ この実行を元に戻す</button>');
      $('#jobActions').innerHTML = acts.join('');
      $('#jaBack').onclick = () => { show('main'); if (!j.dryRun) $('#search').click(); };
      if ($('#jaTop')) $('#jaTop').onclick = () => {
        // 1ページ目に戻り、変更前・変更後を空にして次の付け替えを始められるようにする
        show('main'); fromPick.set(undefined); toPick.set(undefined); $('#presetSel').value = '';
        S.deals = []; S.selected.clear(); hideResults(); goPage(1);
      };
      $('#jaCsv').onclick = (e) => busy(e.currentTarget, () => downloadCsv(jobId));
      if ($('#jaReal')) $('#jaReal').onclick = (e) => busy(e.currentTarget, async () => {
        const ids = j.results.filter((r) => r.status === 'DRY').map((r) => r.dealId);
        if (!(await confirmModal('⚠️ 本番実行します', `<p>ドライランで変更予定だった <b>${ids.length}件</b> を freee に反映します。</p><p class="muted">ドライランの後に内容が変わった取引は、更新せずに「要再確認」になります。</p>`, '変更する', true))) return;
        const r = await call('/api/run', { spec: ctx.spec, dealIds: ids, dryRun: false, companyId: S.status.companyId, fromRun: jobId });
        watchJob(r.jobId, '付け替え実行', ctx);
      });
      if ($('#jaUndo')) $('#jaUndo').onclick = (e) => busy(e.currentTarget, () => startUndo(jobId));
      if ($('#jaRealUndo')) $('#jaRealUndo').onclick = (e) => busy(e.currentTarget, () => startUndo(ctx.undoOf, false, jobId));
      return;
    }
    await new Promise((r) => setTimeout(r, 700));
  }
}
async function startUndo(runId, dry = true, fromRun = undefined) {
  if (!dry && !(await confirmModal('⚠️ 元に戻します', '<p>実行時の「変更後」の値のままになっている箇所だけを「変更前」に戻します。</p>', '元に戻す', true))) return;
  try {
    const { jobId } = await call(`/api/history/${encodeURIComponent(runId)}/undo`, { dryRun: dry, companyId: S.status.companyId, fromRun });
    watchJob(jobId, dry ? '元に戻す（ドライラン）' : '元に戻す', { undoOf: runId });
  } catch (e) { toast(e.message, 'err'); }
}

// ---------------- 履歴 ----------------
async function loadHistory() {
  const { runs } = await call('/api/history');
  if (!S.masters && S.status?.companyId) { try { await enterMain(); show('history'); } catch { /* 名前なしで表示 */ } }
  $('#histTable tbody').innerHTML = runs.map((r) => {
    const t = TARGETS.find((x) => x[0] === r.spec.target);
    const f = fieldOf(r.spec.target || 'item');
    const kind = (r.kind === 'undo' ? '元に戻す' : '付け替え') + (r.dry_run ? '（ドライラン）' : '');
    const sum = Object.entries(r.summary).filter(([k]) => STATUS[k]).map(([k, n]) => `${STATUS[k][0]} ${n}`).join(' / ');
    return `<tr><td>${esc(new Date(r.started_at * 1000).toLocaleString('ja-JP'))}</td><td>${kind}</td>
      <td>${esc(t?.[1] || '')}：${esc(S.masters ? nameOf(f, r.spec.from) : r.spec.from)} → ${esc(S.masters ? nameOf(f, r.spec.to) : r.spec.to)}</td>
      <td>${esc(sum)}${r.summary.halted ? ' ⛔' : ''}</td>
      <td class="row"><button class="mini ghost" data-csv="${esc(r.id)}">CSV</button>
      ${r.kind === 'apply' && !r.dry_run && r.summary.OK ? `<button class="mini ghost" data-undo="${esc(r.id)}">↩ 元に戻す</button>` : ''}</td></tr>`;
  }).join('') || '<tr><td colspan="5" class="muted center">まだ履歴はありません</td></tr>';
  $$('[data-undo]').forEach((b) => (b.onclick = () => busy(b, () => startUndo(b.dataset.undo))));
  $$('[data-csv]').forEach((b) => (b.onclick = () => busy(b, () => downloadCsv(b.dataset.csv))));
}

// ---------------- プリセット ----------------
function renderPresets() {
  const list = (S.status.presets || []).filter((p) => p.companyId === S.status.companyId);
  $('#presetSel').innerHTML = list.length
    ? `<option value="">保存した付け替えを呼び出す（${list.length}件）</option>` + list.map((p, i) => `<option value="${i}">${esc(p.name)}</option>`).join('')
    : '<option value="">まだプリセットはありません</option>';
  $('#presetSel').disabled = !list.length; $('#presetDel').disabled = !list.length;
  $('#presetHint').hidden = !!list.length;
  $('#presetHint').textContent = 'よく使う付け替えは、変更前・変更後を選んでから名前を付けて「保存」すると、次回からここで呼び出せます。';
  $('#presetSel').onchange = () => {
    const p = list[$('#presetSel').value]; if (!p) return;
    $('#target').value = p.spec.target; onTarget(); $('#tagMode').value = p.spec.tagMode;
    sessionStorage.setItem('fts.target', p.spec.target); sessionStorage.setItem('fts.tagMode', p.spec.tagMode);
    fromPick.set(p.spec.from); toPick.set(p.spec.to); $('#presetName').value = p.name; hideResults();
  };
}
$('#presetSave').onclick = (e) => busy(e.currentTarget, async () => {
  const r = await call('/api/presets', { name: $('#presetName').value, spec: currentSpec() });
  S.status.presets = r.presets; renderPresets(); toast('プリセットを保存しました');
});
$('#presetDel').onclick = async () => {
  const name = $('#presetSel').selectedOptions[0]?.textContent;
  if (!$('#presetSel').value || !(await confirmModal('プリセットを削除しますか？', `<p>${esc(name)}</p>`))) return;
  const r = await call('/api/presets', { name, delete: true }); S.status.presets = r.presets; renderPresets();
};

// ---------------- 起動 ----------------
$$('[data-view]').forEach((b) => (b.onclick = () => (b.dataset.view === 'main' ? enterMain() : show(b.dataset.view))));
(async () => {
  const p = new URLSearchParams(location.search);
  if (p.get('linked')) toast('freee と連携しました🎉');
  if (p.get('auth_error')) toast('連携に失敗しました。もう一度お試しください。', 'err');
  if (p.toString()) history.replaceState(null, '', '/');
  try {
    const s = await loadStatus();
    if (s.linked && !s.companyId) return show('settings');
    s.linked ? enterMain() : show('settings');
  } catch (e) { toast(e.message, 'err'); }
})();
