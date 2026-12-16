// Выбор задач из дерева DL (папки + задачи) с tri-state чекбоксами.
//
// Общий vanilla-модуль: используется «Пакетным поиском ошибок»; разметка
// ul.arm-tree / details.arm-tree-folder совпадает с «Пакетным решением»,
// поэтому стили ARM подходят без копий.
//
// API:
//   var tree = window.DlTreeSelect.init(container, nodes, {onChange});
//   tree.selectedIds()  -> [nodeId, …] (только отмеченные листья)
//   tree.count()        -> {checked, total}
//   tree.selectAll(bool) / tree.expandAll(bool)
//
// Модуль не знает про localStorage: сохранение выделения — забота страницы.
(function () {
    'use strict';

    function init(container, nodes, options) {
        options = options || {};
        var onChange = typeof options.onChange === 'function' ? options.onChange : function () {};
        var valueKey = options.valueKey || 'nodeId';

        function makeFolder(node) {
            var details = document.createElement('details');
            details.className = 'arm-tree-folder';
            details.open = !!options.expandAll;

            var summary = document.createElement('summary');
            var folderCb = document.createElement('input');
            folderCb.type = 'checkbox';
            folderCb.className = 'arm-tree-folder-check';
            // Клик по чекбоксу не должен сворачивать/раскрывать <details>.
            folderCb.addEventListener('click', function (event) { event.stopPropagation(); });
            folderCb.addEventListener('change', function () {
                var checked = folderCb.checked;
                details.querySelectorAll('input.dl-tree-task-check').forEach(function (cb) {
                    if (!cb.disabled) cb.checked = checked;
                });
                refresh();
            });
            summary.appendChild(folderCb);

            var name = document.createElement('span');
            name.className = 'arm-tree-folder-name';
            name.textContent = node.name || '(папка)';
            summary.appendChild(name);
            details.appendChild(summary);

            if (node.children && node.children.length) {
                var ul = document.createElement('ul');
                node.children.forEach(function (child) {
                    ul.appendChild(makeNode(child));
                });
                details.appendChild(ul);
            }
            return details;
        }

        function makeTask(node) {
            var li = document.createElement('li');
            li.className = 'arm-tree-task';

            var cb = document.createElement('input');
            cb.type = 'checkbox';
            cb.className = 'dl-tree-task-check';
            cb.value = String(node[valueKey]);
            if (node.disabled) {
                cb.disabled = true;
                cb.title = node.disabled_reason || 'Недоступно';
            } else {
                cb.addEventListener('change', refresh);
            }
            li.appendChild(cb);

            var name = document.createElement('span');
            name.className = 'arm-tree-task-name';
            name.textContent = node.name || '(без названия)';
            li.appendChild(name);
            return li;
        }

        function isFolderNode(node) {
            return Boolean(node.isFolder || node.is_folder);
        }

        function makeNode(node) {
            return isFolderNode(node) ? makeFolder(node) : makeTask(node);
        }

        var toolbar = document.createElement('div');
        toolbar.className = 'dl-tree-toolbar';

        var masterLabel = document.createElement('label');
        masterLabel.className = 'dl-tree-select-all';
        var masterCb = document.createElement('input');
        masterCb.type = 'checkbox';
        masterCb.addEventListener('click', function (event) { event.stopPropagation(); });
        masterCb.addEventListener('change', function () {
            selectAll(masterCb.checked);
        });
        masterLabel.appendChild(masterCb);
        var masterText = document.createElement('span');
        masterText.textContent = 'Выбрать всё';
        masterLabel.appendChild(masterText);
        toolbar.appendChild(masterLabel);

        function addAction(label, handler) {
            var button = document.createElement('button');
            button.type = 'button';
            button.className = 'dl-tree-action';
            button.textContent = label;
            button.addEventListener('click', handler);
            toolbar.appendChild(button);
        }
        addAction('Развернуть всё', function () { expandAll(true); });
        addAction('Свернуть всё', function () { expandAll(false); });

        var countLabel = document.createElement('span');
        countLabel.className = 'dl-tree-count';
        toolbar.appendChild(countLabel);

        function updateFolder(details) {
            var leaves = details.querySelectorAll(
                'input.dl-tree-task-check:not(:disabled)'
            );
            var total = leaves.length;
            var checked = 0;
            leaves.forEach(function (cb) { if (cb.checked) checked += 1; });
            var folderCb = details.querySelector(':scope > summary > input.arm-tree-folder-check');
            if (!folderCb) return;
            folderCb.checked = total > 0 && checked === total;
            folderCb.indeterminate = checked > 0 && checked < total;
        }

        function updateToolbar() {
            var leaves = container.querySelectorAll(
                'input.dl-tree-task-check:not(:disabled)'
            );
            var total = leaves.length;
            var checked = 0;
            leaves.forEach(function (cb) { if (cb.checked) checked += 1; });
            masterCb.disabled = total === 0;
            masterCb.checked = total > 0 && checked === total;
            masterCb.indeterminate = checked > 0 && checked < total;
            countLabel.textContent = total
                ? 'Выбрано: ' + checked + ' из ' + total
                : '';
        }

        function refresh() {
            container.querySelectorAll('details.arm-tree-folder').forEach(updateFolder);
            updateToolbar();
            onChange(selectedIds());
        }

        function selectedValues() {
            return Array.from(
                container.querySelectorAll('input.dl-tree-task-check:checked')
            ).map(function (cb) { return cb.value; });
        }

        function selectedIds() {
            return selectedValues()
                .map(function (value) { return Number(value); })
                .filter(function (value) { return !isNaN(value); });
        }

        function count() {
            return {
                checked: container.querySelectorAll(
                    'input.dl-tree-task-check:not(:disabled):checked'
                ).length,
                total: container.querySelectorAll(
                    'input.dl-tree-task-check:not(:disabled)'
                ).length,
            };
        }

        function selectAll(checked) {
            container.querySelectorAll(
                'input.dl-tree-task-check:not(:disabled)'
            ).forEach(function (cb) {
                cb.checked = !!checked;
            });
            refresh();
        }

        function expandAll(open) {
            container.querySelectorAll('details.arm-tree-folder').forEach(function (details) {
                details.open = !!open;
            });
        }

        container.innerHTML = '';
        container.appendChild(toolbar);
        var root = document.createElement('ul');
        root.className = 'arm-tree';
        (nodes || []).forEach(function (node) {
            root.appendChild(makeNode(node));
        });
        container.appendChild(root);
        refresh();

        return {
            selectedIds: selectedIds,
            selectedValues: selectedValues,
            count: count,
            selectAll: selectAll,
            expandAll: expandAll,
        };
    }

    window.DlTreeSelect = { init: init };
})();
