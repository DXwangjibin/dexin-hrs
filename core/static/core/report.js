/* 报表可用性：搜索/筛选行、切换“只看合计”、表头与首列固定、突出显示本人。 */
(function () {
  var table = document.querySelector('table.report-table');
  if (!table) return;
  var KEY = 'report-cols';
  var search = document.querySelector('[data-report-search]');
  var filter = document.querySelector('[data-report-filter]');
  var count = document.querySelector('[data-report-count]');
  var groups = Array.prototype.slice.call(table.tBodies[0].querySelectorAll('tr[data-group]'));

  function applyCols(mode) {
    table.classList.toggle('cols-sum', mode === 'sum');
    table.querySelectorAll('th[data-span]').forEach(function (th) {
      th.colSpan = mode === 'sum' ? 1 : +th.dataset.span;
    });
    document.querySelectorAll('[data-cols]').forEach(function (b) {
      b.classList.toggle('btn-primary', b.dataset.cols === mode);
    });
    try { localStorage.setItem(KEY, mode); } catch (e) {}
    stick();
  }
  function applyFilter() {
    var q = (search && search.value || '').trim().toLowerCase();
    var f = filter ? filter.value : '';
    var shown = {}, n = 0;
    groups.forEach(function (tr) {
      var g = tr.dataset.group;
      if (!(g in shown)) {
        var text = (tr.dataset.text || '').toLowerCase();
        shown[g] = (!q || text.indexOf(q) >= 0) && (!f || tr.dataset.rule === f);
        if (shown[g]) n++;
      }
      tr.hidden = !shown[g];
    });
    var total = Object.keys(shown).length;
    var foot = table.tFoot && table.tFoot.rows[0] && table.tFoot.rows[0].cells[0];
    if (foot) {
      foot.dataset.label = foot.dataset.label || foot.textContent;
      foot.textContent = (q || f) ? foot.dataset.label + '（全部，不受筛选影响）' : foot.dataset.label;
    }
    if (count) count.textContent = (q || f) ? ('显示 ' + n + ' / ' + total) : ('共 ' + total + ' 行');
  }
  function stick() {  // 第二行表头固定在第一行下面
    var rows = table.tHead ? table.tHead.rows : [];
    if (rows.length > 1) {
      var h = rows[0].getBoundingClientRect().height;
      Array.prototype.forEach.call(rows[1].cells, function (c) { c.style.top = h + 'px'; });
    }
  }
  document.querySelectorAll('[data-cols]').forEach(function (b) {
    b.addEventListener('click', function () { applyCols(b.dataset.cols); });
  });
  if (search) search.addEventListener('input', applyFilter);
  if (filter) filter.addEventListener('change', applyFilter);
  var mine = document.querySelector('[data-mine]');
  if (mine) {
    try { mine.checked = localStorage.getItem('report-mine') !== '0'; } catch (e) {}
    var applyMine = function () {
      table.classList.toggle('no-mine', !mine.checked);
      try { localStorage.setItem('report-mine', mine.checked ? '1' : '0'); } catch (e) {}
    };
    mine.addEventListener('change', applyMine);
    applyMine();
  }
  // 手机屏默认“简洁”，电脑默认“明细”；用户选过就记住
  var saved = window.innerWidth < 768 ? 'sum' : 'all';
  try { saved = localStorage.getItem(KEY) || saved; } catch (e) {}
  applyCols(saved);
  applyFilter();
  window.addEventListener('resize', stick);
})();
