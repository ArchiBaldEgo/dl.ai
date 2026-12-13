/* Пакетный поиск ошибок: выбор кейсов, запуск, поллинг, метрики.
 * Без зависимостей; весь пользовательский/модельный текст экранируется
 * перед вставкой в innerHTML. */
(function () {
    'use strict';

    var root = document.getElementById('promptLab');
    if (!root) return;

    var CASES = [];
    try {
        var node = document.getElementById('prompt-lab-cases');
        CASES = node ? JSON.parse(node.textContent) : [];
    } catch (err) {
        CASES = [];
    }

    var ERROR_CATALOG = {};
    try {
        var catalogNode = document.getElementById('prompt-lab-error-catalog');
        ERROR_CATALOG = catalogNode ? JSON.parse(catalogNode.textContent) : {};
    } catch (err) {
        ERROR_CATALOG = {};
    }

    var selected = new Set();
    var currentRunId = '';
    var pollTimer = null;
    var currentSnapshot = null;

    var STATUS_LABELS = {
        running: 'выполняется',
        paused: 'пауза',
        completed: 'завершён',
        failed: 'ошибка',
        cancelled: 'прерван'
    };

    function $(id) { return document.getElementById(id); }

    function escapeHtml(value) {
        return String(value === null || value === undefined ? '' : value)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function csrfToken() {
        var match = document.cookie.match(/(?:^|;\s*)(?:ai_)?csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : '';
    }

    function parseJsonResponse(response) {
        if (!response.ok) {
            if (response.status === 403) {
                return Promise.reject(new Error('Нет прав или истекла сессия. Обновите страницу и войдите заново.'));
            }
            return response.text().then(function (text) {
                throw new Error('Сервер вернул ' + response.status + (text ? ': ' + text.slice(0, 300) : ''));
            });
        }
        var type = response.headers.get('content-type') || '';
        if (type.indexOf('application/json') === -1) {
            return Promise.reject(new Error('Сессия истекла или сервер вернул не JSON. Обновите страницу.'));
        }
        return response.json();
    }

    function postJson(url, payload) {
        return fetch(url, {
            method: 'POST',
            credentials: 'same-origin',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': csrfToken()
            },
            body: JSON.stringify(payload || {})
        }).then(parseJsonResponse);
    }

    function getJson(url) {
        return fetch(url, { credentials: 'same-origin' }).then(parseJsonResponse);
    }

    function postForm(url, formData) {
        return fetch(url, {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'X-CSRFToken': csrfToken() },
            body: formData
        }).then(parseJsonResponse);
    }

    function codesText(codes) {
        if (!codes || !codes.length) return '—';
        return codes.map(function (code) { return 'error_' + code; }).join(', ');
    }

    function fmtNum(value, digits) {
        if (value === null || value === undefined || isNaN(value)) return '—';
        return Number(value).toFixed(digits === undefined ? 3 : digits);
    }

    function fmtPercent(value) {
        if (value === null || value === undefined || isNaN(value)) return '—';
        return (Number(value) * 100).toFixed(1) + '%';
    }

    function statusBadge(status) {
        return '<span class="lab-badge lab-status-' + escapeHtml(status) + '">' +
            escapeHtml(STATUS_LABELS[status] || status) + '</span>';
    }

    // --- выбор кейсов -----------------------------------------------------

    function visibleCases() {
        var groupId = $('labFilterGroup').value;
        var status = $('labFilterStatus').value;
        var query = ($('labFilterSearch').value || '').trim().toLowerCase();
        var onlyStatement = $('labFilterStatement').checked;
        return CASES.filter(function (item) {
            if (groupId && String(item.group_id) !== String(groupId)) return false;
            if (status && item.status !== status) return false;
            if (onlyStatement && !item.has_statement) return false;
            if (query) {
                var haystack = (item.name + ' ' + item.group + ' ' + item.ref + ' ' +
                    item.codes.map(function (c) { return 'error_' + c; }).join(' ')).toLowerCase();
                if (haystack.indexOf(query) === -1) return false;
            }
            return true;
        });
    }

    function renderCases() {
        var items = visibleCases();
        var box = $('labCases');
        if (!items.length) {
            box.innerHTML = '<div class="lab-muted">Кейсы не найдены. Заполните базу или измените фильтры.</div>';
            updateCounter();
            return;
        }
        var rows = items.map(function (item) {
            var checked = selected.has(item.id) ? ' checked' : '';
            return '<label class="lab-case-row">' +
                '<input type="checkbox" class="lab-case-check" value="' + item.id + '"' + checked + '>' +
                '<span class="lab-case-name">' + escapeHtml(item.group) + ' / ' + escapeHtml(item.name) + '</span>' +
                '<span class="lab-case-codes">' + escapeHtml(codesText(item.codes)) + '</span>' +
                '<span class="lab-case-flags">' +
                    (item.has_statement ? '' : '<em title="Условие задачи пустое">без условия</em> ') +
                    (item.has_reference ? '<em title="Есть правильная программа">с эталоном</em> ' : '') +
                    (item.labels_status === 'unknown'
                        ? '<em title="Метки ошибок не загружены">без разметки</em> '
                        : '') +
                    '<span class="lab-badge lab-status-' + escapeHtml(item.status) + '">' + escapeHtml(item.status) + '</span>' +
                '</span>' +
            '</label>';
        });
        box.innerHTML = rows.join('');
        updateCounter();
    }

    function selectedModelKeys() {
        return Array.prototype.map.call(
            document.querySelectorAll('.lab-model:checked'),
            function (input) { return input.value; }
        );
    }

    function updateCounter() {
        var count = selected.size;
        var models = selectedModelKeys();
        var visible = visibleCases().length;
        $('labCaseCounter').textContent = 'выбрано: ' + count;
        if ($('labVisibleCount')) {
            $('labVisibleCount').textContent = 'Видимых программ: ' + visible;
        }
        if ($('labModelCount')) {
            $('labModelCount').textContent = 'выбрано моделей: ' + models.length;
        }
        var allModels = document.querySelectorAll('.lab-model');
        if ($('labSelectAllModels')) {
            $('labSelectAllModels').checked = models.length > 0 && models.length === allModels.length;
            $('labSelectAllModels').indeterminate = models.length > 0 && models.length < allModels.length;
        }
        $('labSelectionSummary').textContent = count
            ? 'Выбрано программ: ' + count + ' · моделей: ' + models.length
            : 'Ничего не выбрано';
        var warning = $('labCostWarning');
        warning.hidden = count <= 20;
        if (count > 20) {
            warning.textContent = 'Внимание: ' + count + ' программ × ' +
                Math.max(models.length, 1) + ' модель(ей) = ' +
                (count * Math.max(models.length, 1)) +
                ' вызовов модели. Это долго и тратит токены.';
        }
        $('labStartBtn').disabled = count === 0 || models.length === 0;
    }

    function setSelection(ids, checked) {
        ids.forEach(function (id) {
            if (checked) selected.add(id); else selected.delete(id);
        });
        renderCases();
    }

    // --- запуск и статус --------------------------------------------------

    function syncSourcePanels() {
        var checked = document.querySelector('input[name="labSource"]:checked');
        var source = checked ? checked.value : 'dl';
        document.querySelectorAll('.lab-source-panel').forEach(function (panel) {
            panel.hidden = panel.dataset.source !== source;
        });
    }

    function bindArchiveDrop() {
        var drop = $('labArchiveDrop');
        var input = $('labArchiveFile');
        if (!drop || !input) return;
        ['dragenter', 'dragover'].forEach(function (name) {
            drop.addEventListener(name, function (event) {
                event.preventDefault();
                drop.classList.add('lab-dropzone-active');
            });
        });
        ['dragleave', 'drop'].forEach(function (name) {
            drop.addEventListener(name, function () {
                drop.classList.remove('lab-dropzone-active');
            });
        });
        drop.addEventListener('drop', function (event) {
            event.preventDefault();
            if (event.dataTransfer && event.dataTransfer.files.length) {
                input.files = event.dataTransfer.files;
                $('labArchiveDrop').querySelector('em').textContent =
                    event.dataTransfer.files[0].name;
            }
        });
        input.addEventListener('change', function () {
            if (input.files && input.files.length) {
                drop.querySelector('em').textContent = input.files[0].name;
            }
        });
    }

    function importArchive() {
        var input = $('labArchiveFile');
        var message = $('labImportArchiveMessage');
        if (!input.files || !input.files.length) {
            message.textContent = 'Выберите ZIP-архив.';
            return;
        }
        var form = new FormData();
        form.append('archive', input.files[0]);
        form.append('dataset_key', ($('labArchiveDataset').value || '').trim());
        $('labImportArchiveBtn').disabled = true;
        message.textContent = 'Распаковываю и импортирую…';
        postForm(root.dataset.importArchiveUrl, form)
            .then(function (data) {
                if (!data.ok) throw new Error(data.error || 'Не удалось импортировать.');
                var counts = data.counts || {};
                message.textContent = 'Импортировано: задач — ' + (counts.groups || 0) +
                    ', программ — ' + (counts.cases || 0) +
                    ', с метками — ' + (counts.labeled_cases || 0) +
                    ', с правильной программой — ' + (counts.groups_with_reference || 0) +
                    '. Обновляю страницу…';
                setTimeout(function () { window.location.reload(); }, 1200);
            })
            .catch(function (err) {
                message.textContent = err.message;
            })
            .finally(function () {
                $('labImportArchiveBtn').disabled = false;
            });
    }

    function importApi() {
        var message = $('labImportApiMessage');
        var course = Number($('labApiCourse').value || 0);
        if (!course) {
            message.textContent = 'Укажите id курса DL.';
            return;
        }
        var nodes = ($('labApiNodes').value || '').trim();
        var payload = {
            course_id: course,
            folder_node_id: $('labApiFolder').value || null,
            node_ids: nodes ? nodes.split(/[\s,]+/).filter(Boolean) : [],
            extension: $('labApiExtension').value || '.mpc',
            // 0 — все программы без ограничения.
            limit_per_task: Math.max(0, Number($('labApiLimit').value || 0))
        };
        $('labImportApiBtn').disabled = true;
        message.textContent = 'Запрашиваю задачи и посылки из DL…';
        postJson(root.dataset.importApiUrl, payload)
            .then(function (data) {
                if (!data.ok) throw new Error(data.error || 'Не удалось импортировать.');
                var counts = data.counts || {};
                message.textContent = 'Импортировано: задач — ' + (counts.groups || 0) +
                    ', программ — ' + (counts.cases || 0) +
                    ' (без разметки), с правильной программой — ' +
                    (counts.groups_with_reference || 0) + '. Обновляю страницу…';
                setTimeout(function () { window.location.reload(); }, 1200);
            })
            .catch(function (err) {
                message.textContent = err.message;
            })
            .finally(function () {
                $('labImportApiBtn').disabled = false;
            });
    }

    function startRun() {
        var models = Array.prototype.map.call(
            document.querySelectorAll('.lab-model:checked'),
            function (input) { return input.value; }
        );
        if (!models.length) {
            $('labStartMessage').textContent = 'Выберите хотя бы одну модель.';
            return;
        }
        if (!selected.size) {
            $('labStartMessage').textContent = 'Выберите хотя бы один кейс.';
            return;
        }
        $('labStartBtn').disabled = true;
        $('labStartMessage').textContent = 'Запускаю…';
        postJson(root.dataset.startUrl, {
            prompt_id: $('labPrompt').value || null,
            model_keys: models,
            case_ids: Array.from(selected),
            ui_language: $('labUiLanguage').value,
            include_eval_suffix: $('labEvalSuffix').checked,
            pipeline: $('labPipeline').value,
            fixer_mode: $('labFixerMode').value,
            fixer_model_key: $('labFixerModel').value || '',
            max_repair_attempts: Number($('labAttempts').value || 1),
            reference_mode: $('labReferenceMode').value
        }).then(function (data) {
            if (!data.ok) throw new Error(data.error || 'Не удалось запустить прогон.');
            $('labStartMessage').textContent = 'Прогон запущен.';
            openRun(data.run_id);
            refreshRecentRuns();
        }).catch(function (err) {
            $('labStartMessage').textContent = err.message;
        }).finally(function () {
            updateCounter();
        });
    }

    function openRun(runId) {
        currentRunId = runId;
        currentSnapshot = null;
        $('labRunPanel').hidden = false;
        $('labRunId').textContent = runId.slice(0, 8);
        $('labExportLink').href = root.dataset.exportUrl + '?run_id=' + encodeURIComponent(runId);
        $('labRunMessage').textContent = '';
        var detailDialog = $('labDetail');
        if (detailDialog.open) detailDialog.close();
        $('labSummary').querySelector('tbody').innerHTML = '';
        $('labResults').querySelector('tbody').innerHTML = '';
        $('labProgress').hidden = false;
        $('labProgressBar').value = 0;
        $('labProgressText').textContent = 'Загрузка…';
        pollRun();
    }

    function stopPolling() {
        if (pollTimer) {
            clearTimeout(pollTimer);
            pollTimer = null;
        }
    }

    function pollRun() {
        stopPolling();
        if (!currentRunId) return;
        getJson(root.dataset.statusUrl + '?run_id=' + encodeURIComponent(currentRunId))
            .then(function (data) {
                if (!data.ok) throw new Error(data.error || 'Прогон не найден.');
                currentSnapshot = data.snapshot;
                renderSnapshot(currentSnapshot);
                if (currentSnapshot.status === 'running' ||
                    currentSnapshot.status === 'paused') {
                    pollTimer = setTimeout(pollRun, 2000);
                }
            })
            .catch(function (err) {
                $('labRunMessage').textContent = err.message;
            });
    }

    function renderSnapshot(snapshot) {
        var metaParts = [snapshot.prompt_name || 'По умолчанию'];
        if (snapshot.model_titles && snapshot.model_titles.length) {
            metaParts.push(snapshot.model_titles.join(', '));
        }
        metaParts.push(snapshot.case_count + ' кейсов');
        metaParts.push(statusText(snapshot.status));
        if (snapshot.started_at) metaParts.push('начат ' + snapshot.started_at.replace('T', ' ').slice(0, 16));
        $('labRunMeta').textContent = metaParts.join(' · ');

        var progress = snapshot.progress || {};
        var total = progress.total || 0;
        var done = progress.done || 0;
        $('labRunPanel').setAttribute(
            'aria-busy',
            snapshot.status === 'running' || snapshot.status === 'paused' ? 'true' : 'false'
        );
        if (snapshot.status === 'running' || snapshot.status === 'paused') {
            $('labProgress').hidden = false;
            var pct = total ? Math.round(done * 100 / total) : 0;
            $('labProgressBar').value = pct;
            $('labProgressText').textContent = done + ' / ' + total + ' (' + pct + '%)' +
                (progress.errors ? ', ошибок: ' + progress.errors : '') +
                (snapshot.status === 'paused' ? ' — пауза' : '') +
                (snapshot.current_case_ref ? ' · ' + snapshot.current_case_ref : '');
        } else {
            $('labProgress').hidden = (done === 0 && total === 0);
            if (!$('labProgress').hidden) {
                $('labProgressBar').value = 100;
                $('labProgressText').textContent = done + ' / ' + total;
            }
        }
        $('labRunMessage').textContent = snapshot.error_message || snapshot.dl_error || '';
        var active = snapshot.status === 'running' || snapshot.status === 'paused';
        $('labCancelBtn').hidden = !active;
        $('labPauseBtn').hidden = snapshot.status !== 'running';
        $('labResumeBtn').hidden = snapshot.status !== 'paused';

        renderSummary(snapshot.report || {});
        renderCodeStats(snapshot.report || {});
        renderDetectedCodes(snapshot.report || {});
        renderResults(snapshot);
    }

    function statusText(status) {
        return STATUS_LABELS[status] || status;
    }

    function renderSummary(report) {
        var tbody = $('labSummary').querySelector('tbody');
        var models = report.models || [];
        if (!models.length) {
            tbody.innerHTML = '<tr><td colspan="13" class="lab-muted">Пока нет завершённых пар.</td></tr>';
            return;
        }
        tbody.innerHTML = models.map(function (item) {
            var repair = item.repair || {};
            return '<tr>' +
                '<td>' + escapeHtml(item.model_title || item.model_key) + '</td>' +
                '<td>' + item.cases + '</td>' +
                '<td>' + item.errors + '</td>' +
                '<td>' + (item.unscored || 0) + '</td>' +
                '<td>' + item.exact + '</td>' +
                '<td>' + fmtPercent(item.exact_rate) + '</td>' +
                '<td>' + fmtNum(item.precision) + '</td>' +
                '<td>' + fmtNum(item.recall) + '</td>' +
                '<td>' + fmtNum(item.f1) + '</td>' +
                '<td>' + fmtPercent(repair.pass_at_1) + '</td>' +
                '<td>' + fmtPercent(repair.pass_at_n) + '</td>' +
                '<td>' + fmtNum(item.avg_duration, 2) + ' с</td>' +
                '<td>' + item.tokens + '</td>' +
            '</tr>';
        }).join('');
    }

    function renderCodeStats(report) {
        // «Какие ошибки были»: по каждой модели — коды с ожиданием/лишними.
        // Сортировка: сначала самые пропускаемые (missed desc), затем модель код.
        var table = $('labCodeStats');
        if (!table) return;
        var tbody = table.querySelector('tbody');
        var rows = [];
        (report.models || []).forEach(function (model) {
            var perCode = model.per_code || {};
            Object.keys(perCode).forEach(function (code) {
                var stat = perCode[code] || {};
                var expected = stat.expected || 0;
                var extra = stat.extra || 0;
                if (!expected && !extra) return;  // код в прогоне не встречался
                rows.push({
                    model: model.model_title || model.model_key,
                    code: Number(code),
                    label: ERROR_CATALOG[String(code)] || '',
                    expected: expected,
                    found: stat.found || 0,
                    missed: stat.missed || 0,
                    extra: extra,
                    recall: stat.recall
                });
            });
        });
        rows.sort(function (a, b) {
            if (b.missed !== a.missed) return b.missed - a.missed;
            if (a.model !== b.model) return a.model < b.model ? -1 : 1;
            return a.code - b.code;
        });
        if (!rows.length) {
            tbody.innerHTML = '<tr><td colspan="8" class="lab-muted">Нет кодов с ожиданием или лишними (нет разметки / ещё нет пар).</td></tr>';
            return;
        }
        tbody.innerHTML = rows.map(function (row) {
            return '<tr' + (row.missed ? ' class="lab-row-error"' : '') + '>' +
                '<td>' + escapeHtml(row.model) + '</td>' +
                '<td>' + row.code + '</td>' +
                '<td>' + escapeHtml(row.label) + '</td>' +
                '<td>' + row.expected + '</td>' +
                '<td>' + row.found + '</td>' +
                '<td>' + row.missed + '</td>' +
                '<td>' + row.extra + '</td>' +
                '<td>' + fmtPercent(row.recall) + '</td>' +
            '</tr>';
        }).join('');
    }

    function renderDetectedCodes(report) {
        // «Что находили модели»: частота кодов в ответах; работает без
        // разметки (detected_codes в отчёте, есть и у unscored кейсов).
        var table = $('labDetectedCodes');
        if (!table) return;
        var tbody = table.querySelector('tbody');
        var rows = [];
        (report.models || []).forEach(function (model) {
            var detected = model.detected_codes || {};
            var cases = model.cases || 0;
            Object.keys(detected).forEach(function (code) {
                var count = detected[code] || 0;
                if (!count) return;
                rows.push({
                    model: model.model_title || model.model_key,
                    code: Number(code),
                    label: ERROR_CATALOG[String(code)] || '',
                    count: count,
                    share: cases ? count / cases : null
                });
            });
        });
        rows.sort(function (a, b) {
            if (b.count !== a.count) return b.count - a.count;
            if (a.model !== b.model) return a.model < b.model ? -1 : 1;
            return a.code - b.code;
        });
        if (!rows.length) {
            tbody.innerHTML = '<tr><td colspan="5" class="lab-muted">Модели пока не назвали ни одного кода.</td></tr>';
            return;
        }
        tbody.innerHTML = rows.map(function (row) {
            return '<tr>' +
                '<td>' + escapeHtml(row.model) + '</td>' +
                '<td>' + row.code + '</td>' +
                '<td>' + escapeHtml(row.label) + '</td>' +
                '<td>' + row.count + '</td>' +
                '<td>' + fmtPercent(row.share) + '</td>' +
            '</tr>';
        }).join('');
    }

    function renderResults(snapshot) {
        var onlyProblems = $('labOnlyProblems').checked;
        var results = snapshot.results || [];
        var tbody = $('labResults').querySelector('tbody');
        var rows = results.filter(function (item) {
            if (!onlyProblems) return true;
            return item.status !== 'ok' || !item.exact_match;
        });
        if (!rows.length) {
            tbody.innerHTML = '<tr><td colspan="14" class="lab-muted">Нет строк по текущему фильтру.</td></tr>';
            return;
        }
        tbody.innerHTML = rows.map(function (item) {
            if (item.status !== 'ok') {
                return '<tr class="lab-row-error">' +
                    '<td>' + escapeHtml(item.group_name) + ' / ' + escapeHtml(item.case_name) + '</td>' +
                    '<td>' + escapeHtml(item.model_title || item.model_key) + '</td>' +
                    '<td colspan="10">' + escapeHtml(item.error_message || 'Ошибка вызова') + '</td>' +
                    '<td><button type="button" class="lab-btn lab-btn-sm lab-detail-btn" data-result-id="' + item.id + '">Детали</button></td>' +
                '</tr>';
            }
            var exact = item.metrics_status === 'unscored'
                ? '<span class="lab-badge lab-partial">без разметки</span>'
                : (item.exact_match
                    ? '<span class="lab-badge lab-exact">exact</span>'
                    : '<span class="lab-badge lab-partial">partial</span>');
            return '<tr>' +
                '<td>' + escapeHtml(item.group_name) + ' / ' + escapeHtml(item.case_name) + '</td>' +
                '<td>' + escapeHtml(item.model_title || item.model_key) + '</td>' +
                '<td>' + escapeHtml(codesText(item.expected_codes)) + '</td>' +
                '<td>' + escapeHtml(codesText(item.parsed_codes)) + '</td>' +
                '<td>' + escapeHtml(codesText(item.matched_codes)) + '</td>' +
                '<td>' + escapeHtml(codesText(item.missed_codes)) + '</td>' +
                '<td>' + escapeHtml(codesText(item.extra_codes)) + '</td>' +
                '<td>' + exact + '</td>' +
                '<td>' + fmtNum(item.precision) + '</td>' +
                '<td>' + fmtNum(item.recall) + '</td>' +
                '<td>' + fmtNum(item.f1) + '</td>' +
                '<td>' + escapeHtml(item.fix_status || '—') + '</td>' +
                '<td>' + escapeHtml(item.dl_status || '—') + '</td>' +
                '<td><button type="button" class="lab-btn lab-btn-sm lab-detail-btn" data-result-id="' + item.id + '">Детали</button></td>' +
            '</tr>';
        }).join('');
    }

    function showDetail(resultId) {
        getJson(root.dataset.bodyUrl + resultId + '/body/')
            .then(function (data) {
                if (!data.ok) throw new Error(data.error || 'Результат не найден.');
                var r = data.result;
                var dialog = $('labDetail');
                $('labDetailTitle').textContent = r.group_name + ' / ' + r.case_name + ' — ' + r.model_title;
                var metrics = 'Ожидалось: ' + codesText(r.expected_codes) +
                    ' · Найдено: ' + codesText(r.parsed_codes) +
                    ' · Пропущено: ' + codesText(r.missed_codes) +
                    ' · Лишние: ' + codesText(r.extra_codes) +
                    ' · P=' + fmtNum(r.precision) + ' R=' + fmtNum(r.recall) + ' F1=' + fmtNum(r.f1);
                var extra = '';
                if (r.reference_used) {
                    extra += '<div class="lab-muted">Подана правильная программа (' +
                        escapeHtml(r.reference_source || '—') + ').</div>';
                }
                if (r.fix_status && r.fix_status !== 'skipped') {
                    extra += '<h4>Исправленный код (' + escapeHtml(r.fix_status) + ')</h4>' +
                        '<pre>' + escapeHtml(r.fixed_code || r.fix_error || '') + '</pre>';
                }
                if (r.dl_status && r.dl_status !== 'not_run') {
                    extra += '<h4>DL: ' + escapeHtml(r.dl_status) + '</h4>' +
                        '<pre>' + escapeHtml(r.dl_comment || '') + '</pre>';
                }
                $('labDetailBody').innerHTML =
                    '<div class="lab-detail-metrics">' + escapeHtml(metrics) + '</div>' +
                    extra +
                    '<h4>Отправленное сообщение</h4><pre>' + escapeHtml(r.message) + '</pre>' +
                    '<h4>Ответ модели</h4><pre>' + escapeHtml(r.raw_response || r.error_message || '') + '</pre>';
                if (!dialog.open) dialog.showModal();
            })
            .catch(function (err) {
                $('labRunMessage').textContent = err.message;
            });
    }

    function confirmDialog(message, okLabel) {
        return new Promise(function (resolve) {
            var dialog = $('labConfirm');
            $('labConfirmText').textContent = message;
            $('labConfirmOk').textContent = okLabel || 'ОК';
            function onClose() {
                dialog.removeEventListener('close', onClose);
                resolve(dialog.returnValue === 'ok');
            }
            dialog.addEventListener('close', onClose);
            dialog.showModal();
        });
    }

    function cancelRun() {
        if (!currentRunId) return;
        confirmDialog(
            'Прервать прогон? Уже полученные результаты сохранятся.',
            'Прервать'
        ).then(function (ok) {
            if (!ok) return;
            return postJson(root.dataset.cancelUrl, { run_id: currentRunId })
                .then(function (data) {
                    if (!data.ok) throw new Error(data.error || 'Не удалось прервать.');
                    pollRun();
                });
        }).catch(function (err) {
            $('labRunMessage').textContent = err.message;
        });
    }

    function pauseRun() {
        if (!currentRunId) return;
        postJson(root.dataset.pauseUrl, { run_id: currentRunId })
            .then(function (data) {
                if (!data.ok) throw new Error(data.error || 'Не удалось поставить на паузу.');
                pollRun();
            })
            .catch(function (err) {
                $('labRunMessage').textContent = err.message;
            });
    }

    function resumeRun() {
        if (!currentRunId) return;
        postJson(root.dataset.resumeUrl, { run_id: currentRunId })
            .then(function (data) {
                if (!data.ok) throw new Error(data.error || 'Не удалось продолжить.');
                pollRun();
            })
            .catch(function (err) {
                $('labRunMessage').textContent = err.message;
            });
    }

    function refreshRecentRuns() {
        // Лёгкое обновление списка «Процессы»: перезагружаем страницу нельзя —
        // пользователь мог выбрать кейсы. Достаточно добавить строку текущего
        // прогона; полный список обновится при следующем открытии страницы.
        var tbody = $('labRecentRuns').querySelector('tbody');
        if (!currentRunId) return;
        var existing = tbody.querySelector('[data-run-id="' + currentRunId + '"]');
        if (existing) return;
        var empty = tbody.querySelector('.lab-muted');
        if (empty) empty.parentElement.remove();
        var row = document.createElement('tr');
        row.setAttribute('data-run-id', currentRunId);
        row.innerHTML = '<td>только что</td><td>—</td><td>—</td><td>—</td>' +
            '<td><span class="lab-badge lab-status-running">выполняется</span></td>' +
            '<td><button type="button" class="lab-btn lab-btn-sm lab-show-run" data-run-id="' +
            escapeHtml(currentRunId) + '">Открыть</button></td>';
        tbody.insertBefore(row, tbody.firstChild);
    }

    // --- события ----------------------------------------------------------

    document.querySelectorAll('input[name="labSource"]').forEach(function (input) {
        input.addEventListener('change', syncSourcePanels);
    });
    syncSourcePanels();
    var runForm = $('labRunForm');
    if (runForm) {
        // Enter в полях формы не должен перезагружать страницу.
        runForm.addEventListener('submit', function (event) {
            event.preventDefault();
            startRun();
        });
    }
    $('labFilterGroup').addEventListener('change', renderCases);
    $('labFilterStatus').addEventListener('change', renderCases);
    $('labFilterSearch').addEventListener('input', renderCases);
    $('labFilterStatement').addEventListener('change', renderCases);
    $('labCases').addEventListener('change', function (event) {
        var input = event.target;
        if (!input.classList.contains('lab-case-check')) return;
        if (input.checked) selected.add(Number(input.value));
        else selected.delete(Number(input.value));
        updateCounter();
    });
    $('labSelectVisible').addEventListener('click', function () {
        setSelection(visibleCases().map(function (item) { return item.id; }), true);
    });
    $('labClearSelection').addEventListener('click', function () {
        selected.clear();
        renderCases();
    });
    document.querySelectorAll('.lab-model').forEach(function (input) {
        input.addEventListener('change', updateCounter);
    });
    if ($('labSelectAllModels')) {
        $('labSelectAllModels').addEventListener('change', function (event) {
            document.querySelectorAll('.lab-model').forEach(function (input) {
                input.checked = event.target.checked;
            });
            updateCounter();
        });
    }
    bindArchiveDrop();
    $('labImportArchiveBtn').addEventListener('click', importArchive);
    $('labImportApiBtn').addEventListener('click', importApi);
    $('labStartBtn').addEventListener('click', startRun);
    $('labCancelBtn').addEventListener('click', cancelRun);
    $('labPauseBtn').addEventListener('click', pauseRun);
    $('labResumeBtn').addEventListener('click', resumeRun);
    $('labOnlyProblems').addEventListener('change', function () {
        if (currentSnapshot) renderResults(currentSnapshot);
    });
    // Нативный <dialog>: закрытие по Esc и по клику на backdrop.
    $('labDetail').addEventListener('click', function (event) {
        if (event.target === event.currentTarget) event.currentTarget.close();
    });
    $('labResults').addEventListener('click', function (event) {
        var button = event.target.closest('.lab-detail-btn');
        if (button) showDetail(button.dataset.resultId);
    });
    $('labRecentRuns').addEventListener('click', function (event) {
        var button = event.target.closest('.lab-show-run');
        if (button) openRun(button.dataset.runId);
    });

    renderCases();
})();
