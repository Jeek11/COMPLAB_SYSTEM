// static/js/dashboard.js
// Auto-refreshes each PC's status pill on the PC Status page without a full
// page reload. The server already keeps pinging PCs in the background (see
// labs/network.py + labs/apps.py); this just polls the JSON snapshot of
// that data and updates the DOM to match, every 10 seconds.

// The same badges as templates/labs/partials/pc_power_badges.html (the
// initial page render), so a refresh never adds or drops a badge:
// connectivity / session from the automatic status, plus "Has issue" while
// an unresolved issue is reported on the PC or its assigned equipment
// (pc.has_issue from pc_status_api). Nothing here changes any status.
function pill(cls, text, title) {
  const span = document.createElement('span');
  span.className = `ld-pill ${cls}`;
  span.textContent = text;
  if (title) span.title = title;
  return span;
}

function renderBadges(holder, pc) {
  // Line 1: the main state only (labs/pc_monitor.py order):
  // Offline > Blocked (maintenance / issue) > In Use > Available.
  let main;
  if (pc.status === 'offline') main = pill('offline', 'Offline');
  else if (pc.availability === 'maintenance') main = pill('maintenance', 'Blocked', 'Blocked (maintenance)');
  else if (pc.availability === 'issue') main = pill('issue', 'Blocked', 'Blocked (issue)');
  else if (pc.status === 'in_use') main = pill('in_use', 'In Use');
  else main = pill('online', 'Available');
  holder.replaceChildren(main);

  // Line 2: flags by severity — missing / unavailable required component
  // (links to the PC's Linked equipment modal) > Has issue > Maintenance.
  const flagsBox = holder.parentElement && holder.parentElement.querySelector('[data-role="pc-flags"]');
  if (!flagsBox) return;
  const flags = [];
  (pc.restrictions || []).forEach((r) => {
    const link = document.createElement('a');
    link.className = 'ld-ind eq-restrict js-modal-link';
    link.href = pc.equipment_url;
    link.textContent = r.label.replace('required ', '');
    link.title = `${r.label}. ${r.title} Click to view ${pc.pc_id}'s linked equipment.`;
    flags.push(link);
  });
  if (pc.has_issue) {
    flags.push(indicator('eq-issue', 'Has issue' + (pc.issue_count > 1 ? ` · ${pc.issue_count}` : ''), pc.issue_title));
  }
  if (pc.has_maintenance) {
    flags.push(indicator('eq-maint', 'Maintenance' + (pc.maintenance_count > 1 ? ` · ${pc.maintenance_count}` : ''),
      pc.maintenance_title));
  }
  flagsBox.replaceChildren(...flags);
  flagsBox.hidden = !flags.length;
  fitFlags(flagsBox);
}

// Keep the flags on ONE row: when they don't fit the column, show the first
// 2 (or 1, if 2 + "+N" still don't fit) and a "+N" chip whose tooltip lists
// the rest.
function fitFlags(box) {
  box.querySelectorAll('.eq-more').forEach((m) => m.remove());
  const flags = Array.from(box.children);
  flags.forEach((f) => { f.hidden = false; });
  if (flags.length <= 1 || box.scrollWidth <= box.clientWidth + 1) return;
  for (let keep = Math.min(2, flags.length - 1); keep >= 1; keep -= 1) {
    box.querySelectorAll('.eq-more').forEach((m) => m.remove());
    const rest = flags.slice(keep);
    flags.forEach((f, i) => { f.hidden = i >= keep; });
    const more = indicator('eq-more', `+${rest.length}`,
      rest.map((f) => (f.title ? `${f.textContent}: ${f.title}` : f.textContent)).join('\n'));
    more.setAttribute('aria-label', `${rest.length} more: ` + rest.map((f) => f.textContent).join(', '));
    box.appendChild(more);
    if (box.scrollWidth <= box.clientWidth + 1) return;
  }
}

