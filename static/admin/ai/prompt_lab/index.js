/* Пакетный поиск ошибок: выбор задач → выбор программ → запуск.
 * Без зависимостей; пользовательский/модельный текст экранируется перед
 * вставкой в innerHTML. */
(function () {
    'use strict';

    var root = document.getElementById('promptLab');
    if (!root) return;

    var ERROR_CATALOG = {};
    try {
        var catalogNode = document.getElementById('prompt-lab-error-catalog');
        ERROR_CATALOG = catalogNode ? JSON.parse(catalogNode.textContent) : {};
    } catch (err) {
        ERROR_CATALOG = {};
    }

    var currentRunId = '';
    var pollTimer = null;
    var currentSnapshot = null;

    // Выбор задач и программ.
    var taskSource = 'dl';
    var programSource = 'dl';
    var selectedGroups = [];
    var selectedCases = [];
    var taskArchiveToken = '';
    var programArchiveToken = '';
    var taskDlTree = null;
    var taskArchiveTree = null;
    var taskDbTree = null;
    var programDlTree = null;
    var programArchiveTree = null;
    var programDbTree = null;
    var dbTaskMap = {};
    var dbProgramMap = {};
    var dbCourseTree = null;
    var dbCourseId = 0;
    var courseTreeCache = {};
    var dlProgramMap = {};
    var archiveTaskLeafMap = {};
    var archiveProgramLeafMap = {};
    var programFolderMapping = {};
    var programSourceTouched = false;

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

    function postForm(url, formData) {
        return fetch(url, {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'X-CSRFToken': csrfToken() },
            body: formData
        }).then(parseJsonResponse);
    }

    function getJson(url) {
        return fetch(url, { credentials: 'same-origin' }).then(parseJsonResponse);
    }

    function codesText(codes) {
        if (!codes || !codes.length) return '—';
        return codes.map(function (code) { return 'error_' + code; }).join(', ');
    }

    function fmtNum(value, digits) {
        if (value === null || value === undefined || isNaN(value)) return '—';
        return Number(value).toFixed(digits === undefined ? 1 : digits);
    }

    function fmtPercent(value) {
        if (value === null || value === undefined || isNaN(value)) return '—';
        return (Number(value) * 100).toFixed(1) + '%';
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

    function dlShortLabel(status) {
        if (status === 'passed') return 'Прошёл';
        if (status === 'not_run' || status === 'skipped') return 'Не запускался';
        return 'Не прошёл';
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
        return '<span class="lab-badge lab-tone-' + tone + '"' +
            (title ? ' title="' + escapeHtml(title) + '"' : '') + '>' +
            escapeHtml(label) + '</span>';
    }

    // --- язык и расширение ------------------------------------------------

    function selectedLanguage() {
        var select = $('labLanguage');
        if (!select || !select.value) return null;
        var option = select.options[select.selectedIndex];
        return {
            id: Number(select.value),
            name: option.getAttribute('data-name') || option.textContent,
            extension: option.getAttribute('data-ext') || ''
        };
    }

    function updateExtensionDisplay() {
        var language = selectedLanguage();
        var extension = language ? language.extension : '';
        if ($('labExtension')) $('labExtension').value = extension;
        if ($('labProgramsArchiveExtension')) {
            $('labProgramsArchiveExtension').value = extension;
        }
        return language;
    }

    function requireLanguage(messageId) {
        var language = updateExtensionDisplay();
        if (!language || !language.extension) {
            setMessage(messageId || 'labTasksMessage',
                'Сначала выберите язык программирования.');
            return null;
        }
        return language;
    }

    function setMessage(id, text) {
        var node = $(id);
        if (node) node.textContent = text || '';
    }

    // --- источники шагов ---------------------------------------------------

    function syncTaskPanels() {
        document.querySelectorAll('[data-task-source]').forEach(function (panel) {
            panel.hidden = panel.dataset.taskSource !== taskSource;
        });
    }

    function syncProgramPanels() {
        document.querySelectorAll('[data-program-source]').forEach(function (panel) {
            panel.hidden = panel.dataset.programSource !== programSource;
        });
    }

    function resetTaskSelection() {
        selectedGroups = [];
        selectedCases = [];
        dbTaskMap = {};
        updateSelectionState();
        setMessage('labTasksSummary', 'Задачи не выбраны');
        setMessage('labProgramsSummary', 'Программы не выбраны');
    }

    function resetProgramSelection() {
        selectedCases = [];
        updateSelectionState();
        setMessage('labProgramsSummary', 'Программы не выбраны');
    }

    function buildTreeSelect(container, tree, options) {
        if (!container) return null;
        container.hidden = false;
        return window.DlTreeSelect.init(container, tree, options || {});
    }

    // --- шаг 1: задачи -----------------------------------------------------

    function loadCourseTree(courseId) {
        var id = Number(courseId || 0);
        if (!id) return Promise.reject(new Error('Укажите курс DL.'));
        if (courseTreeCache[id]) return Promise.resolve(courseTreeCache[id]);
        return postJson(root.dataset.treeUrl, { course_id: id }).then(function (data) {
            if (!data.ok) throw new Error(data.message || 'Не удалось загрузить дерево.');
            var payload = { tree: data.tree || [], task_count: data.task_count || 0 };
            courseTreeCache[id] = payload;
            return payload;
        });
    }

    function loadTaskDlTree() {
        var courseId = Number($('labTaskCourse').value || 0);
        if (!courseId) {
            setMessage('labTaskTreeMsg', 'Укажите курс DL.');
            return;
        }
        var button = $('labTaskLoadTreeBtn');
        button.disabled = true;
        setMessage('labTaskTreeMsg', 'Загружаю дерево…');
        postJson(root.dataset.treeUrl, { course_id: courseId })
            .then(function (data) {
                if (!data.ok) throw new Error(data.message || 'Не удалось загрузить дерево.');
                var tree = data.tree || [];
                courseTreeCache[courseId] = {
                    tree: tree,
                    task_count: data.task_count || 0
                };
                taskDlTree = buildTreeSelect($('labTaskDlTree'), tree, {
                    valueKey: 'nodeId',
                    onChange: function () {
                        if (!taskDlTree) return;
                        var info = taskDlTree.count();
                        setMessage('labTaskTreeMsg', info.checked
                            ? 'Выбрано задач: ' + info.checked + ' из ' + info.total
                            : 'Отметьте задачи в дереве.');
                    }
                });
                setMessage('labTaskTreeMsg', 'Задач в курсе: ' + (data.task_count || 0) +
                    '. Раскройте папки и отметьте нужные.' +
                    (data.stale ? ' (дерево из кэша)' : ''));
            })
            .catch(function (err) {
                setMessage('labTaskTreeMsg', err.message);
            })
            .finally(function () {
                button.disabled = false;
            });
    }

    function inspectTaskArchive() {
        var input = $('labTaskArchiveFile');
        var language = requireLanguage();
        if (!language) return;
        if (!input.files || !input.files.length) {
            setMessage('labTasksMessage', 'Выберите ZIP-архив задач.');
            return;
        }
        var form = new FormData();
        form.append('archive', input.files[0]);
        form.append('dataset_key', ($('labTaskArchiveDataset').value || '').trim());
        var button = $('labTaskArchiveInspectBtn');
        button.disabled = true;
        setMessage('labTaskArchiveMsg', 'Разбираю архив…');
        postForm(root.dataset.tasksArchiveInspectUrl, form)
            .then(function (data) {
                if (!data.ok) throw new Error(data.error || 'Не удалось разобрать архив.');
                taskArchiveToken = data.token;
                archiveTaskLeafMap = {};
                collectTaskLeaves(data.tree || []);
                taskArchiveTree = buildTreeSelect($('labTaskArchiveTree'), data.tree || [], {
                    valueKey: 'path',
                    onChange: function () {
                        if (!taskArchiveTree) return;
                        var info = taskArchiveTree.count();
                        setMessage('labTaskArchiveMsg', info.checked
                            ? 'Выбрано задач: ' + info.checked + ' из ' + info.total
                            : 'Отметьте задачи из архива.');
                    }
                });
                setMessage('labTaskArchiveMsg', 'Найдено задач: ' + ((data.counts || {}).tasks || 0) +
                    '. Задача — .txt со ссылкой в первой строке.');
            })
            .catch(function (err) {
                setMessage('labTaskArchiveMsg', err.message);
            })
            .finally(function () {
                button.disabled = false;
            });
    }

    function collectTaskLeaves(nodes) {
        (nodes || []).forEach(function (node) {
            if (node.is_folder || node.isFolder) {
                collectTaskLeaves(node.children || []);
            } else if (node.kind === 'task') {
                archiveTaskLeafMap[node.path] = node;
            }
        });
    }

    function searchDbTasks() {
        var language = updateExtensionDisplay();
        var button = $('labTaskDbSearchBtn');
        button.disabled = true;
        setMessage('labTaskDbMsg', 'Ищу задачи…');
        postJson(root.dataset.tasksDbUrl, {
            language_id: language ? language.id : null,
            dataset: $('labTaskDbDataset').value || '',
            query: ($('labTaskDbQuery').value || '').trim(),
            has_statement: $('labTaskDbStatement').checked,
            has_reference: $('labTaskDbReference').checked
        }).then(function (data) {
            if (!data.ok) throw new Error(data.error || 'Не удалось найти задачи.');
            dbTaskMap = {};
            (data.groups || []).forEach(function (group) { dbTaskMap[group.id] = group; });
            var tree = treeFromTasks(data.groups || []);
            taskDbTree = buildTreeSelect($('labTaskDbTree'), tree, {
                valueKey: 'nodeId',
                onChange: function () {
                    if (!taskDbTree) return;
                    var info = taskDbTree.count();
                    setMessage('labTaskDbMsg', info.checked
                        ? 'Выбрано задач: ' + info.checked + ' из ' + info.total
                        : 'Отметьте задачи из базы.');
                }
            });
            setMessage('labTaskDbMsg', 'Найдено задач: ' + (data.total || 0) +
                (data.truncated ? ' (показаны первые ' + (data.groups || []).length + ')' : '') +
                '.');
        }).catch(function (err) {
            setMessage('labTaskDbMsg', err.message);
        }).finally(function () {
            button.disabled = false;
        });
    }

    function treeFromTasks(groups) {
        var buckets = {};
        var order = [];
        (groups || []).forEach(function (group) {
            var key = group.dataset || 'Без датасета';
            if (!buckets[key]) {
                buckets[key] = { name: key, isFolder: true, nodeId: key, children: [] };
                order.push(key);
            }
            buckets[key].children.push({
                nodeId: group.id,
                name: group.name + ' · ' + (group.cases_count || 0) + ' прогр.',
                isFolder: false
            });
        });
        return order.map(function (key) { return buckets[key]; });
    }

    function confirmTasks() {
        var language = null;
        if (taskSource !== 'db') {
            language = requireLanguage();
            if (!language) return;
        }
        var message = $('labTasksMessage');
        message.textContent = 'Сохраняю выбранные задачи…';
        var request;
        if (taskSource === 'dl') {
            var nodeIds = taskDlTree ? taskDlTree.selectedIds() : [];
            if (!nodeIds.length) {
                message.textContent = 'Отметьте задачи в дереве DL.';
                return;
            }
            request = postJson(root.dataset.tasksDlUrl, {
                course_id: Number($('labTaskCourse').value || 0),
                node_ids: nodeIds,
                language_id: language.id
            });
        } else if (taskSource === 'archive') {
            var paths = taskArchiveTree ? taskArchiveTree.selectedValues() : [];
            if (!taskArchiveToken || !paths.length) {
                message.textContent = 'Разберите архив и отметьте задачи.';
                return;
            }
            request = postJson(root.dataset.tasksArchiveImportUrl, {
                token: taskArchiveToken,
                paths: paths,
                language_id: language.id
            });
        } else {
            var ids = taskDbTree ? taskDbTree.selectedIds() : [];
            var groups = ids.map(function (id) { return dbTaskMap[id]; }).filter(Boolean);
            if (!groups.length) {
                message.textContent = 'Отметьте задачи из базы.';
                return;
            }
            selectedGroups = groups;
            afterTasksConfirmed();
            message.textContent = 'Выбрано задач: ' + selectedGroups.length + '.';
            return;
        }
        request.then(function (data) {
            if (!data.ok) throw new Error(data.error || 'Не удалось сохранить задачи.');
            selectedGroups = data.groups || [];
            var errors = data.errors || [];
            afterTasksConfirmed();
            if (errors.length) {
                message.textContent = 'Задачи сохранены, но часть не загрузилась: ' +
                    errors.length + '. Первая ошибка: ' + (errors[0].error || '—');
            } else {
                message.textContent = 'Задачи сохранены: ' + selectedGroups.length + '.';
            }
        }).catch(function (err) {
            message.textContent = err.message;
        });
    }

    function afterTasksConfirmed() {
        resetProgramSelection();
        var courseIds = {};
        selectedGroups.forEach(function (group) {
            if (group.dl_course_id) courseIds[group.dl_course_id] = true;
        });
        var ids = Object.keys(courseIds);
        if ($('labProgramsDbCourse')) {
            $('labProgramsDbCourse').value = ids.length === 1 ? ids[0] : '';
        }
        dbCourseTree = null;
        dbCourseId = 0;
        setMessage('labTasksSummary', 'Выбрано задач: ' + selectedGroups.length);
        if (!programSourceTouched) {
            programSource = taskSource;
            syncProgramPanels();
            document.querySelectorAll('input[name="labProgramSource"]').forEach(function (input) {
                input.checked = input.value === programSource;
            });
        }
        $('labProgramsStep').scrollIntoView({ behavior: 'smooth', block: 'start' });
        updateSelectionState();
    }

    // --- шаг 2: программы --------------------------------------------------

    function caseLeaf(item) {
        return {
            nodeId: item.id,
            name: item.name +
                (item.labels_status === 'unknown' ? ' · без разметки' : '') +
                (item.codes && item.codes.length
                    ? ' · ' + codesText(item.codes) : ''),
            isFolder: false
        };
    }

    function programEntries(items, leafBuilder) {
        return (items || []).map(function (item, index) {
            return {
                group_id: item.group_id,
                group_name: item.group || item.group_name || 'Задача',
                leaf: leafBuilder(item, index)
            };
        });
    }

    function buildGroupedProgramTree(entries) {
        var buckets = {};
        var order = [];
        entries.forEach(function (entry) {
            var key = String(entry.group_id);
            if (!buckets[key]) {
                buckets[key] = {
                    name: entry.group_name,
                    isFolder: true,
                    nodeId: key,
                    children: []
                };
                order.push(key);
            }
            buckets[key].children.push(entry.leaf);
        });
        return order.map(function (key) { return buckets[key]; });
    }

    function selectedDlCourseIds() {
        var ids = {};
        selectedGroups.forEach(function (group) {
            if (group.dl_course_id && group.dl_node_id) {
                ids[group.dl_course_id] = true;
            }
        });
        return Object.keys(ids);
    }

    function loadSelectedCourseTree() {
        var ids = selectedDlCourseIds();
        if (ids.length !== 1) return Promise.resolve(null);
        return loadCourseTree(ids[0])
            .then(function (payload) { return payload.tree || []; })
            .catch(function () { return null; });
    }

    function resolveDbCourseId() {
        var value = Number(($('labProgramsDbCourse') || {}).value || 0);
        if (value) return value;
        var ids = {};
        selectedGroups.forEach(function (group) {
            if (group.dl_course_id) ids[group.dl_course_id] = true;
        });
        var keys = Object.keys(ids);
        if (keys.length === 1) {
            $('labProgramsDbCourse').value = keys[0];
            return Number(keys[0]);
        }
        return 0;
    }

    function loadDbCourseTree() {
        var course = resolveDbCourseId();
        if (!course) {
            setMessage('labProgramsDbCourseMsg',
                'Укажите courseId: у выбранных задач нет одного общего курса.');
            return Promise.resolve(false);
        }
        if (dbCourseTree && dbCourseId === course) return Promise.resolve(true);
        setMessage('labProgramsDbCourseMsg', 'Загружаю дерево курса…');
        return loadCourseTree(course)
            .then(function (payload) {
                dbCourseTree = payload.tree;
                dbCourseId = course;
                setMessage('labProgramsDbCourseMsg', 'Задач в курсе: ' +
                    (payload.task_count || 0) +
                    '. Программы будут разложены по папкам задач.');
                return true;
            })
            .catch(function (err) {
                dbCourseTree = null;
                dbCourseId = 0;
                setMessage('labProgramsDbCourseMsg', err.message);
                return false;
            });
    }

    function buildCourseProgramsTree(entries, courseTree, emptyLabel, emptyReason) {
        var nodeByGroup = {};
        selectedGroups.forEach(function (group) {
            if (group.dl_node_id) nodeByGroup[group.id] = String(group.dl_node_id);
        });
        var byNode = {};
        var unbound = [];
        entries.forEach(function (entry) {
            var nodeId = nodeByGroup[entry.group_id];
            if (nodeId) {
                if (!byNode[nodeId]) byNode[nodeId] = [];
                byNode[nodeId].push(entry);
            } else {
                unbound.push(entry);
            }
        });

        function transform(nodes) {
            return (nodes || []).map(function (node) {
                if (node.isFolder || node.is_folder) {
                    return {
                        name: node.name || '(папка)',
                        isFolder: true,
                        children: transform(node.children || [])
                    };
                }
                var nodeEntries = byNode[String(node.nodeId)] || [];
                if (nodeEntries.length) {
                    // Задача становится раскрываемой папкой с программами.
                    return {
                        name: node.name || ('Задача ' + node.nodeId),
                        isFolder: true,
                        children: nodeEntries.map(function (entry) { return entry.leaf; })
                    };
                }
                return {
                    name: (node.name || ('Задача ' + node.nodeId)) + ' · ' + emptyLabel,
                    isFolder: false,
                    nodeId: 'empty-' + node.nodeId,
                    disabled: true,
                    disabled_reason: emptyReason
                };
            });
        }

        var tree = transform(courseTree || []);
        if (unbound.length) {
            tree.push({
                name: 'Без привязки к курсу',
                isFolder: true,
                children: unbound.map(function (entry) { return entry.leaf; })
            });
        }
        return tree;
    }

    function fetchDlPrograms() {
        var language = requireLanguage('labProgramsMessage');
        if (!language) return;
        if (!selectedGroups.length) {
            setMessage('labProgramsMessage', 'Сначала подтвердите задачи на шаге 1.');
            return;
        }
        var groupIds = selectedGroups
            .filter(function (group) { return group.dl_node_id; })
            .map(function (group) { return group.id; });
        if (!groupIds.length) {
            setMessage('labProgramsMessage', 'У выбранных задач нет nid/cid DL — программы из DL недоступны.');
            return;
        }
        var button = $('labProgramsDlFetchBtn');
        button.disabled = true;
        setMessage('labProgramsDlMsg', 'Запрашиваю программы из DL…');
        postJson(root.dataset.programsDlFetchUrl, {
            group_ids: groupIds,
            extension: language.extension,
            limit_per_task: Math.max(0, Number($('labProgramLimit').value || 0))
        }).then(function (data) {
            if (!data.ok) throw new Error(data.error || 'Не удалось получить программы.');
            dlProgramMap = {};
            var entries = [];
            (data.programs || []).forEach(function (program, index) {
                dlProgramMap[index] = program;
                entries.push({
                    group_id: program.group_id,
                    group_name: program.group_name || 'Задача',
                    leaf: {
                        nodeId: index,
                        name: program.name + (program.queue_id ? ' · очередь ' + program.queue_id : ''),
                        isFolder: false
                    }
                });
            });
            return loadSelectedCourseTree().then(function (courseTree) {
                var tree = courseTree
                    ? buildCourseProgramsTree(
                        entries, courseTree, 'нет программ', 'Нет программ этой задачи'
                    )
                    : buildGroupedProgramTree(entries);
                programDlTree = buildTreeSelect($('labProgramsDlTree'), tree, {
                    valueKey: 'nodeId',
                    onChange: function () {
                        if (!programDlTree) return;
                        var info = programDlTree.count();
                        setMessage('labProgramsDlMsg', info.checked
                            ? 'Выбрано программ: ' + info.checked + ' из ' + info.total
                            : 'Отметьте программы.');
                    }
                });
                var errors = data.errors || [];
                setMessage('labProgramsDlMsg', 'Получено программ: ' + (data.programs || []).length +
                    (errors.length ? '. Ошибок по задачам: ' + errors.length : '') + '.');
            });
        }).catch(function (err) {
            setMessage('labProgramsDlMsg', err.message);
        }).finally(function () {
            button.disabled = false;
        });
    }

    function confirmDlPrograms() {
        var language = requireLanguage('labProgramsMessage');
        if (!language) return;
        var indexes = programDlTree ? programDlTree.selectedValues().map(Number) : [];
        var programs = indexes.map(function (index) { return dlProgramMap[index]; }).filter(Boolean);
        if (!programs.length) {
            setMessage('labProgramsMessage', 'Отметьте программы из DL.');
            return;
        }
        savePrograms(root.dataset.programsDlImportUrl, {
            programs: programs,
            language_id: language.id
        });
    }

    function inspectProgramArchive() {
        var language = requireLanguage('labProgramsMessage');
        if (!language) return;
        var input = $('labProgramsArchiveFile');
        if (!input.files || !input.files.length) {
            setMessage('labProgramsMessage', 'Выберите ZIP-архив программ.');
            return;
        }
        var form = new FormData();
        form.append('archive', input.files[0]);
        form.append('extension', language.extension);
        form.append('group_ids', JSON.stringify(selectedGroups.map(function (group) {
            return group.id;
        })));
        var button = $('labProgramsArchiveInspectBtn');
        button.disabled = true;
        setMessage('labProgramsArchiveMsg', 'Разбираю архив…');
        postForm(root.dataset.programsArchiveInspectUrl, form)
            .then(function (data) {
                if (!data.ok) throw new Error(data.error || 'Не удалось разобрать архив.');
                programArchiveToken = data.token;
                archiveProgramLeafMap = {};
                programFolderMapping = {};
                collectProgramLeaves(data.tree || []);
                programArchiveTree = buildTreeSelect($('labProgramsArchiveTree'), data.tree || [], {
                    valueKey: 'path',
                    onChange: function () {
                        if (!programArchiveTree) return;
                        var info = programArchiveTree.count();
                        setMessage('labProgramsArchiveMsg', info.checked
                            ? 'Выбрано программ: ' + info.checked + ' из ' + info.total
                            : 'Отметьте программы из архива.');
                    }
                });
                renderProgramMapping(data.tree || []);
                setMessage('labProgramsArchiveMsg', 'Файлов с расширением ' +
                    language.extension + ': ' + ((data.counts || {}).files || 0) + '.');
            })
            .catch(function (err) {
                setMessage('labProgramsArchiveMsg', err.message);
            })
            .finally(function () {
                button.disabled = false;
            });
    }

    function collectProgramLeaves(nodes) {
        (nodes || []).forEach(function (node) {
            if (node.is_folder || node.isFolder) {
                collectProgramLeaves(node.children || []);
            } else if (node.kind === 'program') {
                archiveProgramLeafMap[node.path] = node;
            }
        });
    }

    function renderProgramMapping(tree) {
        var panel = $('labProgramsMapping');
        if (!panel) return;
        var folders = {};
        Object.keys(archiveProgramLeafMap).forEach(function (path) {
            var leaf = archiveProgramLeafMap[path];
            var folder = leaf.folder_path || '';
            if (!folders[folder]) folders[folder] = leaf;
        });
        var folderKeys = Object.keys(folders).sort();
        if (!folderKeys.length) {
            panel.hidden = true;
            panel.innerHTML = '';
            return;
        }
        var rows = ['<h3 class="lab-subhead">Куда отнести программы из архива</h3>'];
        folderKeys.forEach(function (folder) {
            var leaf = folders[folder];
            var suggested = leaf.suggested_group_id || '';
            programFolderMapping[folder] = suggested ? Number(suggested) : null;
            var options = ['<option value="">— выберите задачу —</option>'].concat(
                selectedGroups.map(function (group) {
                    var selected = String(group.id) === String(suggested) ? ' selected' : '';
                    return '<option value="' + group.id + '"' + selected + '>' +
                        escapeHtml(group.name) + '</option>';
                })
            );
            rows.push(
                '<label class="lab-field lab-map-row">' +
                '<span>' + (folder ? 'Папка «' + escapeHtml(folder) + '»' : 'Корень архива') + '</span>' +
                '<select class="lab-map-select" data-folder="' + escapeHtml(folder) + '">' +
                options.join('') + '</select></label>'
            );
        });
        panel.innerHTML = rows.join('');
        panel.hidden = false;
        panel.querySelectorAll('.lab-map-select').forEach(function (select) {
            select.addEventListener('change', function () {
                programFolderMapping[select.dataset.folder] = select.value
                    ? Number(select.value) : null;
            });
        });
    }

    function confirmArchivePrograms() {
        var language = requireLanguage('labProgramsMessage');
        if (!language) return;
        var paths = programArchiveTree ? programArchiveTree.selectedValues() : [];
        if (!programArchiveToken || !paths.length) {
            setMessage('labProgramsMessage', 'Разберите архив и отметьте программы.');
            return;
        }
        var selections = [];
        var missing = {};
        paths.forEach(function (path) {
            var leaf = archiveProgramLeafMap[path];
            if (!leaf) return;
            var folder = leaf.folder_path || '';
            var groupId = programFolderMapping[folder] || leaf.suggested_group_id;
            if (!groupId) {
                missing[folder] = true;
                return;
            }
            selections.push({ path: path, group_id: Number(groupId) });
        });
        var missingFolders = Object.keys(missing);
        if (missingFolders.length) {
            setMessage('labProgramsMessage', 'Укажите задачу для папки: ' +
                missingFolders.map(function (folder) {
                    return folder || 'корень архива';
                }).join(', '));
            return;
        }
        savePrograms(root.dataset.programsArchiveImportUrl, {
            token: programArchiveToken,
            selections: selections,
            language_id: language.id
        });
    }

    function searchDbPrograms() {
        var language = updateExtensionDisplay();
        if (!selectedGroups.length) {
            setMessage('labProgramsMessage', 'Сначала подтвердите задачи на шаге 1.');
            return;
        }
        var button = $('labProgramsDbSearchBtn');
        button.disabled = true;
        setMessage('labProgramsDbMsg', 'Ищу программы…');
        var course = resolveDbCourseId();
        var treeReady = course ? loadDbCourseTree() : Promise.resolve(false);
        treeReady.then(function () {
            return postJson(root.dataset.programsDbUrl, {
                group_ids: selectedGroups.map(function (group) { return group.id; }),
                language_id: language ? language.id : null,
                status: $('labProgramsDbStatus').value || '',
                labels_status: $('labProgramsDbLabels').value || '',
                baseline_status: $('labProgramsDbBaseline').value || '',
                code: $('labProgramsDbCode').value || null,
                query: ($('labProgramsDbQuery').value || '').trim()
            });
        }).then(function (data) {
            if (!data.ok) throw new Error(data.error || 'Не удалось найти программы.');
            dbProgramMap = {};
            (data.cases || []).forEach(function (item) { dbProgramMap[item.id] = item; });
            var entries = programEntries(data.cases || [], caseLeaf);
            var tree = (dbCourseTree && dbCourseId)
                ? buildCourseProgramsTree(
                    entries, dbCourseTree,
                    'нет программ в базе', 'В базе нет программ этой задачи'
                )
                : buildGroupedProgramTree(entries);
            programDbTree = buildTreeSelect($('labProgramsDbTree'), tree, {
                valueKey: 'nodeId',
                onChange: function () {
                    if (!programDbTree) return;
                    var info = programDbTree.count();
                    setMessage('labProgramsDbMsg', info.checked
                        ? 'Выбрано программ: ' + info.checked + ' из ' + info.total
                        : 'Отметьте программы из базы.');
                }
            });
            var labeled = (data.cases || []).filter(function (item) {
                return item.labels_status !== 'unknown';
            }).length;
            setMessage('labProgramsDbMsg', 'Найдено программ: ' + (data.total || 0) +
                ', с разметкой среди показанных: ' + labeled +
                ' из ' + (data.cases || []).length +
                (data.truncated ? ' (показаны первые ' + (data.cases || []).length + ')' : '') +
                '. ' + ((dbCourseTree && dbCourseId)
                    ? 'Показано полное дерево курса ' + dbCourseId + '.'
                    : 'Дерево курса не загружено — показаны группы задач.') +
                ' Без разметки точность/полнота не считаются.');
        }).catch(function (err) {
            setMessage('labProgramsDbMsg', err.message);
        }).finally(function () {
            button.disabled = false;
        });
    }

    function confirmDbPrograms() {
        var ids = programDbTree ? programDbTree.selectedIds() : [];
        var cases = ids.map(function (id) { return dbProgramMap[id]; }).filter(Boolean);
        if (!cases.length) {
            setMessage('labProgramsMessage', 'Отметьте программы из базы.');
            return;
        }
        selectedCases = cases;
        afterProgramsConfirmed();
        setMessage('labProgramsMessage', 'Выбрано программ: ' + selectedCases.length + '.');
    }

    function savePrograms(url, payload) {
        var message = $('labProgramsMessage');
        message.textContent = 'Сохраняю выбранные программы…';
        postJson(url, payload).then(function (data) {
            if (!data.ok) throw new Error(data.error || 'Не удалось сохранить программы.');
            selectedCases = data.cases || [];
            afterProgramsConfirmed();
            message.textContent = 'Программы сохранены: ' + selectedCases.length + '.';
        }).catch(function (err) {
            message.textContent = err.message;
        });
    }

    function afterProgramsConfirmed() {
        setMessage('labProgramsSummary', 'Выбрано программ: ' + selectedCases.length);
        updateSelectionState();
        $('labRunForm').querySelector('#labPrompt').scrollIntoView({
            behavior: 'smooth', block: 'start'
        });
    }

    function updateSelectionState() {
        var count = selectedCases.length;
        var models = selectedModelKeys();
        if ($('labProgramsCounter')) {
            $('labProgramsCounter').textContent = 'выбрано: ' + count;
        }
        if ($('labProgramsSummary')) {
            $('labProgramsSummary').textContent = count
                ? 'Выбрано программ: ' + count
                : 'Программы не выбраны';
        }
        if ($('labSelectionSummary')) {
            $('labSelectionSummary').textContent = count
                ? 'Выбрано программ: ' + count + ' · моделей: ' + models.length
                : 'Ничего не выбрано';
        }
        if ($('labModelCount')) {
            $('labModelCount').textContent = 'выбрано моделей: ' + models.length;
        }
        var allModels = document.querySelectorAll('.lab-model');
        if ($('labSelectAllModels')) {
            $('labSelectAllModels').checked = models.length > 0 && models.length === allModels.length;
            $('labSelectAllModels').indeterminate = models.length > 0 && models.length < allModels.length;
        }
        var warning = $('labCostWarning');
        if (warning) {
            warning.hidden = count <= 20;
            if (count > 20) {
                warning.textContent = 'Внимание: ' + count + ' программ × ' +
                    Math.max(models.length, 1) + ' модель(ей) = ' +
                    (count * Math.max(models.length, 1)) +
                    ' вызовов модели. Это долго и тратит токены.';
            }
        }
        if ($('labStartBtn')) {
            $('labStartBtn').disabled = count === 0 || models.length === 0;
        }
    }

    function selectedModelKeys() {
        return Array.prototype.map.call(
            document.querySelectorAll('.lab-model:checked'),
            function (input) { return input.value; }
        );
    }

    // --- запуск и статус --------------------------------------------------

    function syncRepairOptions() {
        // Конвейер всегда detect_repair_test; настраивается только фиксер.
        var fixedModel = $('labFixerMode').value === 'fixed_model';
        if ($('labFixerModelField')) $('labFixerModelField').hidden = !fixedModel;
    }

    function startRun() {
        var models = selectedModelKeys();
        if (!models.length) {
            setMessage('labStartMessage', 'Выберите хотя бы одну модель.');
            return;
        }
        if (!selectedCases.length) {
            setMessage('labStartMessage', 'Сначала подтвердите программы на шаге 2.');
            return;
        }
        $('labStartBtn').disabled = true;
        setMessage('labStartMessage', 'Запускаю…');
        postJson(root.dataset.startUrl, {
            run_name: ($('labRunName').value || '').trim(),
            prompt_id: $('labPrompt').value || null,
            model_keys: models,
            case_ids: selectedCases.map(function (item) { return item.id; }),
            fixer_mode: $('labFixerMode').value,
            fixer_model_key: $('labFixerModel').value || '',
            max_repair_attempts: Number($('labAttempts').value || 1),
            reference_mode: $('labReferenceMode').value
        }).then(function (data) {
            if (!data.ok) throw new Error(data.error || 'Не удалось запустить прогон.');
            setMessage('labStartMessage', 'Прогон запущен.');
            openRun(data.run_id);
            refreshRecentRuns();
        }).catch(function (err) {
            setMessage('labStartMessage', err.message);
        }).finally(function () {
            updateSelectionState();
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
        var metaParts = [snapshot.run_name || snapshot.prompt_name || 'По умолчанию'];
        if (snapshot.model_titles && snapshot.model_titles.length) {
            metaParts.push(snapshot.model_titles.join(', '));
        }
        if (snapshot.language_name || snapshot.topic_name) {
            metaParts.push((snapshot.language_name || '—') + ' · ' +
                (snapshot.topic_name || 'Без темы'));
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
        var models = report.models || [];
        var overall = report.overall || {};
        var note = $('labReportNote');
        if (note) {
            note.textContent = (overall.unscored || overall.invalid)
                ? 'Без разметки ошибок: ' + (overall.unscored || 0) +
                  ' · не ошибочных (прошли DL): ' + (overall.invalid || 0) +
                  '. Для кейсов без error_N.txt точность, полнота и «точных ответов» ' +
                  'не считаются (в таблице «—») — видны только коды, которые называла ' +
                  'модель. «Прошло DL» считается отдельно и от разметки не зависит.'
                : '';
        }
        var tbody = $('labSummary').querySelector('tbody');
        if (!models.length) {
            tbody.innerHTML = '<tr><td colspan="8" class="lab-muted">Пока нет завершённых пар.</td></tr>';
        } else {
            tbody.innerHTML = models.map(function (item) {
                var repair = item.repair || {};
                return '<tr>' +
                    '<td>' + escapeHtml(item.model_title || item.model_key) + '</td>' +
                    '<td>' + (item.total_cases != null ? item.total_cases : item.cases) + '</td>' +
                    '<td>' + item.errors + '</td>' +
                    '<td>' + (item.invalid || 0) + '</td>' +
                    '<td>' + (item.exact == null ? '—' : item.exact) + '</td>' +
                    '<td>' + fmtNum(item.precision) + '</td>' +
                    '<td>' + fmtNum(item.recall) + '</td>' +
                    '<td>' + fmtPercent(repair.pass_at_1) + '</td>' +
                '</tr>';
            }).join('');
        }

        var detailsBody = $('labSummaryDetails') ? $('labSummaryDetails').querySelector('tbody') : null;
        if (!detailsBody) return;
        if (!models.length) {
            detailsBody.innerHTML = '<tr><td colspan="7" class="lab-muted">Пока нет завершённых пар.</td></tr>';
            return;
        }
        detailsBody.innerHTML = models.map(function (item) {
            var repair = item.repair || {};
            return '<tr>' +
                '<td>' + escapeHtml(item.model_title || item.model_key) + '</td>' +
                '<td>' + (item.unscored || 0) + '</td>' +
                '<td>' + fmtPercent(item.exact_rate) + '</td>' +
                '<td>' + fmtNum(item.f1) + '</td>' +
                '<td>' + fmtPercent(repair.pass_at_n) + '</td>' +
                '<td>' + fmtNum(item.avg_duration, 2) + ' с</td>' +
                '<td>' + item.tokens + '</td>' +
            '</tr>';
        }).join('');
    }

    function renderCodeStats(report) {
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
                if (!expected && !extra) return;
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
            tbody.innerHTML = '<tr><td colspan="8" class="lab-muted">Пока нечего показать: нет разметки или ещё нет завершённых пар.</td></tr>';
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
        var table = $('labDetectedCodes');
        if (!table) return;
        var tbody = table.querySelector('tbody');
        var rows = [];
        (report.models || []).forEach(function (model) {
            var detected = model.detected_codes || {};
            // Доля ответов считается от ВСЕХ пар модели, включая кейсы без
            // разметки (иначе на DL-импорте всегда «—»).
            var cases = model.total_cases || model.cases || 0;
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

    function detailButton(item) {
        return '<button type="button" class="lab-btn lab-btn-sm lab-detail-btn" data-result-id="' +
            item.id + '">Детали</button>';
    }

    function renderResults(snapshot) {
        var results = snapshot.results || [];
        var tbody = $('labResults').querySelector('tbody');
        if (!results.length) {
            tbody.innerHTML = '<tr><td colspan="7" class="lab-muted">Результатов пока нет.</td></tr>';
            return;
        }
        tbody.innerHTML = results.map(function (item) {
            var caseCell = escapeHtml(item.group_name) + ' / ' + escapeHtml(item.case_name);
            var modelCell = escapeHtml(item.model_title || item.model_key);
            var sentCell = escapeHtml(fmtSent(item.sent_at));
            var detailCell = '<td class="lab-detail-cell">' + detailButton(item) + '</td>';

            if (item.status !== 'ok') {
                return '<tr class="lab-row-error">' +
                    '<td>' + caseCell + '</td>' +
                    '<td>' + modelCell + '</td>' +
                    '<td class="lab-sent">' + sentCell + '</td>' +
                    '<td class="lab-errors-count">—</td>' +
                    '<td>' + escapeHtml(item.error_message || 'Ошибка вызова') + '</td>' +
                    '<td>—</td>' +
                    detailCell +
                '</tr>';
            }
            if (item.metrics_status === 'invalid') {
                return '<tr class="lab-row-invalid">' +
                    '<td>' + caseCell + '</td>' +
                    '<td>' + modelCell + '</td>' +
                    '<td class="lab-sent">' + sentCell + '</td>' +
                    '<td class="lab-errors-count">—</td>' +
                    '<td>Модель не вызывалась</td>' +
                    '<td>' + toneBadge('neutral', 'Прошёл') + '</td>' +
                    detailCell +
                '</tr>';
            }

            var errorsCount = (item.parsed_codes || []).length;
            var fixBadge = toneBadge(toneForFix(item.fix_status),
                item.fix_status_display || '—');
            var fixNote = shortText(item.fix_error, 80);
            return '<tr>' +
                '<td>' + caseCell + '</td>' +
                '<td>' + modelCell + '</td>' +
                '<td class="lab-sent">' + sentCell + '</td>' +
                '<td class="lab-errors-count">' + errorsCount + '</td>' +
                '<td>' + fixBadge +
                    (fixNote ? ' <span class="lab-muted">' + escapeHtml(fixNote) + '</span>' : '') +
                '</td>' +
                '<td>' + toneBadge(toneForDl(item.dl_status),
                    dlShortLabel(item.dl_status)) + '</td>' +
                detailCell +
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
                var original = r.original_code || '';
                var fixed = r.fixed_code || '';
                if (!fixed) {
                    fixed = r.metrics_status === 'invalid'
                        ? 'Модель не вызывалась: исходная программа прошла DL.'
                        : (r.fix_error ? 'Ошибка фиксера: ' + r.fix_error : 'Не исправлялась');
                }
                $('labDetailBody').innerHTML =
                    '<div class="lab-compare">' +
                        '<div><h4>Неправильная программа</h4><pre>' +
                            escapeHtml(original || '—') + '</pre></div>' +
                        '<div><h4>Программа после исправления</h4><pre>' +
                            escapeHtml(fixed) + '</pre></div>' +
                    '</div>' +
                    '<h4>Ответ модели (ошибка)</h4><pre>' +
                        escapeHtml(r.raw_response || r.error_message || '—') + '</pre>' +
                    '<h4>Полный запрос для модели</h4><pre>' +
                        escapeHtml(r.message || '—') + '</pre>';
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
        var tbody = $('labRecentRuns').querySelector('tbody');
        if (!currentRunId) return;
        var existing = tbody.querySelector('[data-run-id="' + currentRunId + '"]');
        if (existing) return;
        var empty = tbody.querySelector('.lab-muted');
        if (empty) empty.parentElement.remove();
        var row = document.createElement('tr');
        row.setAttribute('data-run-id', currentRunId);
        row.innerHTML = '<td>только что</td><td>—</td><td>—</td><td>—</td>' +
            '<td>—</td><td>—</td>' +
            '<td><span class="lab-badge lab-status-running">выполняется</span></td>' +
            '<td><button type="button" class="lab-btn lab-btn-sm lab-show-run" data-run-id="' +
            escapeHtml(currentRunId) + '">Открыть</button></td>';
        tbody.insertBefore(row, tbody.firstChild);
    }

    // --- события ----------------------------------------------------------

    $('labLanguage').addEventListener('change', function () {
        updateExtensionDisplay();
        resetTaskSelection();
        resetProgramSelection();
        taskArchiveToken = '';
        programArchiveToken = '';
        if (taskArchiveTree) { $('labTaskArchiveTree').innerHTML = ''; $('labTaskArchiveTree').hidden = true; }
        if (programArchiveTree) { $('labProgramsArchiveTree').innerHTML = ''; $('labProgramsArchiveTree').hidden = true; }
        if ($('labProgramsMapping')) { $('labProgramsMapping').innerHTML = ''; $('labProgramsMapping').hidden = true; }
    });
    updateExtensionDisplay();

    document.querySelectorAll('input[name="labTaskSource"]').forEach(function (input) {
        input.addEventListener('change', function () {
            taskSource = input.value;
            syncTaskPanels();
            resetTaskSelection();
        });
    });
    document.querySelectorAll('input[name="labProgramSource"]').forEach(function (input) {
        input.addEventListener('change', function () {
            programSource = input.value;
            programSourceTouched = true;
            syncProgramPanels();
            resetProgramSelection();
        });
    });
    syncTaskPanels();
    syncProgramPanels();

    var runForm = $('labRunForm');
    if (runForm) {
        runForm.addEventListener('submit', function (event) {
            event.preventDefault();
            startRun();
        });
    }

    $('labTaskLoadTreeBtn').addEventListener('click', loadTaskDlTree);
    $('labTaskArchiveInspectBtn').addEventListener('click', inspectTaskArchive);
    $('labTaskDbSearchBtn').addEventListener('click', searchDbTasks);
    $('labConfirmTasksBtn').addEventListener('click', confirmTasks);

    $('labProgramsDlFetchBtn').addEventListener('click', fetchDlPrograms);
    $('labProgramsArchiveInspectBtn').addEventListener('click', inspectProgramArchive);
    $('labProgramsDbSearchBtn').addEventListener('click', searchDbPrograms);
    $('labProgramsDbLoadTreeBtn').addEventListener('click', function () {
        dbCourseTree = null;
        dbCourseId = 0;
        loadDbCourseTree();
    });
    $('labConfirmProgramsBtn').addEventListener('click', function () {
        if (programSource === 'dl') confirmDlPrograms();
        else if (programSource === 'archive') confirmArchivePrograms();
        else confirmDbPrograms();
    });

    document.querySelectorAll('.lab-model').forEach(function (input) {
        input.addEventListener('change', updateSelectionState);
    });
    if ($('labSelectAllModels')) {
        $('labSelectAllModels').addEventListener('change', function (event) {
            document.querySelectorAll('.lab-model').forEach(function (input) {
                input.checked = event.target.checked;
            });
            updateSelectionState();
        });
    }
    $('labFixerMode').addEventListener('change', syncRepairOptions);
    syncRepairOptions();
    $('labStartBtn').addEventListener('click', startRun);
    $('labCancelBtn').addEventListener('click', cancelRun);
    $('labPauseBtn').addEventListener('click', pauseRun);
    $('labResumeBtn').addEventListener('click', resumeRun);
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

    updateSelectionState();
})();
