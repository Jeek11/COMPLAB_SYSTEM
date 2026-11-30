/* PC Power Status — PC List: client-side pages + bulk selection across pages.
 *
 * The server renders every filtered PC row (labs.views.PCStatusView); this
 * script shows one page at a time. Without JavaScript all rows stay visible.
 * - Rows per page 10 / 25 / 50 / All, remembered in localStorage.
 * - Selected PC ids live in a Set, so a selection survives page changes and
 *   the bulk actions submit every selected PC, not only the visible ones.
 * - dashboard.js live polling only patches cells of existing rows (found by
 *   tr[data-pc]); it never touches checkboxes, the Set or the page. If rows
 *   are ever added or removed, the MutationObserver below re-syncs (one place).
 * Look and layout match User & Role Management (accounts/users.html):
 * "Showing 1 to 10 of 45 PCs" + per-page select on the left, square
 * « ‹ pages › » buttons on the right (current page ±2), always shown.
 * The "#" column numbers rows across pages, in the current row order.
 */
(function () {
  'use strict';

  var SIZES = [10, 25, 50, 0];               // 0 = All
  var STORAGE_KEY = 'compulab.pcList.rowsPerPage';
  var table = document.getElementById('pcTable');
  var pager = document.getElementById('pcPager');
  if (!table || !pager || !table.tBodies.length) return;

  var tbody = table.tBodies[0];
  var master = document.getElementById('selectAllPCs');
  var summary = document.getElementById('pcPagerSummary');
  var perPage = document.getElementById('pcPerPage');
  var buttons = document.getElementById('pcPageBtns');
  if (!summary || !perPage || !buttons) return;
  var selected = new Set();
  var size = readSize();
  var page = 1;
  var lastClicked = null;                    // anchor for Shift+click ranges

  function readSize() {
    try {
      var stored = window.localStorage.getItem(STORAGE_KEY);
      var value = stored === null ? NaN : parseInt(stored, 10);
      return SIZES.indexOf(value) >= 0 ? value : 10;
    } catch (e) { return 10; }
  }
  function saveSize(value) {
    try { window.localStorage.setItem(STORAGE_KEY, String(value)); } catch (e) { /* private mode */ }
  }

  function allRows() {
    return Array.prototype.filter.call(tbody.rows, function (row) { return checkboxOf(row); });
  }
  function checkboxOf(row) { return row.querySelector('.pc-select-checkbox'); }
  function selectable(cb) { return cb && !cb.disabled; }
  function shownRows() { return allRows().filter(function (row) { return !row.classList.contains('pc-row-off'); }); }

  function el(tag, attrs, text) {
    var node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (key) {
      if (attrs[key] === false || attrs[key] === null || attrs[key] === undefined) return;
      node.setAttribute(key, attrs[key] === true ? '' : attrs[key]);
    });
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function render() {
    var rows = allRows();
    var total = rows.length;

    // Rows that left the table can't stay selected.
    var present = new Set(rows.map(function (row) { return checkboxOf(row).value; }));
    selected.forEach(function (id) { if (!present.has(id)) selected.delete(id); });

    var pages = size === 0 ? 1 : Math.max(1, Math.ceil(total / size));
    if (page > pages) page = pages;           // e.g. rows removed: last valid page
    if (page < 1) page = 1;
    var start = size === 0 ? 0 : (page - 1) * size;
    var end = size === 0 ? total : Math.min(total, start + size);

    rows.forEach(function (row, i) {
      row.classList.toggle('pc-row-off', i < start || i >= end);
      var num = row.querySelector('.pc-num-col');
      if (num) num.textContent = String(i + 1);   // numbering continues across pages
      var cb = checkboxOf(row);
      cb.checked = selectable(cb) && selected.has(cb.value);
    });

    renderBar(total, start, end, pages);
    syncSelectionUi();
    // Badge flags measured while hidden have no width; fit the visible ones.
    if (typeof window.fitFlags === 'function') {
      rows.slice(start, end).forEach(function (row) {
        var flags = row.querySelector('[data-role="pc-flags"]:not([hidden])');
        if (flags) window.fitFlags(flags);
      });
    }
  }

  function renderBar(total, start, end, pages) {
    var focusKey = buttons.contains(document.activeElement) && document.activeElement.getAttribute('data-nav');

    summary.textContent = 'Showing ' + (total ? start + 1 : 0) + ' to ' + end + ' of ' + total
      + ' PC' + (total === 1 ? '' : 's');
    perPage.value = String(size);

    // « ‹ [current ±2] › » — like users.html; arrows fade on the first/last page.
    function button(label, target, key, aria, off, active) {
      var node = el('button', { type: 'button', 'class': 'um-page-btn' + (active ? ' active' : '') + (off ? ' disabled' : ''),
        'data-nav': key, 'data-page': String(target), disabled: off, 'aria-label': aria,
        'aria-current': active ? 'page' : null }, label);
      buttons.appendChild(node);
    }
    buttons.replaceChildren();
    button('«', 1, 'first', 'First page', page <= 1);
    button('‹', page - 1, 'prev', 'Previous page', page <= 1);
    for (var n = Math.max(1, page - 2); n <= Math.min(pages, page + 2); n += 1) {
      button(String(n), n, 'p' + n, n === page ? 'Page ' + n + ', current page' : 'Go to page ' + n, false, n === page);
    }
    button('›', page + 1, 'next', 'Next page', page >= pages);
    button('»', pages, 'last', 'Last page', page >= pages);
    pager.hidden = false;

    if (focusKey) {                            // keep keyboard focus on the buttons
      var again = buttons.querySelector('[data-nav="' + focusKey + '"]:not([disabled])')
        || buttons.querySelector('.um-page-btn.active');
      if (again) again.focus();
    }
  }

  function syncSelectionUi() {
    var count = selected.size;
    var label = document.getElementById('bulkSelectedCount');
    if (label) label.textContent = count + ' selected';
    var bar = document.getElementById('bulkPowerBar');
    if (bar) bar.style.display = count > 0 ? 'flex' : 'none';
    if (master) {
      var boxes = shownRows().map(checkboxOf).filter(selectable);
      var on = boxes.filter(function (cb) { return cb.checked; }).length;
      master.checked = boxes.length > 0 && on === boxes.length;
      master.indeterminate = on > 0 && on < boxes.length;
      master.disabled = boxes.length === 0;
    }
  }

  function setChecked(cb, value) {
    if (!selectable(cb)) return;
    cb.checked = value;
    if (value) selected.add(cb.value); else selected.delete(cb.value);
  }

  // Row checkboxes: click covers mouse and keyboard (Space); Shift+click
  // selects the range on the current page from the previous click.
  tbody.addEventListener('click', function (event) {
    var cb = event.target.closest && event.target.closest('.pc-select-checkbox');
    if (!cb || !selectable(cb)) return;
    var visible = shownRows().map(checkboxOf);
    var from = lastClicked ? visible.indexOf(lastClicked) : -1;
    var to = visible.indexOf(cb);
    if (event.shiftKey && from >= 0 && to >= 0) {
      var lo = Math.min(from, to), hi = Math.max(from, to);
      for (var i = lo; i <= hi; i += 1) setChecked(visible[i], cb.checked);
    } else {
      setChecked(cb, cb.checked);
    }
    lastClicked = cb;
    syncSelectionUi();
  });

  // Header checkbox: the rows on the CURRENT page only.
  if (master) {
    master.addEventListener('click', function () {
      var value = master.checked;
      shownRows().forEach(function (row) { setChecked(checkboxOf(row), value); });
      syncSelectionUi();
    });
  }

  var clear = document.getElementById('pcClearSelection');
  if (clear) {
    clear.addEventListener('click', function () {
      selected.clear();
      lastClicked = null;
      render();
    });
  }

  buttons.addEventListener('click', function (event) {
    var btn = event.target.closest && event.target.closest('button[data-page]');
    if (!btn || btn.disabled || btn.classList.contains('active')) return;
    page = parseInt(btn.getAttribute('data-page'), 10) || 1;
    lastClicked = null;
    render();
    var list = document.getElementById('pc-list');
    if (list && list.getBoundingClientRect().top < 0) list.scrollIntoView({ block: 'start' });
  });
  perPage.addEventListener('change', function () {
    var value = parseInt(perPage.value, 10);
    size = SIZES.indexOf(value) >= 0 ? value : 10;
    saveSize(size);
    page = 1;
    lastClicked = null;
    render();
  });

  // Rows added or removed (not cell updates): re-sync pages and selection.
  if (window.MutationObserver) {
    new MutationObserver(render).observe(tbody, { childList: true });
  }

  // Used by the bulk action buttons: EVERY selected PC, on any page.
  window.getSelectedPcIds = function () { return Array.from(selected); };

  render();
}());