function fitAllFlags() {
  document.querySelectorAll('[data-role="pc-flags"]:not([hidden])').forEach(fitFlags);
}
if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', fitAllFlags);
else fitAllFlags();
let fitFlagsTimer;
window.addEventListener('resize', () => { clearTimeout(fitFlagsTimer); fitFlagsTimer = setTimeout(fitAllFlags, 120); });

// Outlined equipment / workstation indicator chip (see pc_power_badges.html).
function indicator(cls, text, title) {
  const span = document.createElement('span');
  span.className = `ld-ind ${cls}`;
  span.textContent = text;
  if (title) span.title = title;
  return span;
}

// Force Release is offered only while the server reports a confirmed stuck
// session; the action re-validates everything when it is submitted.
function syncForceRelease(row, pc) {
  const action = row.querySelector('[data-role="force-release"]');
  if (action) action.hidden = !pc.stuck;
}

function formatUser(pc) {
  const first = pc.current_user__first_name || '';
  const last = pc.current_user__last_name || '';
  const fullName = `${first} ${last}`.trim();
  const registeredName = fullName || pc.current_user__id_number || null;
  // A PC checked in via Manual Unlock has no registered account at all —
  // current_user__* is blank — so fall back to the typed guest name.
  // Without this, the guest's name gets wiped out by the very next poll.
  if (registeredName) return registeredName;
  return pc.current_guest_name ? `${pc.current_guest_name} (Guest)` : null;
}

async function refreshPcStatuses() {
  let data;
  try {
    // same ?lab= as the page, so the cards follow its filter
    const lab = new URLSearchParams(window.location.search).get('lab') || '';
    const res = await fetch('/labs/pc-status/api/' + (lab ? `?lab=${encodeURIComponent(lab)}` : ''));
    if (!res.ok) { setLiveIndicator(false); return; }
    data = await res.json();
  } catch (err) {
    console.error('PC status refresh failed:', err);
    setLiveIndicator(false);
    return;
  }
  setLiveIndicator(true);

  (data.pcs || []).forEach((pc) => {
    const row = document.querySelector(`tr[data-pc="${pc.pc_id}"]`);
    if (!row) return;

    const badges = row.querySelector('[data-role="pc-badges"]');
    if (badges) renderBadges(badges, pc);
    syncForceRelease(row, pc);

    const userCell = row.querySelector('[data-role="current-user"]');
    if (userCell) {
      userCell.textContent = formatUser(pc) || '\u2014';
    }
    // connection line under the pills: "Agent connected · seen 5 seconds ago"
    const link = row.querySelector('[data-role="pc-link"]');
    if (link && pc.connectivity_label) {
      const detail = pc.connectivity_label.replace(/^PC offline · /, '');
      link.textContent = detail.charAt(0).toUpperCase() + detail.slice(1);
      link.title = pc.connectivity_detail || '';
      link.className = `pc-link pc-link-${pc.connectivity}`;
    }
  });

  if (data.summary) renderSummary(data.summary);
  updateLastUpdatedStamp();
}

// Cards, distribution legend + donut and Live Lab Usage, from the same rows
// the API just returned (no page reload; only text that changed is touched).
function renderSummary(sum) {
  const setText = (el, text) => { if (el && el.textContent !== String(text)) el.textContent = text; };
  document.querySelectorAll('[data-summary]').forEach((el) => setText(el, sum[el.dataset.summary]));
  document.querySelectorAll('.ld-blocked-line').forEach((el) => { el.hidden = !sum.blocked; });
  document.querySelectorAll('[data-summary-pct]').forEach((el) => setText(el, sum[`${el.dataset.summaryPct}_pct`]));
  document.querySelectorAll('[data-legend]').forEach((el) => {
    const key = el.dataset.legend;
    setText(el, `${sum[`${key}_pct`]}% (${sum[key]})`);
  });
  const chart = window.pcStatusDonut;
  if (chart && chart.data && chart.data.datasets[0]) {
    const next = [sum.in_use, sum.available, sum.blocked || 0, sum.offline];
    const cur = chart.data.datasets[0].data;
    if (next.some((v, i) => v !== cur[i])) { chart.data.datasets[0].data = next; chart.update('none'); }
  }
  (sum.labs || []).forEach((lab) => renderUsageRow(lab, setText));
  syncUsageScrollHint();
}

