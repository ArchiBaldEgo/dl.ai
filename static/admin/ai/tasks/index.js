// Доска «Таски» (ai/admin/tasks.py): создать/взять/закрыть таск, вернуть
// закрытый («Закрытые»; одним кликом — исполнитель сохраняется) — POST fetch;
// переставить строки
// фронта/хотелок — HTML5 drag & drop + POST /tasks/reorder/ ({kind, ids};
// сервер перенумеровывает 1..N в пределах вида). Фильтры «Кто взял»
// (селект-автосабмит) и дат закрытия архива — обычные GET-формы.
// JS на делегировании, IIFE.
(function () {
    'use strict';

    // Ключ сохранённого состояния страницы доски «Таски» (прокрутка,
    // черновик формы «Новый таск», фильтры) — в localStorage.
    var PAGE_STATE_KEY = 'ai_tasks_page';

    // CSRF — из инпута формы ({% csrf_token %}) или куки; в проде имя куки
    // переименовано в ai_csrftoken, поэтому матчим оба варианта.
    function csrftoken() {
        var input = document.querySelector('input[name="csrfmiddlewaretoken"]');
        if (input && input.value) return input.value;
        var m = document.cookie.match(/(?:^|;\s*)(?:ai_)?csrftoken=([^;]+)/);
        return m ? decodeURIComponent(m[1]) : '';
    }

    // AJAX админки всегда ждёт JSON: при протухшей сессии admin_view
    // редиректит fetch на страницу логина (HTML) — честный текст вместо
    // ошибки парсинга (та же конвенция, что в arm_solve/test_console).
    // Не-JSON с другим статусом (CSRF 403, 500) показывается со статусом
    // и началом тела — маскировать всё под «сессию» нельзя.
    function parseJsonResponse(response) {
        return response.text().then(function (text) {
            try {
                return JSON.parse(text);
            } catch (e) {
                var head = text.replace(/\s+/g, ' ').slice(0, 120);
                if (response.status === 403) {
                    throw new Error('CSRF-проверка не прошла (HTTP 403): ' + head +
                        ' — обновите страницу (Ctrl+F5) и повторите');
                }
                throw new Error('Сервер вернул не JSON, HTTP ' + response.status +
                    ': ' + head + (head.indexOf('<!DOCTYPE') === 0 || head.indexOf('<html') === 0
                        ? ' — сессия истекла, войдите заново'
                        : ''));
            }
        });
    }

    function post(url, body) {
        return fetch(url, {
            method: 'POST',
            headers: { 'X-CSRFToken': csrftoken(), 'X-Requested-With': 'XMLHttpRequest' },
            credentials: 'same-origin',
            body: body,
        })
            .then(function (response) {
                return parseJsonResponse(response);
            })
            .then(function (data) {
                if (!data.ok) {
                    throw new Error(data.message || 'Не удалось выполнить действие');
                }
                return data;
            });
    }

    function guard(button, handler) {
        if (button.classList.contains('busy')) return;
        button.classList.add('busy'); // busy → pointer-events: none, повторного клика нет
        handler().catch(function (err) {
            button.classList.remove('busy');
            alert(err.message);
        });
    }

    // Правка таска: форма живёт ОТДЕЛЬНОЙ строкой таблицы (data-edit-row
    // с тем же id), кнопка «Изменить» — в строке самого таска. Показ/скрыв
    // по кнопке; в форме — отправка JSON на tasks/<id>/edit/.
    function toggleEditForm(el, show) {
        // Кнопка может быть в строке таска («Изменить») или в строке формы («Отмена»).
        var editRow = el.closest('tr[data-edit-row]');
        var taskId;
        var row;
        if (editRow) {
            taskId = editRow.getAttribute('data-edit-row');
            row = document.querySelector('tr[data-task-id="' + taskId + '"]');
        } else {
            row = el.closest('tr[data-task-id]');
            if (!row) return;
            taskId = row.getAttribute('data-task-id');
            editRow = document.querySelector('tr[data-edit-row="' + taskId + '"]');
        }
        if (!editRow) return;
        editRow.hidden = !show;
        var btn = row ? row.querySelector('[data-edit-toggle]') : null;
        if (btn) btn.hidden = show;
        if (show) {
            var input = editRow.querySelector('input[name="title"]');
            if (input) { input.focus(); input.select(); }
        }
    }

    // «Поручено» (суперюзер): в строке таска раскрывается автокомплит по
    // ВСЕМ активным пользователям — ФИО в любом порядке или ID (12345,
    // id_12345). Поиск — GET tasks/users/search/?q=…; выбор — POST
    // tasks/<id>/assign/ {"user_id"}. Имена людей вставляются textContent
    // (не innerHTML) — чужой HTML из данных не исполняется.
    var ASSIGN_DEBOUNCE_MS = 250;

    function closeAssignPicker(picker) {
        if (!picker) return;
        if (picker._outsideHandler) {
            document.removeEventListener('mousedown', picker._outsideHandler);
        }
        var btn = picker.previousElementSibling;
        if (btn && btn.hasAttribute('data-assign-open')) btn.hidden = false;
        picker.remove();
    }

    function renderAssignResults(list, users, onPick) {
        list.textContent = '';
        if (!users.length) {
            var empty = document.createElement('div');
            empty.className = 'ai-task-assign-empty';
            empty.textContent =
                'Никого не нашли — попробуйте другое написание или ID';
            list.appendChild(empty);
            return;
        }
        users.forEach(function (user) {
            var item = document.createElement('button');
            item.type = 'button';
            item.className = 'ai-task-assign-item';
            var name = document.createElement('span');
            name.className = 'ai-task-assign-name';
            name.textContent = user.name || ('#' + user.id);
            item.appendChild(name);
            var meta = document.createElement('span');
            meta.className = 'ai-task-assign-meta';
            var parts = [];
            if (user.dl_id) parts.push('DL ' + user.dl_id);
            parts.push(user.is_developer
                ? 'уже в группе «Разработчик»'
                : 'будет добавлен в «Разработчик»');
            meta.textContent = parts.join(' · ');
            item.appendChild(meta);
            item.addEventListener('click', function () { onPick(user); });
            list.appendChild(item);
        });
    }

    function openAssignPicker(btn) {
        var row = btn.closest('tr[data-task-id]');
        if (!row || row.querySelector('.ai-task-assign')) return;
        var picker = document.createElement('span');
        picker.className = 'ai-task-assign';
        var input = document.createElement('input');
        input.type = 'text';
        input.className = 'ai-task-assign-input';
        input.placeholder = 'Фамилия Имя или ID (id_12345)';
        input.autocomplete = 'off';
        var list = document.createElement('div');
        list.className = 'ai-task-assign-results';
        picker.appendChild(input);
        picker.appendChild(list);
        btn.hidden = true;
        btn.after(picker);
        input.focus();

        var timer = null;
        var seq = 0; // гонка: ответ устаревшего запроса не перетирает новый

        function assign(user) {
            if (picker.classList.contains('busy')) return;
            picker.classList.add('busy');
            post(btn.getAttribute('data-assign-url'),
                 JSON.stringify({ user_id: user.id }))
                .then(function () { window.location.reload(); })
                .catch(function (err) {
                    picker.classList.remove('busy');
                    alert(err.message);
                });
        }

        function search() {
            var q = input.value.trim();
            if (!q) { list.textContent = ''; return; }
            var current = ++seq;
            var url = btn.getAttribute('data-assign-search-url') +
                '?q=' + encodeURIComponent(q);
            fetch(url, {
                headers: { 'X-Requested-With': 'XMLHttpRequest' },
                credentials: 'same-origin',
            })
                .then(parseJsonResponse)
                .then(function (data) {
                    if (current !== seq) return;
                    if (!data.ok) {
                        throw new Error(data.message || 'Поиск не удался');
                    }
                    renderAssignResults(list, data.users || [], assign);
                })
                .catch(function (err) {
                    if (current !== seq) return;
                    list.textContent = '';
                    var item = document.createElement('div');
                    item.className = 'ai-task-assign-empty';
                    item.textContent = err.message;
                    list.appendChild(item);
                });
        }

        input.addEventListener('input', function () {
            clearTimeout(timer);
            timer = setTimeout(search, ASSIGN_DEBOUNCE_MS);
        });
        input.addEventListener('keydown', function (event) {
            if (event.key === 'Escape') closeAssignPicker(picker);
        });
        // Клик мимо — закрыть без запроса; клик по результату обрабатывает
        // сам результат (mousedown на нём picker содержит).
        function onOutside(event) {
            if (!picker.contains(event.target)) closeAssignPicker(picker);
        }
        picker._outsideHandler = onOutside;
        document.addEventListener('mousedown', onOutside);
    }

    // Взять/закрыть/вернуть — успех перезагружает страницу: статусы строк
    // пересчитывает сервер (на фронте после reorder reload не нужен).
    // «Вернуть» — одним кликом: исполнитель сохраняется сервером.
    document.addEventListener('click', function (event) {
        // Правка таска (только автору): «Изменить» раскрывает форму правки
        // в строке под таском, «Отмена» прячет её обратно.
        var editToggle = event.target.closest('[data-edit-toggle]');
        if (editToggle) { toggleEditForm(editToggle, true); return; }
        var editCancel = event.target.closest('.ai-task-btn-edit-cancel');
        if (editCancel) { toggleEditForm(editCancel, false); return; }
        var assignBtn = event.target.closest('[data-assign-open]');
        if (assignBtn) { openAssignPicker(assignBtn); return; }
        var btn = event.target.closest(
            '[data-claim-url], [data-close-url], [data-reopen-url]'
        );
        if (!btn) return;
        var url = btn.getAttribute('data-claim-url')
            || btn.getAttribute('data-close-url')
            || btn.getAttribute('data-reopen-url');
        if (!url) return;
        guard(btn, function () { return post(url).then(function () { window.location.reload(); }); });
    });

    var createForm = document.querySelector('.ai-tasks-create');
    if (createForm) {
        createForm.addEventListener('submit', function (event) {
            event.preventDefault();
            var btn = createForm.querySelector('[type="submit"]');
            var data = new FormData(createForm);
            if (btn) btn.classList.add('busy');
            post(createForm.getAttribute('data-create-url'), data)
                .then(function () {
                    // Таск создан — сохранённый черновик формы больше не
                    // нужен: сбрасываем состояние страницы, иначе он
                    // воскреснет при следующем открытии доски.
                    if (window.clearAiPageState) {
                        window.clearAiPageState(PAGE_STATE_KEY);
                    }
                    window.location.reload();
                })
                .catch(function (err) {
                    if (btn) btn.classList.remove('busy');
                    alert(err.message);
                });
        });
    }

    // Фильтры «Кто взял» / архива: AJAX без перезагрузки, заменяется только
    // #ai-tasks-results (форма и позиция прокрутки остаются).
    document.querySelectorAll('.ai-tasks-filter').forEach(function (form) {
        initAiAjaxFilters(form, { targets: ['#ai-tasks-results'] });
    });

    // Правка таска: сабмит формы правки — POST JSON {title, description,
    // estimate} на tasks/<id>/edit/. Делегирование (форма может быть
    // добавлена в DOM сервером при каждой перерисовке строк).
    document.addEventListener('submit', function (event) {
        var form = event.target.closest('.ai-task-edit-form');
        if (!form) return;
        event.preventDefault();
        var url = form.getAttribute('data-edit-url');
        if (!url) return;
        var btn = form.querySelector('[type="submit"]');
        if (btn) btn.classList.add('busy');
        var payload = {
            title: (form.querySelector('input[name="title"]') || {}).value || '',
            description: (form.querySelector('textarea[name="description"]') || {}).value || '',
            estimate: (form.querySelector('input[name="estimate"]') || {}).value || '',
            direction: (form.querySelector('select[name="direction"]') || {}).value || '',
        };
        post(url, JSON.stringify(payload))
            .then(function (data) {
                // Обновляем карточку НА МЕСТЕ: перезагрузка страницы выкидывала
                // оператора наверх (он правил таск в середине доски).
                window.location.reload();
            })
            .catch(function (err) {
                if (btn) btn.classList.remove('busy');
                alert(err.message);
            });
    });

    // Карточка таска после правки: значения в строке обновляются, форма
    // правки сворачивается, страница НЕ перезагружается (скролл сохраняется).
    function applyEditInPlace(form, data) {
        var editRow = form.closest('tr[data-edit-row]');
        if (!editRow) return;
        var taskId = editRow.getAttribute('data-edit-row');
        var taskRow = document.querySelector('tr[data-task-id="' + taskId + '"]');
        if (taskRow) {
            var title = taskRow.querySelector('.ai-task-title');
            if (title) title.textContent = data.title || '';
            var description = taskRow.querySelector('.ai-task-description');
            if (description) description.textContent = data.description || '—';
            var estimate = taskRow.querySelector('.ai-task-estimate');
            if (estimate) estimate.textContent = data.estimate || '—';
        }
        // Значения в самой форме — чтобы повторное «Изменить» показывало
        // уже сохранённые (а не старые) значения.
        var titleInput = form.querySelector('input[name="title"]');
        if (titleInput && data.title) titleInput.value = data.title;
        var descriptionInput = form.querySelector('textarea[name="description"]');
        if (descriptionInput && data.description) descriptionInput.value = data.description;
        var estimateInput = form.querySelector('input[name="estimate"]');
        if (estimateInput && data.estimate) estimateInput.value = data.estimate;
        var btn = form.querySelector('[type="submit"]');
        if (btn) btn.classList.remove('busy');
        // Сворачиваем форму правки и возвращаем кнопку «Изменить».
        editRow.hidden = true;
        if (taskRow) {
            var editBtn = taskRow.querySelector('[data-edit-toggle]');
            if (editBtn) editBtn.hidden = false;
        }
    }

    // --- Перетаскивание строк фронта/хотелок (только table[data-reorder="1"]) ---
    var table = document.querySelector('table[data-reorder="1"]');
    if (table) {
        var body = table.tBodies[0];
        var dragRow = null;

        function clearMarkers() {
            var marked = table.querySelectorAll('.ai-task-drop-above, .ai-task-drop-below');
            for (var i = 0; i < marked.length; i++) {
                marked[i].classList.remove('ai-task-drop-above', 'ai-task-drop-below');
            }
        }

        var dropTargetRow = null;
        var dropBelow = false;

        function rowMidpoint(event, row) {
            var rect = row.getBoundingClientRect();
            return event.clientY < rect.top + rect.height / 2;
        }

        body.addEventListener('dragstart', function (event) {
            dragRow = event.target.closest('tr[data-task-id]');
            if (!dragRow) return;
            dragRow.classList.add('ai-task-dragging');
            if (event.dataTransfer) {
                event.dataTransfer.effectAllowed = 'move';
                event.dataTransfer.setData('text/plain', dragRow.getAttribute('data-task-id'));
            }
        });

        body.addEventListener('dragend', function () {
            if (dragRow) dragRow.classList.remove('ai-task-dragging');
            dragRow = null;
            dropTargetRow = null;
            clearMarkers();
        });

        body.addEventListener('dragover', function (event) {
            if (!dragRow) return;
            var row = event.target.closest('tr[data-task-id]');
            if (!row || row === dragRow) return;
            event.preventDefault(); // иначе drop запрещён браузером
            event.dataTransfer.dropEffect = 'move';
            clearMarkers();
            dropTargetRow = row;
            dropBelow = !rowMidpoint(event, row);
            row.classList.add(dropBelow ? 'ai-task-drop-below' : 'ai-task-drop-above');
        });

        body.addEventListener('drop', function (event) {
            if (!dragRow || !dropTargetRow) return;
            event.preventDefault();
            var target = dropTargetRow;
            var below = dropBelow;
            clearMarkers();
            // Переставляем строку в DOM: DOM-порядок = новый порядок доски.
            if (below) {
                target.after(dragRow);
            } else {
                target.before(dragRow);
            }
            dropTargetRow = null;
            // Собираем новый порядок id и отправляем: успех — обновляем «№»
            // на месте (без reload, скролл сохраняется), ошибка — reload,
            // чтобы серверная сортировка не разошлась с DOM.
            var ids = [];
            var rows = body.querySelectorAll('tr[data-task-id]');
            for (var i = 0; i < rows.length; i++) {
                rows[i].classList.remove('ai-task-dragging');
                ids.push(parseInt(rows[i].getAttribute('data-task-id'), 10));
            }
            post('/ai/admin/tasks/reorder/', JSON.stringify({
                kind: table.getAttribute('data-kind') || 'front',
                ids: ids,
            }))
                .then(function () {
                    for (var i = 0; i < rows.length; i++) {
                        var cell = rows[i].querySelector('.ai-task-col-no');
                        if (cell) cell.textContent = String(i + 1);
                    }
                })
                .catch(function (err) {
                    alert(err.message);
                    window.location.reload();
                });
        });
    }

    // --- Состояние страницы -------------------------------------------
    // Положение прокрутки, черновик формы «Новый таск» и фильтры (даты
    // закрытия в архиве) сохраняются в localStorage и восстанавливаются
    // при следующем открытии доски. Фильтры-ссылки («Кто взял», тип таска,
    // исполнитель) уезжают в URL сразу (auto-submit) — их восстанавливает
    // сам URL, поэтому в список полей они не входят.
    if (window.initAiPageState) {
        window.initAiPageState({
            key: PAGE_STATE_KEY,
            form: document.querySelector('.ai-tasks-create'),
            fields: ['title', 'description', 'estimate'],
            forms: [{
                form: document.querySelector('.ai-tasks-filter'),
                fields: ['closed_from', 'closed_to'],
            }],
            scroll: true,
        });
    }

    if (window.Modal) {
      Modal.init({ modalId: "ai-task-modal" });
    }
})();