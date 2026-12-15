// The server page's script (dashboard.html). A file of its own, not inline:
// the panel's Content-Security-Policy allows scripts from /static only.
// Template values reach it through data- attributes.

function showTab(name) {
  document.querySelectorAll('[id^="panel-"]').forEach(p => p.style.display = 'none');
  document.querySelectorAll('.tab-btn').forEach(b => {
    b.classList.remove('bg-surface', 'text-white', 'border', 'border-border', 'border-b-0', '-mb-px');
    b.classList.add('text-muted');
  });
  const panel = document.getElementById('panel-' + name);
  if (panel) panel.style.display = '';
  const btn = document.getElementById('tab-' + name);
  if (btn) {
    btn.classList.remove('text-muted');
    btn.classList.add('bg-surface', 'text-white', 'border', 'border-border', 'border-b-0', '-mb-px');
  }
}

// Feed colour: the text field takes what the /feeds Edit modal takes (a name,
// "R, G, B" or hex); the swatch previews it and picking a swatch fills it in.
// The server validates with the bot's own parser, so this is preview only.
const COLOR_NAMES = JSON.parse(document.getElementById('color-names').dataset.names || '{}');
function parseColor(text) {
  const s = (text || '').trim();
  if (!s) return null;
  const named = COLOR_NAMES[s.toLowerCase()];
  if (named) return named;
  let m = s.match(/^#?([0-9a-fA-F]{6})$/);
  if (m) return '#' + m[1].toUpperCase();
  m = s.split(',').map(p => p.trim());
  if (m.length === 3 && m.every(p => /^\d{1,3}$/.test(p) && +p <= 255)) {
    return '#' + m.map(p => (+p).toString(16).padStart(2, '0')).join('').toUpperCase();
  }
  return null;
}
document.querySelectorAll('.color-swatch').forEach(swatch => {
  const text = document.getElementById(swatch.dataset.colorText);
  if (!text) return;
  swatch.addEventListener('input', () => { text.value = swatch.value.slice(1).toUpperCase(); text.style.borderColor = ''; });
  text.addEventListener('input', () => {
    const hex = parseColor(text.value);
    if (hex) swatch.value = hex.toLowerCase();
    text.style.borderColor = (hex || !text.value.trim()) ? '' : 'var(--color-bad, #d03b3b)';
  });
});

// Log card filters: All / Problems (warnings, errors) / Changes (admin actions)
document.querySelectorAll('.log-filter').forEach(btn => {
  btn.addEventListener('click', () => {
    const want = btn.dataset.filter;
    let shown = 0;
    document.querySelectorAll('.log-entry').forEach(el => {
      const show = want === 'all' || el.dataset.group === want;
      el.hidden = !show;
      if (show) shown++;
    });
    const empty = document.getElementById('log-empty');
    if (empty) empty.hidden = shown > 0;
    document.querySelectorAll('.log-filter').forEach(b => {
      const on = b === btn;
      b.classList.toggle('bg-surface-2', on);
      b.classList.toggle('text-white', on);
      b.classList.toggle('text-muted', !on);
    });
  });
});

// RSS feed URL validation
let _validateTimer = null;
document.querySelectorAll('input[name="feed_url"]').forEach(input => {
  const status = document.createElement('span');
  status.className = 'text-xs ml-2';
  input.parentNode.appendChild(status);

  input.addEventListener('input', function() {
    clearTimeout(_validateTimer);
    status.textContent = '';
    const url = this.value.trim();
    if (!url || !url.startsWith('http')) return;
    _validateTimer = setTimeout(async () => {
      status.textContent = '⏳ Checking...';
      status.className = 'text-xs ml-2';
      status.style.color = 'var(--color-warn-fill, #fab219)';
      try {
        const resp = await fetch('/api/validate/feed-url', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({url}),
        });
        const data = await resp.json();
        if (data.valid) {
          status.textContent = data.is_feed ? '✅ Valid feed' : '✅ Reachable';
          status.style.color = 'var(--color-ok, #0ca30c)';
        } else {
          status.textContent = '❌ ' + (data.error || 'HTTP ' + data.status);
          status.style.color = 'var(--color-bad, #d03b3b)';
        }
      } catch {
        status.textContent = '⚠️ Check failed';
        status.style.color = 'var(--color-warn-fill, #fab219)';
      }
    }, 600);
  });
});

// Tab buttons (data-tab) and forms that ask first (data-confirm).
document.querySelectorAll('[data-tab]').forEach(btn => {
  btn.addEventListener('click', () => showTab(btn.dataset.tab));
});
document.querySelectorAll('form[data-confirm]').forEach(form => {
  form.addEventListener('submit', event => {
    if (!confirm(form.dataset.confirm)) event.preventDefault();
  });
});

// The feed list scrolls inside its card. Opening a feed near its bottom edge
// would leave the form out of sight, so bring the opened feed into view. Its
// position is kept when the page comes back to itself: a reload, Back, or a
// form (Save, Disable, ...); coming from another page starts at the top.
const feedList = document.getElementById('feed-list');
if (feedList) {
  feedList.querySelectorAll('details').forEach(feed => {
    feed.addEventListener('toggle', () => {
      if (feed.open) feed.scrollIntoView({block: 'nearest'});
    });
  });
  const key = 'feed-list:' + location.pathname;
  addEventListener('pagehide', () => sessionStorage.setItem(key, feedList.scrollTop));
  const entry = performance.getEntriesByType('navigation')[0];
  const fromItself = document.referrer.split(/[?#]/)[0] === location.origin + location.pathname;
  if ((entry && entry.type !== 'navigate') || fromItself) {
    feedList.scrollTop = Number(sessionStorage.getItem(key)) || 0;
  }
}
