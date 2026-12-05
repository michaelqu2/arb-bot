// Pick'em entry builder (2026-12-01): a tray that's always at the bottom of the Pick'em page, a "check a line" box that
// prices anything an app shows (pregame or live), a live board, and the entries you placed. Prices refresh by themselves.
const Entry = (function () {
  const APPN = {underdog: 'Underdog single', underdog_std: 'Underdog', sleeper: 'Sleeper', pick6: 'Pick6', prizepicks: 'PrizePicks'};
  const OPENURL = {underdog: 'https://app.underdogfantasy.com/pick-em', sleeper: 'https://sleeper.com/picks', pick6: 'https://pick6.draftkings.com', prizepicks: 'https://app.prizepicks.com'};
  const PAY = {underdog: {2: 1, 3: 1, 4: 1, 5: 1, 6: 1, 7: 1, 8: 1}, underdog_std: {2: 1, 3: 1, 4: 1, 5: 1, 6: 1, 7: 1, 8: 1},   // Underdog: each pick's price (standard = x1.871), multiplied
               prizepicks: {2: 3, 3: 5, 4: 10, 5: 20, 6: 37.5}, sleeper: {2: 3.17, 3: 5.64, 4: 10.04, 5: 17.87, 6: 31.81}, pick6: {2: 3, 3: 6, 4: 10, 5: 20, 6: 40}};
  const SURE = {underdog: [2, 5]};                                  // confirmed on your own entries
  let T = {app: 'underdog_std', legs: [], stake: 10, pay: null, appPay: null, open: true, n: 2, singles: [], sStake: 10};
  const MULTIPLY = new Set(['underdog', 'underdog_std']);   // the entry pays the picks' prices multiplied ... nominally
  try { T = {...T, ...JSON.parse(localStorage.getItem('entryTray') || '{}')}; } catch (e) { /* default */ }
  const save = () => { try { localStorage.setItem('entryTray', JSON.stringify(T)); } catch (e) { /* not saved */ } };
  let GAP = null;                                                  // Underdog's payout vs the product, from your placed entries
  let PRS = [], SSEQ = 0, PR = [], PRTS = 0, SEQ = 0, CK = null, RES = [], LB = null, PL = null, LAPP = '';
  const $ = id => document.getElementById(id), esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
  const P = (x, d = 1) => x == null ? '—' : (100 * x).toFixed(d) + '%', SG = x => x == null ? '—' : (x >= 0 ? '+' : '') + (100 * x).toFixed(1) + '%', C = x => x == null ? '' : x >= 0 ? 'pos' : 'neg';
  const hl = s => s === 'over' ? 'Higher' : 'Lower', when = t => t ? new Date(1000 * t).toLocaleString([], {weekday: 'short', hour: 'numeric', minute: '2-digit'}) : '';
  const sec = a => a == null ? '' : a < 90 ? Math.round(a) + ' s' : Math.round(a / 60) + ' min';
  const id = l => `${l.key}|${l.line}|${l.side}`, post = (u, b) => fetch(u, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(b)}).then(r => r.json());
  const basePay = () => T.pay != null ? T.pay : (PAY[T.app] || {})[T.legs.length] || 0;
  const need = (app, n, mult) => { const m = (PAY[app] || PAY.underdog)[n]; return m ? Math.pow(1 / m, 1 / n) / (mult || 1) : null; };

  function has(l) { return T.legs.some(x => id(x) === id(l)); }
  // --- single picks (2026-12-04, Michael: "allow me to place single bets too"): Underdog own-price lines, each played
  // on its own at its price - stake x price if it hits. Kept beside the entry, priced the same way.
  T.singles = T.singles || [];
  function hasSingle(l) { return T.singles.some(x => id(x) === id(l)); }
  function addSingle(l) {
    const k = T.singles.findIndex(x => id(x) === id(l));
    if (k >= 0) { T.singles.splice(k, 1); PRS.splice(k, 1); }
    else { if (T.singles.length >= 12) return toast('12 singles at most'); T.singles.push({...l, app: 'underdog', stake: T.sStake || 10}); }
    T.open = true; save(); tray(); repriceSingles();
  }
  async function repriceSingles() {
    if (!T.singles.length) return;
    const seq = ++SSEQ; let r;
    try { r = await post('/api/entry/price', {legs: T.singles}); } catch (e) { return; }
    if (seq !== SSEQ || r.error) return;
    PRS = r.legs; T.singles.forEach((l, i) => { if (PRS[i] && PRS[i].p != null) l.p = PRS[i].p; }); save(); tray();
  }
  function singleRows() {
    return T.singles.map((l, i) => {
      const r = PRS[i] || {}, p = r.p != null ? r.p : l.p, price = +l.mult || 1, ev = p != null ? p * price - 1 : null;
      return `<div class="tr-leg${r.app && !r.app.same ? ' bad' : ''}"><div><b>${esc(l.player)}</b> <span class="pkside ${l.side === 'over' ? 'o' : 'u'}">${l.side === 'over' ? '▲' : '▼'} ${hl(l.side)} ${l.line}</span> ${esc(l.stat)}<div class="dim">${esc(l.game)}${l.start ? ', ' + when(l.start) : ''} · hits <b>${P(p, 0)}</b>${r.n ? ` (${r.n} book${r.n === 1 ? '' : 's'})` : r.est ? ' (nearby est.)' : r.n === 0 ? ' (estimated from nearby numbers)' : ''} · needs ${P(1 / price, 0)}</div>${r.app && !r.app.same ? `<div class="tr-up">Underdog now shows ${r.app.line}${r.app.mult != null ? ` at x${(+r.app.mult).toFixed(2)}` : ''} <button class="btn sm" data-e="supd" data-i="${i}">Update</button></div>` : ''}</div>
        <label class="dim">price x<input class="field" data-sm="${i}" type="number" step="0.01" min="1.01" value="${price.toFixed(2)}"></label><label class="dim">$<input class="field" data-ss="${i}" type="number" step="1" min="1" value="${l.stake}"></label>
        <span class="mono" title="wins $${(l.stake * price).toFixed(2)}">${ev == null ? '—' : `<span class="${C(ev)}">${SG(ev)}</span>`}<div class="dim">wins $${(l.stake * price).toFixed(2)}</div></span><button class="x" data-e="srm" data-i="${i}" aria-label="Remove">×</button></div>`;
    }).join('');
  }
  function singlesSum() {
    let st = 0, exp = 0, ok = true;
    T.singles.forEach((l, i) => { const p = (PRS[i] && PRS[i].p != null) ? PRS[i].p : l.p; st += +l.stake || 0; if (p == null) ok = false; else exp += (+l.stake || 0) * (p * (+l.mult || 1) - 1); });
    return {st, exp: ok ? exp : null};
  }
  function add(l) {
    if (has(l)) return remove(id(l));
    if (T.legs.length && T.legs[0].app !== l.app) {
      if (!confirm(`Your entry is for ${APPN[T.app]}. Start a new ${APPN[l.app]} entry with this pick?`)) return;
      T.legs = []; PR = [];
    }
    const same = T.legs.findIndex(x => x.key === l.key);          // the same player and stat: replace it
    if (same >= 0) { T.legs.splice(same, 1); PR.splice(same, 1); }
    if (T.legs.length >= 6) return toast('An entry holds 6 picks');
    T.app = l.app; T.pay = null; T.appPay = null; T.legs.push(l); T.open = true; save(); tray(); reprice();
  }
  function remove(i) { const k = T.legs.findIndex(x => id(x) === i); if (k >= 0) { T.legs.splice(k, 1); PR.splice(k, 1); T.pay = null; T.appPay = null; save(); tray(); renderTab(); if (typeof renderList === 'function') renderList(); } }
  async function reprice() {
    if (!T.legs.length) return;
    const seq = ++SEQ; let r;
    try { r = await post('/api/entry/price', {legs: T.legs}); } catch (e) { return; }
    if (seq !== SEQ || r.error) return;
    PR = r.legs; PRTS = Date.now();
    T.legs.forEach((l, i) => { if (PR[i] && PR[i].p != null) l.p = PR[i].p; if (PR[i] && PR[i].live != null) l.live = PR[i].live; });
    save(); tray();
  }
  function numbers() {
    const n = T.legs.length, ps = T.legs.map((l, i) => PR[i] && PR[i].p != null ? PR[i].p : null), mult = T.legs.reduce((a, l) => a * (+l.mult || 1), 1), product = basePay() * mult;
    // 2026-12-02: Underdog adjusts an entry's payout (3.80x -> 3.64x, 4.04x -> 3.97x seen): what the app shows wins
    const pay = T.appPay && MULTIPLY.has(T.app) ? T.appPay : product;
    const ok = n >= 2 && ps.every(x => x != null), ch = ok ? ps.reduce((a, x) => a * x, 1) : null;
    return {n, ps, mult, pay, product, ch, ev: ok && pay > 1 ? pay * ch - 1 : null};
  }
  function dist(ps) {                                   // chance of exactly k hits, k = 0..n
    let d = [1];
    for (const p of ps) { const nd = new Array(d.length + 1).fill(0); d.forEach((v, k) => { nd[k] += v * (1 - p); nd[k + 1] += v * p; }); d = nd; }
    return d;
  }
  function warns(N) {
    const w = [], games = T.legs.map(l => l.game), pls = T.legs.map(l => l.player);
    if (new Set(pls).size < pls.length) w.push('The same player is in twice; most apps don\'t allow it.');
    else if (new Set(games).size < games.length) w.push('Two picks from one game move together, so the real chance isn\'t the simple product.');
    T.legs.forEach((l, i) => {
      const r = PR[i]; if (!r) return;
      if (r.gone) w.push(`${l.player}: no book prices this any more.`);
      else if (r.p == null) w.push(`${l.player}: no ${l.live ? 'live ' : ''}book at ${l.line}${r.number != null ? `; the books are at ${r.number}` : ''}.`);
      if (r.est) w.push(`${l.player}: estimated from nearby numbers, less reliable.`);
      if (r.start && !r.live && r.start * 1000 < Date.now()) w.push(`${l.player}: the game has started.`);
    });
    if (MULTIPLY.has(T.app) && N.n >= 2 && !T.appPay) w.push(`Underdog adjusts the entry's payout${GAP ? ` (so far ${GAP.n} entr${GAP.n === 1 ? 'y' : 'ies'} paid ${Math.abs(100 * GAP.avg).toFixed(1)}% ${GAP.avg < 0 ? 'less' : 'more'} than the product)` : ''}. Type what the app shows in "Underdog shows" for the real EV.`);
    if (T.pay == null && N.n >= 2 && !(SURE[T.app] || []).includes(N.n)) w.push(`${APPN[T.app]} ${N.n}-pick payout isn't confirmed. Check it in the app and edit it here.`);
    return w;
  }
  function tray() {
    const el = $('tray'); if (!el) return;
    const N = numbers(), w = warns(N), f = document.activeElement && el.contains(document.activeElement) ? document.activeElement.id : null;
    el.classList.toggle('shut', !T.open);
    const SS = singlesSum();
    const head = `<button class="tr-head" data-e="toggle"><span><b>${APPN[T.app]} entry</b> <span class="dim">${N.n ? N.n + ' pick' + (N.n > 1 ? 's' : '') : 'empty'}${N.ch != null ? ' · hits ' + P(N.ch, 0) : ''}</span>${T.singles.length ? ` <span class="dim">· <b>${T.singles.length} single${T.singles.length > 1 ? 's' : ''}</b> $${SS.st.toFixed(0)}${SS.exp != null ? `, expected ${SS.exp >= 0 ? '+' : '−'}$${Math.abs(SS.exp).toFixed(2)}` : ''}</span>` : ''}</span><span class="tr-big ${C(N.ev)}">${N.ev == null ? (N.n === 1 ? 'add one more' : N.n ? 'pricing…' : '') : SG(N.ev) + ' EV'}</span><span class="dim">${T.open ? 'Hide' : 'Show'}</span></button>`;
    const singles = T.singles.length ? `<div class="tr-sec"><div class="tr-st"><b>Singles</b> <span class="dim">each pick on its own at its price · Underdog own-price lines</span><span class="sp"></span><button class="btn sm" data-e="sclear">Clear</button><button class="btn sm primary" data-e="splaced">I placed ${T.singles.length > 1 ? 'these' : 'it'}</button></div>${singleRows()}
      <div class="tr-sum"><span>Total <b class="mono">$${SS.st.toFixed(2)}</b></span><span>Expected <b class="mono ${C(SS.exp)}">${SS.exp == null ? '—' : (SS.exp >= 0 ? '+' : '−') + '$' + Math.abs(SS.exp).toFixed(2)}</b></span><span class="dim">chance at least one hits ${(() => { let q = 1, ok = true; T.singles.forEach((l, i) => { const p = (PRS[i] && PRS[i].p != null) ? PRS[i].p : l.p; if (p == null) ok = false; else q *= 1 - p; }); return ok ? P(1 - q, 0) : '—'; })()}</span></div></div>` : '';
    const legs = T.legs.map((l, i) => {
      const r = PR[i] || {}, nd = need(T.app, Math.max(2, N.n), l.mult), e = r.p != null && nd ? r.p / nd - 1 : null;
      return `<div class="tr-leg${r.app && !r.app.same ? ' bad' : ''}"><div><b>${esc(l.player)}</b> <span class="pkside ${l.side === 'over' ? 'o' : 'u'}">${l.side === 'over' ? '▲' : '▼'} ${hl(l.side)} ${l.line}</span> ${esc(l.stat)}${l.live ? ' <span class="tag live">live</span>' : ''}<div class="dim">${esc(l.game)}${l.start && !l.live ? ', ' + when(l.start) : ''} · ${r.p == null ? '—' : `hits ${P(r.p)} (${r.n} book${r.n === 1 ? '' : 's'}${r.est ? ', nearby est.' : ''}${r.age != null ? ', ' + sec(r.age) + ' old' : ''})`}</div>${r.app && !r.app.same ? `<div class="tr-up">${APPN[l.app]} now shows ${r.app.line}${r.app.mult != null ? ` paying x${(+r.app.mult).toFixed(2)}` : ''} <button class="btn sm" data-e="upd" data-i="${i}">Update</button></div>` : ''}</div>
        <label class="dim">pays x<input class="field" data-m="${i}" id="m${i}" type="number" step="0.01" min="0.1" value="${(+l.mult || 1).toFixed(2)}"></label><span class="mono ${C(e)}">${e == null ? '—' : SG(e)}</span><button class="x" data-e="rm" data-id="${esc(id(l))}" aria-label="Remove">×</button></div>`;
    }).join('');
    el.innerHTML = head + (T.open ? `<div class="tr-body">${singles}${T.singles.length ? '<div class="tr-st"><b>Entry</b></div>' : ''}${legs || `<p class="dim">Press <b>+ Entry</b> on any pick, or let it build one: ${['underdog_std', 'sleeper', 'pick6'].map(a => `<button class="btn sm" data-e="app" data-a="${a}">${T.app === a ? '● ' : ''}${APPN[a]}</button>`).join(' ')}</p>`}
      ${N.n ? `<div class="tr-sum">${MULTIPLY.has(T.app) ? `<span class="dim">picks multiplied = ${N.product.toFixed(2)}x</span><label>Underdog shows <input class="field" id="tApp" type="number" step="0.01" min="1" placeholder="${N.product.toFixed(2)}" value="${T.appPay || ''}">x</label>${T.appPay ? `<span class="dim">${SG(T.appPay / N.product - 1)} vs the product</span>` : ''}` : `<label>Pays <input class="field" id="tPay" type="number" step="0.1" min="1" value="${basePay() || ''}">x</label>${Math.abs(N.mult - 1) > .004 ? `<span class="dim">x ${N.mult.toFixed(2)} for the picks = ${N.pay.toFixed(2)}x</span>` : ''}`}
        <label>Amount $<input class="field" id="tStake" type="number" step="1" min="1" value="${T.stake}"></label><span>Wins <b class="mono">$${(T.stake * N.pay).toFixed(2)}</b></span><span>All ${N.n} hit <b class="mono">${P(N.ch)}</b>${N.pay > 1 ? ` <span class="dim">needs ${P(1 / N.pay)}</span>` : ''}</span>${N.ch != null && N.n >= 2 ? `<span class="dim" title="Chance of exactly that many picks hitting (picks from different games)">${dist(N.ps).map((v, k) => `${k} hit ${P(v, 0)}`).reverse().join(' · ')}</span>` : ''}</div>` : ''}
      ${w.length ? `<ul class="tr-warn">${w.map(x => `<li>${esc(x)}</li>`).join('')}</ul>` : ''}
      <div class="tr-act"><button class="btn sm" data-e="auto">Fill with the best picks</button><span class="seg">${[2, 3, 4, 5].map(k => `<button data-e="n" data-n="${k}" class="${T.n === k ? 'on' : ''}">${k}</button>`).join('')}</span><span class="sp"></span>
        ${N.n ? `<button class="btn sm" data-e="clear">Clear</button><button class="btn sm" data-e="copy">Copy</button><a class="btn sm" href="${OPENURL[T.app]}" target="_blank" rel="noopener">Open ${APPN[T.app]} ↗</a><button class="btn sm primary" data-e="placed" ${N.n < 2 ? 'disabled' : ''}>I placed it</button>` : ''}</div></div>` : '');
    if (f && $(f)) { $(f).focus(); }
    document.body.style.paddingBottom = el.offsetHeight + 20 + 'px';
  }

  // --- check a line ---------------------------------------------------------------------
  function checkTab() {
    const el = $('pkCheck'); if (!el || el.dataset.ready) return;
    el.dataset.ready = 1;
    el.innerHTML = `<h3>Check a line</h3><p class="dim">For anything you see in an app, including live lines. Type the player, pick the stat, then match the number and payout in the app.</p>
      <input class="field big" id="ckQ" placeholder="Player, e.g. maxey points" autocomplete="off"><div id="ckRes"></div><div id="ckBox"></div>`;
    let t; $('ckQ').oninput = e => { clearTimeout(t); t = setTimeout(() => search(e.target.value), 220); };
  }
  async function search(q) {
    if (q.trim().length < 3) { $('ckRes').innerHTML = ''; return; }
    let j; try { j = await (await fetch('/api/entry/lookup?q=' + encodeURIComponent(q))).json(); } catch (e) { return; }
    RES = j.props || [];
    $('ckRes').innerHTML = RES.length ? RES.map((p, i) => `<button class="ck-row" data-e="pick" data-i="${i}"><b>${esc(p.player)}</b> ${esc(p.stat)}${p.period ? ' ' + esc(p.period) : ''} <span class="mono">${p.line ?? ''}</span>${p.live ? ' <span class="tag live">live</span>' : ''}<span class="dim">${esc(p.game)}${p.live ? '' : ', ' + when(p.start)} · ${p.books} book${p.books === 1 ? '' : 's'}</span></button>`).join('') : '<p class="dim">No sportsbook prices match. Check the spelling, or the books may not list this player.</p>';
  }
  function openCheck(p) {
    const app = T.legs.length ? T.app : (CK && CK.app) || T.app, line = p.apps[app] ?? p.line ?? 0.5;
    CK = {key: p.key, player: p.player, stat: p.stat + (p.period ? ' ' + p.period : ''), game: p.game, live: p.live, start: p.start, app, line, mult: {over: 1, under: 1}, own: {}, r: null, apps: p.apps};
    $('ckRes').innerHTML = ''; ckDraw(); ckPrice();
    $('ckBox').scrollIntoView({behavior: 'smooth', block: 'nearest'});
  }
  async function ckPrice() {
    if (!CK) return;
    const c = CK; let r;
    try { r = await post('/api/entry/price', {legs: ['over', 'under'].map(s => ({key: c.key, line: c.line, side: s, app: c.app, mult: c.mult[s], live: c.live}))}); } catch (e) { return; }
    if (c !== CK || r.error) return;
    CK.r = r.legs;
    ['over', 'under'].forEach((s, i) => {                   // the app's own payout for this line, unless you typed one
      const a = r.legs[i].app;
      if (a && a.mult != null && a.line === CK.line && !CK.own[s]) CK.mult[s] = +(+a.mult).toFixed(2);
    });
    ckDraw(true);
  }
  function ckDraw(keep) {
    const el = $('ckBox'); if (!el) return;
    if (!CK) { el.innerHTML = ''; return; }
    const c = CK, r = c.r && c.r[0], foc = keep && document.activeElement && el.contains(document.activeElement) ? document.activeElement.id : null;
    const n = Math.max(2, T.app === c.app ? T.legs.length + (T.legs.some(l => l.key === c.key) ? 0 : 1) : 2);
    const side = s => {
      const v = c.r && c.r[s === 'over' ? 0 : 1], nd = need(c.app, n, c.mult[s]), e = v && v.p != null && nd ? v.p / nd - 1 : null, l = leg(s);
      return `<div class="ck-side ${e != null && e > 0 ? 'good' : ''}"><div class="pkside ${s === 'over' ? 'o' : 'u'}">${s === 'over' ? '▲' : '▼'} ${hl(s)} ${c.line}</div><div class="ck-p">${v && v.p != null ? P(v.p) : '—'}</div><div class="dim">needs ${P(nd)} ${n > 2 ? `(${n} picks)` : ''}</div><div class="mono ${C(e)}">${e == null ? '' : SG(e) + ' edge'}</div>
        <label class="dim">pick pays x<input class="field" id="ckm_${s}" data-cm="${s}" type="number" step="0.01" min="0.1" value="${c.mult[s]}"></label><button class="btn sm ${has(l) ? 'on' : ''}" data-e="ckadd" data-s="${s}">${has(l) ? '✓ Entry' : '+ Entry'}</button>${c.app === 'underdog' ? `<button class="btn sm ${hasSingle(l) ? 'on' : ''}" data-e="ckone" data-s="${s}">${hasSingle(l) ? '✓ Single' : '+ Single'}</button>` : ''}</div>`;
    };
    const bk = r ? r.books.slice(0, 14).map(b => `<tr class="${b.at ? '' : 'off'}"><td>${esc(b.name)}${b.sharp ? ' <span class="tag">sharp</span>' : ''}</td><td class="r mono">${b.line}</td><td class="r mono">${P(b.p)}</td><td class="r mono">${P(1 - b.p)}</td><td class="r dim">${sec(b.age)}</td></tr>`).join('') : '';
    const msg = !r ? 'Reading the books…' : r.gone ? 'No book prices this right now.' : r.p == null ? `No ${c.live ? 'live ' : ''}book is at ${c.line}.${r.number != null ? ` The books' number is <b>${r.number}</b>${r.number !== c.line ? `, so ${r.number > c.line ? 'Higher' : 'Lower'} is the easier side, but there's no exact chance.` : '.'}` : ''}` : r.est ? 'No book at this exact number; estimated from nearby numbers, so treat it carefully.' : `${r.n} book${r.n === 1 ? '' : 's'} at this number${r.n_sharp ? `, ${r.n_sharp} sharp` : ''}${r.spread != null ? `, within ${(100 * r.spread).toFixed(1)} points` : ''}${r.age != null ? `, newest ${sec(r.age)} old` : ''}.${r.n === 1 ? ' One book only, so don\'t lean on it.' : ''}${c.live && r.age > 30 ? ' Live prices over 30 seconds old can be wrong.' : ''}`;
    el.innerHTML = `<div class="ck"><div class="ck-top"><div><b>${esc(c.player)}</b> ${esc(c.stat)}${c.live ? ' <span class="tag live">live</span>' : ''}<div class="dim">${esc(c.game)}</div></div><span class="seg">${Object.keys(APPN).map(a => `<button data-e="ckapp" data-a="${a}" class="${c.app === a ? 'on' : ''}">${APPN[a]}</button>`).join('')}</span><button class="x" data-e="ckclose" aria-label="Close">×</button></div>
      <div class="ck-line"><span>Line in the app</span><button class="btn sm" data-e="ckstep" data-d="-1">−</button><input class="field" id="ckLine" type="number" step="0.5" value="${c.line}"><button class="btn sm" data-e="ckstep" data-d="1">+</button>${c.apps[c.app] != null ? `<button class="btn sm" data-e="ckset" data-v="${c.apps[c.app]}">${APPN[c.app]} ${c.apps[c.app]}</button>` : ''}${r && r.number != null && r.number !== c.line ? `<button class="btn sm" data-e="ckset" data-v="${r.number}">Books ${r.number}</button>` : ''}</div>
      <div class="ck-sides">${side('over')}${side('under')}</div><p class="dim">${msg}</p>${bk ? `<table class="ck-b"><thead><tr><th>Book</th><th class="r">Number</th><th class="r">Higher</th><th class="r">Lower</th><th class="r">Age</th></tr></thead><tbody>${bk}</tbody></table>` : ''}</div>`;
    if (foc && $(foc)) $(foc).focus();
  }
  const leg = s => ({key: CK.key, app: CK.app, player: CK.player, stat: CK.stat, game: CK.game, live: CK.live, start: CK.start, line: CK.line, side: s, mult: CK.mult[s], p: CK.r && CK.r[s === 'over' ? 0 : 1] && CK.r[s === 'over' ? 0 : 1].p});

  // --- live board ------------------------------------------------------------------------
  async function loadLive() {
    let j; try { j = await (await fetch('/api/entry/live')).json(); } catch (e) { return; }
    if (j.error) return; LB = j; liveTab();
  }
  function liveTab() {
    const el = $('pkLiveTab'); if (!el || !LB) return;
    const R = LB.rows.filter(r => !LAPP || r.app === LAPP), apps = [...new Set(LB.rows.map(r => r.app))];
    const S6 = LB.pick6, lr = r => ({...r, mult: r.app === 'pick6' ? (r.mult || 1) : 1});
    el.innerHTML = `<h3>Live lines</h3><p class="dim">Lines for games in progress, against the live books at exactly the same number (prices under 60 s old, never estimated), refreshed every few seconds.
      <b>DraftKings Pick6</b>: real payouts from its own board, each line's player stat so far shown as "has". Other apps: the feed has no payout, so only near-even lines with 2+ books, at a standard payout.
      <b>Underdog's in-game lines aren't in any public feed:</b> use Check a line for those. A pick backed by 1 book is a lead, not proof.</p>
      ${S6 && S6.recorded ? `<p class="dim">Pick6 live test so far: ${S6.recorded} picks recorded at 0%+${S6.still_30s != null ? `, still offered 30 s later ${P(S6.still_30s)}` : ''}${S6.edge_30s != null ? `, edge 30 s later ${SG(S6.edge_30s)} (${SG(S6.edge_at_bet)} at first)` : ''}${S6.graded ? `, graded ${S6.graded}: won ${S6.won} vs ${S6.expected_wins} expected` : ''}.</p>` : ''}
      ${LB.games.length ? `<p class="dim">${LB.games.length} live game${LB.games.length > 1 ? 's' : ''}, ${LB.props} priced props.</p>` : '<p><b>No games in progress with player props right now.</b></p>'}
      ${apps.length > 1 ? `<span class="seg">${['', ...apps].map(a => `<button data-e="lapp" data-a="${a}" class="${LAPP === a ? 'on' : ''}">${a ? APPN[a] : 'All apps'}</button>`).join('')}</span>` : ''}
      ${R.length ? `<div class="tbl"><table><thead><tr><th class="nosort">Edge</th><th class="nosort">Pick</th><th class="nosort">App</th><th class="nosort r">Books say</th><th class="nosort r">Books</th><th class="nosort r">Book age</th><th class="nosort"></th></tr></thead><tbody>${R.slice(0, 80).map(r => { const l = lr(r), i = LB.rows.indexOf(r); return `<tr><td class="mono ${C(r.edge)}">${SG(r.edge)}</td><td><b>${esc(r.player)}</b> <span class="pkside ${r.side === 'over' ? 'o' : 'u'}">${hl(r.side)} ${r.line}</span> ${esc(r.stat)}${r.period ? ' ' + esc(r.period) : ''}${r.now_stat != null ? ` <span class="dim">has ${r.now_stat}</span>` : ''}<div class="dim">${esc(r.game)}</div></td><td>${esc(r.app_name)}<div class="dim">${r.app === 'pick6' && Math.abs((r.mult || 1) - 1) > .004 ? `pays x${(+r.mult).toFixed(2)} · ` : ''}set ${sec(r.app_age)} ago</div></td><td class="r mono">${P(r.p)}</td><td class="r mono${r.n < 2 ? ' neg' : ''}">${r.n}</td><td class="r mono">${sec(r.age)}</td><td><button class="btn sm ${has(l) ? 'on' : ''}" data-e="ladd" data-i="${i}">${has(l) ? '✓' : '+ Add'}</button></td></tr>`; }).join('')}</tbody></table></div>` : ''}`;
  }
  // --- placed ----------------------------------------------------------------------------
  async function loadPlaced() { try { PL = await (await fetch('/api/entry/placed')).json(); } catch (e) { return; } GAP = PL.ud_gap || null; placedTab(); tray(); }
  function placedTab() {
    const el = $('pkPlaced'); if (!el || !PL) return;
    const d = PL.returned - PL.staked;
    el.innerHTML = `<h3>Entries and singles you placed</h3><p class="dim">Saved with "I placed it". Each pick is graded from the box score, and the chance at the start shows whether the price held up.</p>
      ${PL.done ? `<p><b>${PL.won}-${PL.done - PL.won}</b>, <span class="${C(d)}">${d >= 0 ? '+' : '-'}$${Math.abs(d).toFixed(2)}</span> on $${PL.staked.toFixed(0)}</p>` : ''}
      ${PL.entries.length ? PL.entries.map(e => `<div class="pl"><div><b>${e.legs.length === 1 ? 'Underdog single' : (APPN[e.app] || e.app)}</b> $${e.stake.toFixed(2)} at ${e.payout.toFixed(2)}x${e.live ? ' <span class="tag live">live</span>' : ''} <span class="dim">${new Date(1000 * e.ts).toLocaleString([], {month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'})}</span> <span class="${e.result === 'won' ? 'pos' : e.result === 'lost' ? 'neg' : 'dim'}">${e.result === 'won' ? 'Won $' + e.won.toFixed(2) : e.result === 'lost' ? 'Lost' : e.result === 'check' ? 'A pick pushed, check the app' : 'Open'}</span><button class="x" data-e="pdel" data-id="${e.id}" aria-label="Delete">×</button></div>
        <div class="dim">EV when placed ${e.chance ? SG(e.payout * e.chance - 1) : '—'}${e.close_chance ? `, at the start ${SG(e.payout * e.close_chance - 1)}` : ''}</div><ul>${e.legs.map(l => `<li>${esc(l.player)} ${hl(l.side)} ${l.line} ${esc(l.stat)} <span class="dim">${P(l.p)}${l.close_p ? ' → ' + P(l.close_p) : ''}</span> ${l.result ? `<b class="${l.result === 'win' ? 'pos' : l.result === 'loss' ? 'neg' : ''}">${l.result} (${l.actual})</b>` : ''}</li>`).join('')}</ul></div>`).join('') : '<p class="dim">None yet.</p>'}`;
  }

  function renderTab() {
    const v = typeof S !== 'undefined' ? S.pkTab : 'picks';
    for (const [k, i] of [['live', 'pkLiveTab'], ['check', 'pkCheck'], ['placed', 'pkPlaced']]) $(i).hidden = v !== k;
    if (v === 'check') { checkTab(); ckDraw(true); }
    if (v === 'live') { liveTab(); loadLive(); }
    if (v === 'placed') loadPlaced();
  }
  async function auto(n) {
    const j = await (await fetch(`/api/entry/auto?app=${T.app}&n=${n}`)).json();
    if (j.error) return toast(j.error);
    if (!j.legs.length) return toast(`No +EV ${APPN[T.app]} picks right now`);
    if (T.legs.length && !confirm('Replace the picks in your entry?')) return;
    T.legs = j.legs; T.pay = null; PR = []; T.n = n; save(); tray(); reprice();
    if (j.found < n) toast(`Only ${j.found} +EV pick${j.found > 1 ? 's' : ''} from different games right now`);
  }
  document.addEventListener('click', async ev => {
    const b = ev.target.closest('[data-e]'); if (!b) return;
    ev.stopPropagation();
    const d = b.dataset;
    switch (d.e) {
      case 'toggle': T.open = !T.open; save(); tray(); break;
      case 'srm': T.singles.splice(+d.i, 1); PRS.splice(+d.i, 1); save(); tray(); if (typeof renderList === 'function') renderList(); break;
      case 'sclear': T.singles = []; PRS = []; save(); tray(); if (typeof renderList === 'function') renderList(); break;
      case 'supd': { const a = PRS[+d.i] && PRS[+d.i].app; if (a) { T.singles[+d.i].line = a.line; if (a.mult != null) T.singles[+d.i].mult = a.mult; save(); tray(); repriceSingles(); } break; }
      case 'splaced': {
        let bad = 0;
        for (const [i, l] of T.singles.entries()) {
          const r = await post('/api/entry/placed', {app: 'underdog', stake: +l.stake, payout: +l.mult, product: +l.mult, legs: [{...l, p: PRS[i] && PRS[i].p != null ? PRS[i].p : l.p}]});
          if (r.error) { bad++; toast(r.error); }
        }
        if (!bad) { T.singles = []; PRS = []; save(); tray(); toast('Saved. They\'re under Placed'); loadPlaced(); if (typeof renderList === 'function') renderList(); }
        break;
      }
      case 'ckone': { const l = leg(d.s); addSingle({...l, app: 'underdog'}); ckDraw(); break; }
      case 'rm': remove(d.id); break;
      case 'upd': { const a = PR[+d.i] && PR[+d.i].app; if (a) { T.legs[+d.i].line = a.line; if (a.mult != null) T.legs[+d.i].mult = a.mult; save(); tray(); reprice(); } break; }
      case 'app': T.app = d.a; T.legs = []; save(); tray(); break;
      case 'n': T.n = +d.n; save(); auto(T.n); break;
      case 'auto': auto(T.n); break;
      case 'clear': T.legs = []; PR = []; T.pay = null; T.appPay = null; save(); tray(); if (typeof renderList === 'function') renderList(); break;
      case 'copy': copyText(T.legs.map(l => `${l.player} ${hl(l.side)} ${l.line} ${l.stat}`).join('\n'), 'Picks copied'); break;
      case 'placed': {
        const N = numbers(), r = await post('/api/entry/placed', {app: T.app, stake: T.stake, payout: N.pay, product: N.product, legs: T.legs.map((l, i) => ({...l, p: PR[i] && PR[i].p}))});
        if (r.error) return toast(r.error);
        T.legs = []; PR = []; T.pay = null; T.appPay = null; save(); tray(); toast('Saved. It\'s under Placed'); loadPlaced(); if (typeof renderList === 'function') renderList(); break;
      }
      case 'pick': openCheck(RES[+d.i]); break;
      case 'ckapp': CK.app = d.a; CK.own = {}; CK.mult = {over: 1, under: 1}; if (CK.apps[d.a] != null) CK.line = CK.apps[d.a]; ckDraw(); ckPrice(); break;
      case 'ckclose': CK = null; ckDraw(); break;
      case 'ckstep': CK.line = Math.max(0.5, +(CK.line + +d.d).toFixed(1)); ckDraw(); ckPrice(); break;
      case 'ckset': CK.line = +d.v; ckDraw(); ckPrice(); break;
      case 'ckadd': add(leg(d.s)); ckDraw(); break;
      case 'lapp': LAPP = d.a; liveTab(); break;
      case 'ladd': { const r = LB.rows[+d.i]; if (r) add({...r, mult: r.app === 'pick6' ? (r.mult || 1) : 1}); liveTab(); break; }
      case 'pdel': if (confirm('Remove this entry from the list?')) { await post('/api/entry/delete', {id: +d.id}); loadPlaced(); } break;
      case 'use': { const e = (window.READY || {entries: []}).entries[+d.i]; if (e && (!T.legs.length || confirm('Replace the picks in your entry?'))) { T.app = e.app; T.legs = e.picks.map(p => ({key: `${p.event_id}|${p.odd_id}`, app: e.app, player: p.player, stat: p.stat, game: p.game, line: p.line, side: p.side, mult: p.mult, live: false, start: p.start, p: p.p})); T.pay = null; PR = []; T.open = true; save(); tray(); reprice(); } break; }
    }
  }, true);
  document.addEventListener('input', ev => {
    const t = ev.target;
    if (t.id === 'tPay') { T.pay = +t.value || null; save(); sum(); }
    else if (t.id === 'tApp') { T.appPay = +t.value > 1 ? +t.value : null; save(); sum(); }
    else if (t.id === 'tStake') { T.stake = +t.value || 0; save(); sum(); }
    else if (t.dataset && t.dataset.sm != null) { T.singles[+t.dataset.sm].mult = +t.value || 1; save(); sum(); }
    else if (t.dataset && t.dataset.ss != null) { T.singles[+t.dataset.ss].stake = +t.value || 0; T.sStake = +t.value || T.sStake; save(); sum(); }
    else if (t.dataset && t.dataset.m != null) { T.legs[+t.dataset.m].mult = +t.value || 1; save(); sum(); }
    else if (t.id === 'ckLine') { const v = +t.value; if (v > 0) { CK.line = v; clearTimeout(ckT); ckT = setTimeout(ckPrice, 350); } }
    else if (t.dataset && t.dataset.cm) { CK.own[t.dataset.cm] = true; CK.mult[t.dataset.cm] = +t.value || 1; clearTimeout(ckT); ckT = setTimeout(() => ckDraw(true), 500); }
  });
  let ckT, sumT;
  const sum = () => { clearTimeout(sumT); sumT = setTimeout(tray, 600); };
  function start() {
    tray(); reprice(); renderTab(); loadPlaced();
    repriceSingles();
    setInterval(() => { if (!document.hidden) { reprice(); repriceSingles(); } }, 6000);
    setInterval(() => { if (document.hidden || typeof S === 'undefined') return; if (S.pkTab === 'live') loadLive(); if (S.pkTab === 'check' && CK) ckPrice(); }, 5000);
  }
  const hit = () => numbers().ch;
  const placedSum = () => PL ? {done: PL.done, won: PL.won, staked: PL.staked, net: PL.returned - PL.staked} : null;
  return {start, renderTab, add, has, addSingle, hasSingle, hit, placedSum, get singles() { return T.singles; }, get legs() { return T.legs; }, get app() { return T.app; }, ev: () => numbers().ev, rowLeg: x => ({key: `${x.event_id}|${x.odd_id}`, app: x.book, player: x.player, stat: x.stat + (x.period ? ' ' + x.period : ''), game: x.event, live: x.live, start: x.start_ts, line: x.line, side: x.side, mult: x.mult, p: x.p})};
})();
