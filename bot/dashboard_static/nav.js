// One navigation for every page (2026-12-01): three groups, the same order everywhere.
(function () {
  const G = [
    ['Find bets', [['/screener', '+EV', 'topEv'], ['/pickem', "Pick'em", 'topPk'], ['/arbs', 'Arbs', 'topArb'], ['/game', 'Game'], ['/predicts', 'FanDuel / DK Predictions']]],
    ['Test', [['/pickem/alerts', 'Real-money alerts'], ['/pickem/results', "Pick'em results"], ['/questions', 'Open questions'], ['/sim', 'Simulation'], ['/moves', 'Book moves'], ['/sim/archive', 'Past runs']]],
    ['Track', [['/', 'My bets'], ['/status', 'Feed status']]],
  ];
  const here = location.pathname.replace(/\.html$/, '').replace(/^\/index$/, '/').replace(/^\/sim\/run$/, '/sim/archive');
  const st = document.createElement('style');
  st.textContent = `.topnav { align-items: flex-end; }
  .pages#nav { gap: 18px; padding: 0; border: 0; background: none; border-radius: 0; overflow-x: auto; flex-wrap: nowrap; }
  #nav .ng { display: flex; flex-direction: column; gap: 4px; flex: none; }
  #nav .ng > span { font: 500 10px var(--mono, monospace); letter-spacing: .1em; text-transform: uppercase; color: var(--muted-2, var(--muted)); padding-left: 12px; }
  #nav .ng > div { display: flex; gap: 2px; padding: 3px; border: 1px solid var(--border); border-radius: 999px; background: var(--panel); }
  #nav .ng a { text-decoration: none; color: var(--muted); padding: 6px 12px; border-radius: 999px; font-weight: 500; font-size: 13px; white-space: nowrap; }
  #nav .ng a:hover { color: var(--text); }
  #nav .ng a.on { color: var(--bg); background: var(--text); }
  #nav .cnt { font-family: var(--mono, monospace); font-size: 11px; opacity: .7; margin-left: 4px; }`;
  document.head.appendChild(st);
  document.getElementById('nav').innerHTML = G.map(([t, L]) => `<div class="ng"><span>${t}</span><div>${L.map(([u, n, id]) =>
    `<a href="${u}"${here === u ? ' class="on" aria-current="page"' : ''}>${n}${id ? `<span class="cnt" id="${id}"></span>` : ''}</a>`).join('')}</div></div>`).join('');
})();
