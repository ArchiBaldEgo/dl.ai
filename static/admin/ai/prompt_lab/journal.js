// =============================================================================
// Журнал запросов: строки прогонов «Пакетного поиска ошибок».
// =============================================================================
// Один прогон = одна строка (как «Пакетное решение»). Клик по строке лениво
// подтягивает снапшот (сводка по моделям, статистика кодов ошибок, сетка
// кейсов). Пока прогон идёт, счётчики/статус обновляются точечно через
// /ai/admin/ai/request_logs/lab-counters/ (таблица не перезапрашивается).
//
// Подключается ГЛОБАЛЬНО (admin/base_site.html): строки живут и в «Журнале
// запросов», и в «Настройке ИИ-приложения». Всё на делегировании — таблица
// журнала заменяется целиком при AJAX-фильтрах.
// =============================================================================
(function () {
  'use strict';

  var COUNTERS_URL = '/ai/admin/ai/request_logs/lab-counters/';
  var COUNTERS_INTERVAL_MS = 5000;

  var STATUS_LABELS = {
    running: 'Выполняется…',
    paused: 'Пауза',
    completed: 'Выполнен',
    cancelled: 'Прерван',
    failed: 'Ошибка',
  };

  // ── helpers ────────────────────────────────────────────────────────────
  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function dlShortLabel(status) {
    if (status === 'passed') return 'Прошёл';
    if (status === 'not_run' || status === 'skipped') return 'Не запускался';
    return 'Не прошёл';
  }

  function fmtSent(value) {
    if (!value) return '—';
    var date = new Date(value);
    if (isNaN(date.getTime())) return '—';
    function pad(number) { return (number < 10 ? '0' : '') + number; }
    return pad(date.getDate()) + '.' + pad(date.getMonth() + 1) + '.' +
      date.getFullYear() + ' ' + pad(date.getHours()) + ':' +
      pad(date.getMinutes());
  }

  function shortText(value, limit) {
    var text = String(value || '').replace(/\s+/g, ' ').trim();
    if (!text) return '';
    return text.length > limit ? text.slice(0, limit) + '…' : text;
  }

  function toneForDl(status) {
    if (status === 'passed') return 'good';
    if (status === 'not_run' || status === 'skipped') return 'warn';
    if (status === 'failed' || status === 'error'
        || status === 'timeout' || status === 'unauthorized') return 'bad';
    return 'neutral';
  }

  function toneForFix(status) {
    if (status === 'ok') return 'good';
    if (status === 'skipped' || status === 'no_errors' || status === 'no_op') {
      return 'warn';
    }
    if (status === 'error') return 'bad';
    return 'neutral';
  }

  function toneBadge(tone, label, title) {
    var badge = el('span', 'lab-badge lab-tone-' + tone, label);
    if (title) badge.title = title;
    return badge;
  }

  function readJson(response) {
    return response.text().then(function (text) {
      var data = null;
      try { data = JSON.parse(text); } catch (err) { data = null; }
      if (!response.ok) {
        throw new Error((data && (data.error || data.message)) || ('HTTP ' + response.status));
      }
      if (!data) {
        throw new Error('Сервер вернул не JSON (вероятно, сессия истекла)');
      }
      return data;
    });
  }

  function fmtNum(value, digits) {
    if (value === null || value === undefined || value === '') return '—';
    var num = Number(value);
    if (!isFinite(num)) return '—';
    return num.toFixed(digits === undefined ? 3 : digits);
  }

  function fmtPercent(value) {
    if (value === null || value === undefined || value === '') return '—';
    var num = Number(value);
    if (!isFinite(num)) return '—';
    return (num * 100).toFixed(1) + '%';
  }

  function catalogLabel(catalog, code) {
    return (catalog && catalog[String(code)]) || '';
  }

  // ── рендер развёртки ───────────────────────────────────────────────────
  function sectionTitle(text, note) {
    var head = el('div', 'arm-section-head');
    var box = el('div');
    box.appendChild(el('h3', null, text));
    if (note) box.appendChild(el('p', 'arm-section-note', note));
    head.appendChild(box);
    return head;
  }

  function fillSummaryTable(table, models, columns) {
    var tbody = el('tbody');
    if (!models.length) {
      var empty = el('tr');
      var td = el('td', 'lab-muted', 'Пока нет завершённых пар.');
      td.colSpan = columns.length;
      empty.appendChild(td);
      tbody.appendChild(empty);
    }
    models.forEach(function (item) {
      var tr = el('tr');
      columns.forEach(function (column) {
        tr.appendChild(el('td', null, column.value(item)));
      });
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
  }

  function buildSummaryTable(models) {
    var host = el('div');

    var mainWrap = el('div', 'ai-scroll');
    var mainTable = el('table', 'lab-table arm-summary-table');
    var mainHead = el('thead');
    var mainRow = el('tr');
    ['Модель', 'Кейсов', 'Ошибок вызова', 'Не ошибочных', 'Точных ответов',
     'Точность', 'Полнота', 'Прошло DL (1-я попытка)'].forEach(function (h) {
      mainRow.appendChild(el('th', null, h));
    });
    mainHead.appendChild(mainRow);
    mainTable.appendChild(mainHead);
    fillSummaryTable(mainTable, models, [
      { value: function (item) { return item.model_title || item.model_key; } },
      { value: function (item) { return item.cases; } },
      { value: function (item) { return item.errors; } },
      { value: function (item) { return item.invalid || 0; } },
      { value: function (item) { return item.exact; } },
      { value: function (item) { return fmtNum(item.precision); } },
      { value: function (item) { return fmtNum(item.recall); } },
      { value: function (item) { return fmtPercent((item.repair || {}).pass_at_1); } },
    ]);
    mainWrap.appendChild(mainTable);
    host.appendChild(mainWrap);

    var details = el('details', 'lab-advanced');
    details.appendChild(el('summary', null, 'Подробные метрики'));
    var detailsWrap = el('div', 'ai-scroll');
    var detailsTable = el('table', 'lab-table arm-summary-table');
    var detailsHead = el('thead');
    var detailsRow = el('tr');
    ['Модель', 'Без разметки ошибок', 'Доля точных', 'F1',
     'Прошло DL (все попытки)', 'Ср. время', 'Токены'].forEach(function (h) {
      detailsRow.appendChild(el('th', null, h));
    });
    detailsHead.appendChild(detailsRow);
    detailsTable.appendChild(detailsHead);
    fillSummaryTable(detailsTable, models, [
      { value: function (item) { return item.model_title || item.model_key; } },
      { value: function (item) { return item.unscored || 0; } },
      { value: function (item) { return fmtPercent(item.exact_rate); } },
      { value: function (item) { return fmtNum(item.f1); } },
      { value: function (item) { return fmtPercent((item.repair || {}).pass_at_n); } },
      { value: function (item) { return fmtNum(item.avg_duration, 2) + ' с'; } },
      { value: function (item) { return item.tokens; } },
    ]);
    detailsWrap.appendChild(detailsTable);
    details.appendChild(detailsWrap);
    host.appendChild(details);
    return host;
  }

  function buildCodeStats(models, catalog) {
    // «Какие ошибки были»: по каждой модели — коды с ожиданием/лишними.
    // Сортировка: сначала самые пропускаемые (missed desc), затем код.
    var rows = [];
    models.forEach(function (item) {
      var perCode = item.per_code || {};
      Object.keys(perCode).forEach(function (code) {
        var stat = perCode[code] || {};
        var expected = stat.expected || 0;
        var extra = stat.extra || 0;
        if (!expected && !extra) return;  // код в прогоне не встречался
        rows.push({
          model: item.model_title || item.model_key,
          code: Number(code),
          label: catalogLabel(catalog, code),
          expected: expected,
          found: stat.found || 0,
          missed: stat.missed || 0,
          extra: extra,
          recall: stat.recall,
        });
      });
    });
    rows.sort(function (a, b) {
      if (b.missed !== a.missed) return b.missed - a.missed;
      if (a.model !== b.model) return a.model < b.model ? -1 : 1;
      return a.code - b.code;
    });

    var wrap = el('div', 'ai-scroll');
    var table = el('table', 'lab-table arm-summary-table');
    var thead = el('thead');
    var hr = el('tr');
    ['Модель', 'Код', 'Ошибка', 'Ожидалось', 'Нашла', 'Пропустила', 'Лишние', 'Полнота'].forEach(function (h) {
      hr.appendChild(el('th', null, h));
    });
    thead.appendChild(hr);
    table.appendChild(thead);
    var tbody = el('tbody');
    if (!rows.length) {
      var empty = el('tr');
      var td = el('td', 'lab-muted', 'Нет кодов с ожиданием или лишними (нет разметки / ещё нет пар).');
      td.colSpan = 8;
      empty.appendChild(td);
      tbody.appendChild(empty);
    }
    rows.forEach(function (row) {
      var tr = el('tr');
      if (row.missed) tr.className = 'lab-row-error';
      tr.appendChild(el('td', null, row.model));
      tr.appendChild(el('td', null, row.code));
      tr.appendChild(el('td', null, row.label));
      tr.appendChild(el('td', null, row.expected));
      tr.appendChild(el('td', null, row.found));
      tr.appendChild(el('td', null, row.missed));
      tr.appendChild(el('td', null, row.extra));
      tr.appendChild(el('td', null, fmtPercent(row.recall)));
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    wrap.appendChild(table);
    return wrap;
  }

  function buildDetectedCodes(models, catalog) {
    // Частота кодов в ответах моделей (detected_codes) — не требует разметки.
    var rows = [];
    models.forEach(function (item) {
      var detected = item.detected_codes || {};
      var cases = item.cases || 0;
      Object.keys(detected).forEach(function (code) {
        var count = detected[code] || 0;
        if (!count) return;
        rows.push({
          model: item.model_title || item.model_key,
          code: Number(code),
          label: catalogLabel(catalog, code),
          count: count,
          share: cases ? count / cases : null,
        });
      });
    });
    rows.sort(function (a, b) {
      if (b.count !== a.count) return b.count - a.count;
      if (a.model !== b.model) return a.model < b.model ? -1 : 1;
      return a.code - b.code;
    });

    var wrap = el('div', 'ai-scroll');
    var table = el('table', 'lab-table arm-summary-table');
    var thead = el('thead');
    var hr = el('tr');
    ['Модель', 'Код', 'Ошибка', 'Нашла раз', 'Доля ответов'].forEach(function (h) {
      hr.appendChild(el('th', null, h));
    });
    thead.appendChild(hr);
    table.appendChild(thead);
    var tbody = el('tbody');
    if (!rows.length) {
      var empty = el('tr');
      var td = el('td', 'lab-muted', 'Модели пока не назвали ни одного кода.');
      td.colSpan = 5;
      empty.appendChild(td);
      tbody.appendChild(empty);
    }
    rows.forEach(function (row) {
      var tr = el('tr');
      tr.appendChild(el('td', null, row.model));
      tr.appendChild(el('td', null, row.code));
      tr.appendChild(el('td', null, row.label));
      tr.appendChild(el('td', null, row.count));
      tr.appendChild(el('td', null, fmtPercent(row.share)));
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    wrap.appendChild(table);
    return wrap;
  }

  function detailButton(item) {
    var td = el('td', 'lab-detail-cell');
    var button = el('button', 'lab-btn lab-btn-sm lab-result-detail-btn', 'Детали');
    button.type = 'button';
    button.dataset.resultId = item.id;
    td.appendChild(button);
    return td;
  }

  function buildResultsTable(snapshot) {
    var wrap = el('div', 'ai-scroll');
    var table = el('table', 'lab-table arm-summary-table lab-results-compact');
    var thead = el('thead');
    var hr = el('tr');
    ['Кейс', 'Модель', 'Отправлено', 'Ошибки (шт.)', 'Исправления',
     'Проверка DL', ''].forEach(function (h) {
      hr.appendChild(el('th', null, h));
    });
    thead.appendChild(hr);
    table.appendChild(thead);
    var tbody = el('tbody');
    table.appendChild(tbody);
    wrap.appendChild(table);

    var results = snapshot.results || [];
    if (!results.length) {
      var empty = el('tr');
      var td = el('td', 'lab-muted', 'Результатов пока нет.');
      td.colSpan = 7;
      empty.appendChild(td);
      tbody.appendChild(empty);
      return wrap;
    }

    results.forEach(function (item) {
      var tr = el('tr');
      var caseCell = (item.group_name || '') + ' / ' + (item.case_name || '');
      tr.appendChild(el('td', null, caseCell));
      tr.appendChild(el('td', null, item.model_title || item.model_key));
      tr.appendChild(el('td', 'lab-sent', fmtSent(item.sent_at)));

      if (item.status !== 'ok') {
        tr.className = 'lab-row-error';
        tr.appendChild(el('td', 'lab-errors-count', '—'));
        tr.appendChild(el('td', null, item.error_message || 'Ошибка вызова'));
        tr.appendChild(el('td', null, '—'));
        tr.appendChild(detailButton(item));
        tbody.appendChild(tr);
        return;
      }
      if (item.metrics_status === 'invalid') {
        tr.className = 'lab-row-invalid';
        tr.appendChild(el('td', 'lab-errors-count', '—'));
        tr.appendChild(el('td', null, 'Модель не вызывалась'));
        var invalidDl = el('td');
        invalidDl.appendChild(toneBadge('neutral', 'Прошёл'));
        tr.appendChild(invalidDl);
        tr.appendChild(detailButton(item));
        tbody.appendChild(tr);
        return;
      }

      tr.appendChild(el('td', 'lab-errors-count',
        String((item.parsed_codes || []).length)));
      var fixTd = el('td');
      fixTd.appendChild(toneBadge(
        toneForFix(item.fix_status), item.fix_status_display || '—'));
      var fixNote = shortText(item.fix_error, 80);
      if (fixNote) fixTd.appendChild(el('span', 'lab-muted', ' ' + fixNote));
      tr.appendChild(fixTd);
      var dlTd = el('td');
      dlTd.appendChild(toneBadge(toneForDl(item.dl_status),
        dlShortLabel(item.dl_status)));
      tr.appendChild(dlTd);
      tr.appendChild(detailButton(item));
      tbody.appendChild(tr);
    });
    return wrap;
  }

  // ── детали одного результата (как на странице прогона) ─────────────────
  var resultDialog = null;

  function ensureResultDialog() {
    if (resultDialog) return resultDialog;
    resultDialog = document.createElement('dialog');
    resultDialog.className = 'lab-result-dialog';
    var head = el('div', 'lab-detail-head');
    var title = el('strong');
    head.appendChild(title);
    var form = document.createElement('form');
    form.method = 'dialog';
    var close = el('button', 'lab-btn', 'Закрыть');
    close.type = 'submit';
    form.appendChild(close);
    head.appendChild(form);
    resultDialog.appendChild(head);
    resultDialog.appendChild(el('div', 'lab-result-body'));
    resultDialog.addEventListener('click', function (event) {
      if (event.target === resultDialog) resultDialog.close();
    });
    document.body.appendChild(resultDialog);
    return resultDialog;
  }

  function showResultDetail(resultId) {
    var dialog = ensureResultDialog();
    var title = dialog.querySelector('strong');
    var body = dialog.querySelector('.lab-result-body');
    title.textContent = 'Результат #' + resultId;
    body.innerHTML = '';
    body.appendChild(el('p', 'ai-recent-logs-empty', 'Загрузка…'));
    if (!dialog.open) dialog.showModal();
    fetch('/ai/admin/prompts/lab/result/' + resultId + '/body/', {
      credentials: 'same-origin',
      headers: { 'Accept': 'application/json' },
    })
      .then(readJson)
      .then(function (data) {
        if (!data.ok) throw new Error(data.error || 'Результат не найден.');
        var r = data.result;
        title.textContent = (r.group_name || '') + ' / ' + (r.case_name || '') +
          ' — ' + (r.model_title || '');
        body.innerHTML = '';
        var compare = el('div', 'lab-compare');
        var original = el('div');
        original.appendChild(el('h4', null, 'Неправильная программа'));
        original.appendChild(el('pre', null, r.original_code || '—'));
        var fixed = el('div');
        fixed.appendChild(el('h4', null, 'Программа после исправления'));
        var fixedText = r.fixed_code || (r.metrics_status === 'invalid'
          ? 'Модель не вызывалась: исходная программа прошла DL.'
          : (r.fix_error ? 'Ошибка фиксера: ' + r.fix_error : 'Не исправлялась'));
        fixed.appendChild(el('pre', null, fixedText));
        compare.appendChild(original);
        compare.appendChild(fixed);
        body.appendChild(compare);
        body.appendChild(el('h4', null, 'Ответ модели (ошибка)'));
        body.appendChild(el('pre', null, r.raw_response || r.error_message || '—'));
        body.appendChild(el('h4', null, 'Полный запрос для модели'));
        body.appendChild(el('pre', null, r.message || '—'));
      })
      .catch(function (err) {
        body.innerHTML = '';
        body.appendChild(el('p', 'ai-recent-logs-empty',
          'Не удалось загрузить результат: ' + (err.message || 'ошибка')));
      });
  }

  function renderSnapshot(body, payload) {
    var snapshot = payload.snapshot || {};
    var catalog = payload.error_catalog || {};
    var models = (snapshot.report && snapshot.report.models) || [];
    body.innerHTML = '';

    var meta = el('p', 'arm-section-note');
    var parts = [
      'Промпт: ' + (snapshot.prompt_name || 'по умолчанию'),
      'Модели: ' + ((snapshot.model_titles || []).join(', ') || '—'),
      'Кейсов: ' + (snapshot.case_count || 0),
      'Режим: ' + (snapshot.pipeline_display || snapshot.pipeline || '—'),
      'Статус: ' + (STATUS_LABELS[snapshot.status] || snapshot.status_display || '—'),
    ];
    if (snapshot.started_at) parts.push('начат ' + snapshot.started_at.replace('T', ' ').slice(0, 16));
    if (snapshot.finished_at) parts.push('завершён ' + snapshot.finished_at.replace('T', ' ').slice(0, 16));
    meta.textContent = parts.join(' · ');
    body.appendChild(meta);
    if (snapshot.error_message) {
      body.appendChild(el('p', 'lab-message', snapshot.error_message));
    }

    body.appendChild(sectionTitle(
      'Итоги по моделям',
      '«Точных ответов» — модель назвала ровно размеченные коды; ' +
      '«Прошло DL» — исправленный код принят проверкой DL.',
    ));
    body.appendChild(buildSummaryTable(models));
    var overall = (snapshot.report || {}).overall || {};
    if (overall.unscored || overall.invalid) {
      body.appendChild(el(
        'p', 'arm-section-note',
        'Без разметки ошибок: ' + (overall.unscored || 0) +
        ' · не ошибочных (прошли DL): ' + (overall.invalid || 0) +
        '. Для кейсов без error_N.txt точность и полнота не считаются — ' +
        'видны только коды, которые называла модель.',
      ));
    }

    var codeDetails = el('details', 'lab-advanced');
    codeDetails.appendChild(el('summary', null, 'Что модель упустила: коды ошибок'));
    codeDetails.appendChild(el(
      'p', 'arm-section-note',
      'Какие коды ожидались, найдены и пропущены (красная строка — были пропуски).',
    ));
    codeDetails.appendChild(buildCodeStats(models, catalog));
    body.appendChild(codeDetails);

    var detectedDetails = el('details', 'lab-advanced');
    detectedDetails.appendChild(el('summary', null, 'Какие коды называли модели'));
    detectedDetails.appendChild(el(
      'p', 'arm-section-note',
      'Частота кодов в ответах моделей — считается и без разметки.',
    ));
    detectedDetails.appendChild(buildDetectedCodes(models, catalog));
    body.appendChild(detectedDetails);

    body.appendChild(sectionTitle(
      'Кейсы и проверка',
      '«Отправлено» — время запроса к модели без секунд. «Детали» открывают ' +
      'исходную программу, исправление, ответ модели и полный запрос.',
    ));
    body.appendChild(buildResultsTable(snapshot));
  }

  // ── ленивая развёртка ──────────────────────────────────────────────────
  function toggleLabRow(row) {
    var detail = row.nextElementSibling;
    if (!detail || !detail.classList.contains('ai-lab-detail')) return;
    var willOpen = detail.hidden;
    var body = detail.querySelector('.ai-lab-detail-body');
    if (willOpen && body && !body.dataset.rendered && !body.dataset.loading) {
      var url = row.getAttribute('data-lab-snapshot-url');
      if (!url) return;
      body.dataset.loading = '1';
      body.innerHTML = '<p class="ai-recent-logs-empty">Загрузка результатов…</p>';
      fetch(url, { credentials: 'same-origin', headers: { 'Accept': 'application/json' } })
        .then(readJson)
        .then(function (payload) {
          renderSnapshot(body, payload);
          body.dataset.rendered = '1';
          delete body.dataset.loading;
        })
        .catch(function (err) {
          body.innerHTML = '';
          body.appendChild(el(
            'p', 'ai-recent-logs-empty',
            'Не удалось загрузить результаты: ' + (err.message || 'ошибка'),
          ));
          delete body.dataset.loading;
        });
    }
    detail.hidden = !willOpen;
    row.classList.toggle('ai-lab-row-open', willOpen);
    var button = row.querySelector('.ai-lab-details-btn');
    if (button) button.textContent = willOpen ? 'Скрыть' : 'Детали';
  }

  // ── живые счётчики ─────────────────────────────────────────────────────
  var inflight = false;

  function activeRows() {
    return Array.prototype.slice.call(
      document.querySelectorAll('.ai-lab-row[data-lab-run-id]')
    ).filter(function (row) {
      return row.getAttribute('data-lab-finished') !== '1';
    });
  }

  function refreshCounters() {
    var rows = activeRows();
    if (!rows.length || inflight) return;
    var ids = [];
    rows.forEach(function (row) {
      var id = row.getAttribute('data-lab-run-id') || '';
      if (id && ids.indexOf(id) === -1) ids.push(id);
    });
    if (!ids.length) return;
    inflight = true;
    fetch(COUNTERS_URL + '?run_ids=' + encodeURIComponent(ids.join(',')), {
      credentials: 'same-origin',
      headers: { 'Accept': 'application/json' },
    })
      .then(readJson)
      .then(function (data) {
        var runs = (data && data.runs) || {};
        rows.forEach(function (row) {
          var info = runs[row.getAttribute('data-lab-run-id')];
          if (!info) return;
          var exactEl = row.querySelector('.ai-lab-live-exact');
          var totalEl = row.querySelector('.ai-lab-live-total');
          // Без разметки exact всегда 0 — не показываем его как «провал».
          if (exactEl) exactEl.textContent = info.scored ? String(info.exact || 0) : '—';
          if (totalEl) totalEl.textContent = String(info.cases_total || info.total || 0);
          var statusEl = row.querySelector('[data-lab-live-status]');
          if (statusEl) {
            statusEl.textContent = info.status_display || '';
            statusEl.classList.remove('ai-recent-logs-ok', 'ai-recent-logs-neutral', 'ai-recent-logs-err');
            if (info.status_class) statusEl.classList.add(info.status_class);
          }
          var timeEl = row.querySelector('.ai-lab-live-time');
          if (timeEl) {
            var parts = [];
            if (info.received_at) parts.push('получен ' + info.received_at);
            if (info.time_display) parts.push(info.time_display);
            timeEl.textContent = parts.join(' · ');
          }
          if (info.finished) row.setAttribute('data-lab-finished', '1');
        });
      })
      .catch(function () { /* сеть/сессия — следующая попытка через интервал */ })
      .finally(function () { inflight = false; });
  }

  setInterval(refreshCounters, COUNTERS_INTERVAL_MS);
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', refreshCounters);
  } else {
    refreshCounters();
  }

  // ── делегирование (переживает replaceWith таблицы) ─────────────────────
  document.addEventListener('click', function (event) {
    var runButton = event.target.closest('.ai-lab-details-btn');
    if (runButton) {
      event.preventDefault();
      var runRow = runButton.closest('.ai-lab-row-clickable');
      if (runRow) toggleLabRow(runRow);
      return;
    }
    var resultButton = event.target.closest('.lab-result-detail-btn');
    if (resultButton) {
      event.preventDefault();
      showResultDetail(resultButton.dataset.resultId);
      return;
    }
    var row = event.target.closest('.ai-lab-row-clickable');
    if (!row) return;
    if (event.target.closest('a')) return;
    if (event.target.closest('button')) return;
    toggleLabRow(row);
  });

  window.AiLabRows = { toggle: toggleLabRow, refreshCounters: refreshCounters };
})();