// Live Lab Usage row (labs/live_usage.py, same rows as the first render):
// counts, percent, bar segments, legend and session line, in place.
function renderUsageRow(lab, setText) {
  const row = document.querySelector(`[data-usage-lab-id="${lab.lab_id}"]`);
  if (!row) return;
  setText(row.querySelector('[data-lu="ratio"]'), `${lab.in_use} / ${lab.total}`);
  setText(row.querySelector('[data-lu="pct"]'), lab.pct);
  (lab.segments || []).forEach((seg) => {
    const bar = row.querySelector(`[data-seg="${seg.key}"]`);
    if (bar) {
      if (bar.style.flexGrow !== String(seg.count)) bar.style.flexGrow = seg.count;
      bar.hidden = !seg.count;
      bar.title = `${seg.count} ${seg.label}`;
    }
    setText(row.querySelector(`[data-lu-count="${seg.key}"]`), seg.count);
  });
  const line = row.querySelector('[data-lu="session"]');
  if (line && lab.session && line.dataset.text !== lab.session.text) renderUsageSession(line, lab.session);
}

// Same markup as templates/labs/partials/live_usage_session.html. Icons are
// fixed strings; every piece of text goes in through textContent.
const USAGE_ICONS = {
  play: '<svg class="lu-ico" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M8 5.5v13l10.5-6.5z"/></svg>',
  users: '<svg class="lu-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><use href="#icon-users"/></svg>',
  clock: '<svg class="lu-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><use href="#icon-clock"/></svg>',
};
function renderUsageSession(line, session) {
  line.innerHTML = USAGE_ICONS[session.icon] || USAGE_ICONS.clock;
  const text = document.createElement('span');
  text.className = 'lu-session-text';
  session.parts.forEach((part, i) => {
    if (i) {
      const sep = document.createElement('span');
      sep.className = 'lu-sep';
      sep.textContent = ' · ';
      text.appendChild(sep);
    }
    const span = document.createElement('span');
    if (part.muted) span.className = 'lu-muted';
    span.textContent = part.text;
    text.appendChild(span);
  });
  line.appendChild(text);
  line.dataset.kind = session.kind;
  line.dataset.text = session.text;
}

// A soft fade at the bottom of the Live Lab Usage list while more rows are
// scrolled out of view.
function syncUsageScrollHint() {
  const box = document.getElementById('luScroll');
  const list = document.getElementById('luList');
  if (!box || !list) return;
  box.classList.toggle('has-more', list.scrollHeight - list.scrollTop - list.clientHeight > 2);
}
(function initUsageScrollHint() {
  const list = document.getElementById('luList');
  if (!list) return;
  list.addEventListener('scroll', syncUsageScrollHint, { passive: true });
  window.addEventListener('resize', syncUsageScrollHint);
  syncUsageScrollHint();
}());

// The card's "Live · 10s" indicator: dims if a refresh fails, until one works.
function setLiveIndicator(ok) {
  const live = document.getElementById('luLive');
  if (!live) return;
  live.classList.toggle('is-stale', !ok);
  if (!live.dataset.okTitle) live.dataset.okTitle = live.title;
  live.title = ok ? live.dataset.okTitle : 'The last update failed; retrying automatically';
}

function updateLastUpdatedStamp() {
  const el = document.getElementById('ldLastUpdated');
  if (!el) return;
  el.textContent = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
}

// Only start polling on pages that actually have something live to update
// (the PC Status page in its normal, non "day lookup" view). The interval
// comes from the page (labs.views.PC_STATUS_LIVE_REFRESH_SECONDS), so the
// Live Lab Usage "Live · 10s" indicator always tells the truth.
if (document.querySelector('[data-role="pc-badges"], #luLive')) {
  const liveEl = document.querySelector('[data-refresh-seconds]');
  const seconds = Number(liveEl && liveEl.dataset.refreshSeconds) || 10;
  updateLastUpdatedStamp();
  setInterval(refreshPcStatuses, seconds * 1000);
}
