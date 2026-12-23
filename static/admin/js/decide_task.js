/**
 * Фронтенд страницы «Реши задачу» — WebSocket-чат с AI для решения задач dl.gsu.by.
 *
 * Общие функции (cookies, CSRF, voice, accordion, markdown, localization, resize,
 * sidebar, Enter handler, clearContext, initWebSocket default) берутся из ai-common.js,
 * который подключается ПЕРЕД этим файлом.
 *
 * Здесь только специфичная для «Реши задачу» логика:
 * - renderSavedDlMessage() — восстановление результатов тестирования DL.
 * - override sendMessage() / simulateSend() — nodeId + progLng/topic/preprompt
 *   (выбор языка/темы/препромта теперь есть на этой странице; условие задачи
 *   подставляется из DL-ссылки через loadTaskFromUrl). Селекторы опциональны.
 * - selectLang change handler — обновление UI элементов + перелокализация селекторов.
 * - testOnDl() — кнопка «Тестирование»: последний код модели отправляется в DL
 *   (send-solution / get-solution-result), вердикт показывается жёлтым
 *   сообщением с подписью «DL» в общей истории (транзитное, без localStorage).
 * - DOMContentLoaded — initProblemSelectors (общая логика из ai-common.js) +
 *   автозагрузка условия задачи из DL-ссылки (loadTaskFromUrl).
 * - window.onload — init для decide_task.
 */

// Селекторы языка программирования / темы / промпта — общая логика в ai-common.js.
// Файловая переменная, чтобы обработчик selectLang change (отдельная DOMContentLoaded)
// мог дёрнуть repopulateOnUiLanguageChange().
let problemSelectors = null;

// True, если пользователь вручную правил поле условия задачи. Программная
// установка .value событие 'input' не генерирует, поэтому флаг взводится только
// на реальный ввод с клавиатуры — и используется, чтобы не затирать правки
// пользователя при перезагрузке условия после смены языка интерфейса.
let userEditedTaskText = false;

// Безопасное чтение значения селектора (на случай рассинхрона версий JS/шаблона).
function getSelectorValue(id) {
    var el = document.getElementById(id);
    return el ? el.value : "";
}

// === Хранение текста задачи ПО УЗЛУ (per-node) ===
// Общий SHARED_TEXT_KEY (restoreSharedText из ai-common.js) хранит ОДИН текст
// на все страницы: при открытии задачи B после задачи A поле подставляло
// сохранённый текст задачи A — «совершенно другой текст». Здесь текст
// сохраняется с nodeId, и восстанавливается ТОЛЬКО для того же узла: сбой
// загрузки оставляет поле пустым, но никогда не подставляет чужую задачу.
function taskTextStorageKey() {
    return 'ai_task_text_' + (window.AI_TASK_NODE_ID || 'no-node');
}

function saveTaskTextForNode() {
    try {
        var messageText = document.getElementById('messageText');
        if (!messageText) return;
        localStorage.setItem(taskTextStorageKey(), JSON.stringify({
            nodeId: window.AI_TASK_NODE_ID || '',
            message: messageText.value,
        }));
    } catch (e) {}
}

function restoreTaskTextForNode() {
    // Восстанавливаем только текст ЭТОЙ же задачи (nodeId совпадает):
    // сохранение от другой задачи — молча игнорируем, поле остаётся пустым.
    try {
        var raw = localStorage.getItem(taskTextStorageKey());
        if (!raw) return false;
        var saved = JSON.parse(raw);
        if (!saved || typeof saved.message !== 'string') return false;
        if ((saved.nodeId || '') !== (window.AI_TASK_NODE_ID || '')) return false;
        var messageText = document.getElementById('messageText');
        if (messageText && saved.message) messageText.value = saved.message;
        return !!saved.message;
    } catch (e) { return false; }
}

function renderSavedDlMessage(raw) {
    var payload = parsePersistedDlPayload(raw);
    if (payload === null) return false;
    var node = _appendDlMessage(payload.text);
    if (payload.tests.length) _renderDlTestData(node, payload.tests);
    return true;
}

// === override sendMessage — с nodeId (язык/тема/препромт убраны: на этой
//     странице они не выбираются) ===
function sendMessage(event) {
    event.preventDefault();
    if (!ws) {
        console.log("WebSocket is not initialized");
        alert(getUiString('notConnected', "Соединение не установлено. Пожалуйста, подождите..."));
        return;
    }

    if (ws.readyState !== WebSocket.OPEN) {
        console.log("WebSocket is not open. State:", ws.readyState);
        alert(getUiString('notConnected', "Соединение не установлено. Пожалуйста, подождите..."));
        return;
    }

    if (requestInFlight) {
        alert(getUiString('waitResponse', "Дождитесь ответа модели перед новым запросом."));
        return;
    }

    var value = getSelectedModelKey();
    var language = document.querySelector("#selectLang").value;
    var input = document.getElementById("messageText");
    var progLng = getSelectorValue("selectProgLng");
    var topic = getSelectorValue("selectTheme");
    var preprompt = getSelectorValue("selectPrompt");
    var attachment = getAttachmentPayload();

    if (fileUploading) { alert(getUiString('fileUploading', "Загрузка файла…")); return; }

    if (!value) {
        alert(getUiString('noModelsToday', "Сегодня нет доступных моделей. Повторите позже."));
        return;
    }

    if (!input.value.trim() && !attachment) {
        alert(getUiString('enterMessage', "Пожалуйста, введите сообщение"));
        return;
    }

    if (attachment && attachment.kind === 'image' && !currentModelSupportsVision()) {
        alert(getUiString('fileRequiresVision', "Картинку можно приложить только к модели со зрением. Выберите другую модель."));
        clearPendingFile(false);
        updateFileUi();
        return;
    }

    if (!confirmTopicWithoutPreprompt()) return;

    var payload = {
        type: '2',
        message: input.value,
        value: value,
        language: language,
        think: aiThinkEnabled(),
        progLng: progLng,
        topic: topic,
        preprompt: preprompt,
        nodeId: window.AI_TASK_NODE_ID || ''
    };
    if (attachment) payload.file = attachment;
    ws.send(JSON.stringify(payload));
    if (attachment) clearPendingFile(true);
    setRequestLock(true);
    notEnter = true;
    // НЕ очищаем поле ввода в режиме «Реши задачу» — условие задачи
    // должно сохраняться при смене модели ИИ (пользовательские жалобы).
    saveTaskTextForNode();
}

// === override simulateSend — с nodeId (язык/тема/препромт убраны) ===
function simulateSend() {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
        updateVoiceStatus(getVoiceStatusText('connectionError'));
        return;
    }

    if (requestInFlight) {
        updateVoiceStatus(getVoiceStatusText('waitForModel'));
        return;
    }

    var value = getSelectedModelKey();
    var language = document.querySelector("#selectLang").value;
    var input = document.getElementById("messageText");
    var progLng = getSelectorValue("selectProgLng");
    var topic = getSelectorValue("selectTheme");
    var preprompt = getSelectorValue("selectPrompt");
    var attachment = getAttachmentPayload();

    if (fileUploading) { updateVoiceStatus(getUiString('fileUploading', "Загрузка файла…")); return; }
    if (!input.value.trim() && !attachment) {
        return;
    }
    if (attachment && attachment.kind === 'image' && !currentModelSupportsVision()) {
        updateVoiceStatus(getUiString('fileRequiresVision', ""));
        clearPendingFile(false);
        updateFileUi();
        return;
    }

    if (!confirmTopicWithoutPreprompt()) return;

    var payload = {
        type: '2',
        message: input.value,
        value: value,
        language: language,
        think: aiThinkEnabled(),
        progLng: progLng,
        topic: topic,
        preprompt: preprompt,
        nodeId: window.AI_TASK_NODE_ID || ''
    };
    if (attachment) payload.file = attachment;
    ws.send(JSON.stringify(payload));
    if (attachment) clearPendingFile(true);

    setRequestLock(true);
    notEnter = true;
    updateVoiceStatus(getVoiceStatusText('messageSent'));
    // НЕ очищаем поле ввода в режиме «Реши задачу» — условие задачи
    // должно сохраняться при смене модели ИИ.
    saveTaskTextForNode();
}

// === selectLang change handler — специфичный для decide_task ===
document.addEventListener("DOMContentLoaded", function() {
    var selectLangEl = document.getElementById("selectLang");
    if (selectLangEl) {
        selectLangEl.addEventListener("change", async function () {
            var selectedLang = this.options[this.selectedIndex].getAttribute("language");

            var submitBtn = document.querySelector("button[type='submit']");
            if (submitBtn) submitBtn.textContent = localization[selectedLang].send;

            var clearBtn = document.querySelector("#clearContextBtn");
            if (clearBtn) clearBtn.textContent = localization[selectedLang].clear;

            var testOnDlBtn = document.getElementById("testOnDlBtn");
            if (testOnDlBtn) testOnDlBtn.textContent = localization[selectedLang].dlTestButton;

            var messageTextEl = document.getElementById("messageText");
            if (messageTextEl) messageTextEl.setAttribute("placeholder", getUiString('taskplace', 'Вставьте сюда условие задачи'));

            var testPanelLink = document.getElementById("testPanelLink");
            if (testPanelLink) testPanelLink.textContent = localization[selectedLang].testPanel;

            var selectType1 = document.querySelector("#selectType option:nth-child(1)");
            if (selectType1) selectType1.textContent = localization[selectedLang].chat;
            var selectType2 = document.querySelector("#selectType option:nth-child(2)");
            if (selectType2) selectType2.textContent = localization[selectedLang].decideTask;
            var selectType3 = document.querySelector("#selectType option:nth-child(3)");
            if (selectType3) selectType3.textContent = localization[selectedLang].findError;

            var checkTextEl = document.querySelector(".check-text");
            if (checkTextEl) checkTextEl.textContent = localization[selectedLang].enterHint;

            var prepromptEl = document.querySelector(".preprompt");
            if (prepromptEl) prepromptEl.textContent = localization[selectedLang].preprompt;

            updateAccordionLabels();
            updateLastUpdateLabel();

            var voiceModeBtn = document.getElementById("voiceModeBtn");
            if (voiceModeBtn) voiceModeBtn.textContent = localization[selectedLang].voiceMode;

            var voiceInputBtn = document.getElementById("voiceInputBtn");
            if (voiceInputBtn) voiceInputBtn.textContent = localization[selectedLang].voiceInput;

            var voiceOutputBtn = document.getElementById("voiceOutputBtn");
            if (voiceOutputBtn) voiceOutputBtn.textContent = localization[selectedLang].voiceOutput;

            var speakThinkLabel = document.getElementById("speakThinkLabel");
            if (speakThinkLabel) speakThinkLabel.textContent = localization[selectedLang].speakThinkLabel;

            // Перелокализация селекторов языка/темы/промпта в новом UI-языке.
            if (problemSelectors) await problemSelectors.repopulateOnUiLanguageChange();
            saveInterfaceLanguage();

            // Условие задачи должно следовать за выбранным языком интерфейса:
            // перезагружаем его в новом языке. Не затираем поле, если пользователь
            // уже вручную его правил (userEditedTaskText).
            if (window.AI_TASK_NODE_ID && !userEditedTaskText) {
                await loadTaskFromUrl();
            }

            updateVoiceStatus(getVoiceStatusText('readyForVoice'));
        });
    }
});

// === DOMContentLoaded — инициализация селекторов языка/темы/промпта ===
// Общая логика в ai-common.js (initProblemSelectors): populate + change handlers
// + savePageState/restorePageState. Возвращает handle для repopulateOnUiLanguageChange.
document.addEventListener("DOMContentLoaded", function() {
    problemSelectors = initProblemSelectors('solve');
});

// === Кнопка «Тестирование» (DL) ===
// Раньше — инлайновый onclick="testOnDl()" в разметке. Правило проекта:
// в шаблонах — только разметка, весь JS — в файлах. Делегирование по id.
document.addEventListener("DOMContentLoaded", function() {
    var btn = document.getElementById('testOnDlBtn');
    if (!btn || btn.dataset.dlBound === '1') return;
    btn.dataset.dlBound = '1';
    btn.addEventListener('click', function () { testOnDl(); });
});

// === Автозагрузка условия задачи из DL-ссылки ===
// Объявлено на уровне модуля (а не внутри замыкания DOMContentLoaded), чтобы
// обработчик selectLang change (другое замыкание, ниже) и синтетический change
// в window.onload могли вызывать loadTaskFromUrl() — иначе ReferenceError и
// условие не перезагружалось при смене языка интерфейса.
function currentUiLanguage() {
    var selectLangEl = document.getElementById('selectLang');
    if (selectLangEl && selectLangEl.selectedIndex >= 0) {
        return selectLangEl.options[selectLangEl.selectedIndex].getAttribute('language') || 'Russian';
    }
    return 'Russian';
}

// Счётчик вызовов loadTaskFromUrl: ответ БОЛЕЕ раннего запроса не должен
// затирать поле после более позднего (гонка «раз через раз»: автозагрузка на
// DOMContentLoaded стартует раньше, а завершается позже, чем повторная
// загрузка из обработчика смены языка UI в window.onload — и кто позже
// завершился, тот и выигрывал поле, даже если его запрос был инициирован
// раньше). Пишет в поле только самый свежий вызов.
var _taskLoadSeq = 0;

// Флаг «самая свежая загрузка условия закончилась неудачей»: сброс — успешной
// загрузкой, взвод — финальным отказом последнего вызова. Фолбэк
// restoreTaskTextForNode (per-node) в DOMContentLoaded срабатывает только с ним —
// иначе поздний отказ раннего запроса стирал бы текст, успевший придти от
// более позднего.
var _taskLoadLastFailed = false;

async function loadTaskFromUrl() {
    var seq = ++_taskLoadSeq;
    var messageTextEl = document.getElementById('messageText');
    var nodeId = window.AI_TASK_NODE_ID || (messageTextEl && messageTextEl.dataset.nodeId) || '';
    if (!nodeId) return false;

    // Один повтор на кратковременный сбой DL/сети: «раз через раз» нередко —
    // единичный таймаут/5xx апстрима, второй запрос почти всегда проходит.
    var lastError = null;
    var denialReason = '';
    for (var attempt = 0; attempt < 2; attempt++) {
        try {
            var url = new URL('/ai/api/task-info/', window.location.origin);
            url.searchParams.set('nodeId', nodeId);
            url.searchParams.set('removeHtmlTags', 'true');
            // Текст задачи должен быть на языке интерфейса, выбранном на странице
            // (русский/английский/французский): сервер переведёт условие в этот язык.
            url.searchParams.set('ui_language', currentUiLanguage());
            var response = await fetch(url.toString());
            if (response.status === 404) {
                updateVoiceStatus(getUiString('taskNotFound', 'Задача не найдена'));
                return false;
            }
            if (!response.ok) {
                // Причина отказа (403 «доступ закрыт»/DL) — в статусную строку:
                // иначе пользователь видит пустое условие без объяснений.
                var errorText = await readApiErrorText(response);
                if (response.status === 403) {
                    denialReason = errorText;
                    updateVoiceStatus(errorText);
                }
                throw new Error('HTTP ' + response.status + ': ' + errorText);
            }
            var data = await response.json();
            var statement = data.statement || data.currentStatement || '';
            // Пустой statement (DL иногда сам возвращает пустой statement
            // после снятия HTML) — это НЕУДАЧА: раньше в поле записывалась
            // пустая строка и стирался восстановленный из localStorage текст.
            if (!statement.trim()) {
                throw new Error(getUiString('emptyTaskText', 'Пустое условие задачи'));
            }
            if (seq !== _taskLoadSeq) {
                // Уже инициирована более свежая загрузка — не перебиваем её.
                return true;
            }
            _taskLoadLastFailed = false;
            if (messageTextEl) {
                messageTextEl.value = statement;
                saveTaskTextForNode();
            }
            return true;
        } catch (error) {
            lastError = error;
            if (attempt === 0) {
                // Пауза перед повтором — короткая, чтобы не чувствовалась,
                // но достаточная для прохода транзиентного сбоя.
                await new Promise(function (resolve) { setTimeout(resolve, 700); });
                if (seq !== _taskLoadSeq) { return false; } // свежее уже идёт
            }
        }
    }
    console.error('Error loading task statement:', lastError);
    if (seq === _taskLoadSeq) {
        _taskLoadLastFailed = true;
        // Фолбэк: в поле пусто (наш — самый свежий — запрос не принёс текста)
        // — возвращаем ранее сохранённый текст ТОЛЬКО ЭТОЙ ЖЕ задачи
        // (restoreTaskTextForNode проверяет nodeId). Текст другой задачи в
        // поле не подставляем никогда: пользователь мог бы отправить её.
        if (messageTextEl && !messageTextEl.value.trim()) {
            restoreTaskTextForNode();
        }
    }
    updateVoiceStatus(denialReason
        || getUiString('taskLoadError', 'Не удалось загрузить условие задачи'));
    return false;
}

document.addEventListener("DOMContentLoaded", async () => {
    var messageText = document.getElementById('messageText');
    if (messageText) messageText.addEventListener('input', function () {
        userEditedTaskText = true;
        saveTaskTextForNode();
    });

    // window.onload диспатчит change на selectLang — его async-обработчик
    // сам перезагрузит условие (см. selectLang change handler). Но он ждёт
    // repopulateOnUiLanguageChange, поэтому автозагрузка здесь — чтобы текст
    // появился как можно раньше. Отказ (DL недоступен) — фолбэк на сохранённый
    // текст, но только если наш вызов всё ещё самый свежий (иначе затрём
    // текст, успевший придти от более поздней загрузки).
    var taskLoaded = await loadTaskFromUrl();
    if (!taskLoaded && _taskLoadLastFailed) {
        // Чужой текст не подставляем (per-node restore молча откажется).
        restoreTaskTextForNode();
    }
});

// === Кнопка «Тестирование» — отправка последнего кода модели в DL ===
// Код последнего ответа ИИ достаётся из сохранённой переписки (localStorage,
// ai-common.js): маркер «Запрос успешно обработан», think-блок вырезается
// вручную (без escapeHtml — код вида #include <iostream> не должен искажаться),
// берётся последний fenced-блок ```. Отправка — POST /ai/api/send-solution/
// (расширение файла резолвится серверно из выбранного языка программирования),
// результат — поллинг /ai/api/get-solution-result/ раз в 3 с. Вердикт DL
// показывается в истории чата сообщением data-role="dl" (жёлтое, подпись
// «DL») и ПЕРСИСТИРУЕТСЯ в localStorage [[DL]]-записью (см. persistDlMessage
// в ai-common.js) — после перезагрузки восстанавливается, а незавершённый
// поллинг возобновляется по сохранённому queueId (_dlQueueKey).

// Выбранная в селекторе модель — для подписи файла решения в DL
// (<model>_<task_id>.<format>). Значение/текст опции берём безопасно:
// селектора может не быть (страница без моделей).
function selectedModelKey() {
    return getSelectedModelKey();
}

function selectedModelTitle() {
    var radio = document.querySelector(
        '#model-select-popup-models input[name="model-select-item"]:checked');
    if (!radio) return '';
    var label = radio.closest('label');
    var title = label ? label.querySelector('.model-select-popup-model-title') : null;
    return title ? (title.textContent || '').trim() : '';
}

var DL_POLL_INTERVAL_MS = 3000;
var DL_POLL_MAX_ATTEMPTS = 40; // 40 × 3 с ≈ 2 минуты на всю проверку

var _dlTestRunning = false;

// THINK_OPEN/THINK_CLOSE собираются конкатенацией: цельный литерал тега в
// исходнике хрупок (терялся при правках). THINK_OPEN = '<think>',
// THINK_CLOSE = '</think>'.
var THINK_OPEN = '<' + 'think>';
var THINK_CLOSE = '<' + '/think>';

// Прозовые оградки (цепочка рассуждений модели со случайно закрывшейся ```)
// пропускаем при поиске кода — тот же порог, что в ai/runners/arm_runner.py
// (_looks_like_prose): доля функциональных слов EN/RU >= 0.15 при >= 12
// совпадениях и >= 20 словах. Ключевые слова Pascal/ассемблера в стоп-лист
// не входят, чтобы настоящий код не браковался как проза.
function _looksLikeProse(text) {
    var words = String(text).match(/[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё]+/g) || [];
    if (words.length < 20) return false;
    var stop = {
        we:1, need:1, needs:1, the:1, this:1, that:1, these:1, those:1,
        it:1, its:1, is:1, are:1, was:1, were:1, be:1, been:1, being:1,
        our:1, their:1, they:1, them:1, have:1, has:1, had:1,
        can:1, could:1, will:1, would:1, should:1, must:1, shall:1,
        may:1, might:1, also:1, but:1, because:1, which:1, what:1,
        how:1, why:1, when:1, where:1, there:1, here:1, into:1, from:1,
        per:1, via:1, please:1, note:1, just:1, very:1, more:1, most:1,
        some:1, any:1, each:1, both:1, one:1, two:1, now:1, so:1, all:1,
        нужно:1, нужен:1, нужна:1, если:1, чтобы:1, это:1, этот:1, эта:1,
        как:1, или:1, также:1, должен:1, должна:1, можно:1, нельзя:1,
        потом:1, затем:1, поэтому:1, который:1, которая:1, быть:1, было:1,
        будут:1, может:1, наш:1, наши:1, они:1, она:1, его:1, их:1,
        для:1, при:1, всё:1, все:1, так:1, вот:1, есть:1, там:1, где:1,
        когда:1, почему:1, какой:1
    };
    var hits = 0;
    for (var i = 0; i < words.length; i++) {
        if (stop[words[i].toLowerCase()]) hits++;
    }
    return hits >= 12 && hits / words.length >= 0.15;
}

function extractLastAiCode() {
    var arr = loadPersistedMessages();
    for (var i = arr.length - 1; i >= 0; i--) {
        var raw = String(arr[i] || '');
        if (raw.indexOf('Запрос успешно обработан') === -1) continue;
        // Шапка ответа обёрнута в think-тег (consumers.py format_success) —
        // отрезаем всё до первого закрывающего; в самом ответе модели могут
        // быть свои think-блоки — вырезаем и их, чтобы код из «мыслей» не
        // ушёл в тестирование. parseThinkTag из ai-common.js не используем:
        // он прогоняет текст через escapeHtml и искажает код (#include <iostream>).
        var endIdx = raw.indexOf(THINK_CLOSE);
        var text = endIdx !== -1 ? raw.substring(endIdx + THINK_CLOSE.length) : raw;
        var openIdx;
        while ((openIdx = text.indexOf(THINK_OPEN)) !== -1) {
            var closeIdx = text.indexOf(THINK_CLOSE, openIdx);
            text = closeIdx !== -1
                ? text.substring(0, openIdx) + text.substring(closeIdx + THINK_CLOSE.length)
                : text.substring(0, openIdx);
        }
        var re = /```[^\n]*\n?([\s\S]*?)```/g;
        var match, lastCode = null;
        while ((match = re.exec(text)) !== null) {
            if (match[1].trim() && !_looksLikeProse(match[1])) lastCode = match[1];
        }
        if (lastCode) return lastCode.trim();
    }
    return null;
}

// Транзитное DL-сообщение в общей истории: <li data-role="dl"> — accordion
// (initAccordionForMessages) повесит на него жёлтые классы msg-dl/accordion-dl.
// Возвращает текстовый узел-контейнер для последующих обновлений статуса.
function _appendDlMessage(text) {
    var messages = document.getElementById('messages');
    var message = document.createElement('li');
    message.dataset.role = 'dl';
    var content = document.createElement('div');
    var verdict = document.createElement('div');
    verdict.className = 'dl-verdict';
    verdict.textContent = text;
    content.appendChild(verdict);
    message.appendChild(content);
    messages.appendChild(message);
    messages.scrollTo({ top: messages.scrollHeight, behavior: 'smooth' });
    initAccordionForMessages();
    collapseAllMessages();
    return content;
}

// Текст вердикта живёт в отдельном узле, чтобы блоки данных теста
// (добавляются следом) не затирались при обновлении статуса.
function _dlVerdictNode(node) {
    if (!node) return null;
    for (var i = 0; i < node.children.length; i++) {
        if (node.children[i].classList.contains('dl-verdict')) return node.children[i];
    }
    return null;
}

// Пользователь мог нажать «Очистить контекст» (или страницу перезагрузили) —
// в этом случае узел оторван от DOM и обновлять/поллить больше нечего.
function _setDlMessageText(node, text) {
    if (!node || !node.isConnected) return;
    var verdict = _dlVerdictNode(node);
    if (verdict) verdict.textContent = text;
    else node.textContent = text;
}

// Обновление DL-статуса: узел в DOM + та же [[DL]]-запись в localStorage
// (после перезагрузки сообщение восстанавливается уже финальным текстом).
function _setDlMessageTextPersist(node, text, tests) {
    _setDlMessageText(node, text);
    persistDlMessage(text, tests);
}

// Данные проваленного теста (get-test-data): только DOM + textContent —
// DL отдаёт произвольный текст, innerHTML тут недопустим.
function _appendDlTestField(block, label, value, truncated) {
    var labelNode = document.createElement('div');
    labelNode.className = 'dl-test-data-label';
    labelNode.textContent = label + (truncated
        ? ' ' + getUiString('dlTestTruncated', '(начало)') : '');
    block.appendChild(labelNode);
    var pre = document.createElement('pre');
    pre.className = 'dl-test-data-value';
    var text = String(value == null ? '' : value).replace(/\r\n?/g, '\n');
    text = text.replace(/\n+$/, '');
    pre.textContent = text || '—';
    block.appendChild(pre);
}

function _renderDlTestData(node, tests) {
    if (!node || !node.isConnected) return;
    if (!Array.isArray(tests) || !tests.length) return;
    var list = document.createElement('div');
    list.className = 'dl-test-data-list';
    tests.forEach(function (entry) {
        if (!entry) return;
        var block = document.createElement('div');
        block.className = 'dl-test-data';
        var heading = document.createElement('div');
        heading.className = 'dl-test-data-title';
        heading.textContent = getUiString('dlTestHeading', 'Тест № {0}')
            .replace('{0}', String(entry.test_number == null ? '?' : entry.test_number));
        block.appendChild(heading);
        _appendDlTestField(block, getUiString('dlTestInput', 'Входные данные'),
            entry.input, entry.input_truncated);
        _appendDlTestField(block, getUiString('dlTestOutput', 'Выходные данные (эталон)'),
            entry.expected_output, entry.expected_truncated);
        list.appendChild(block);
    });
    if (list.children.length) node.appendChild(list);
}

function _appendDlNote(node, text) {
    if (!node || !node.isConnected) return;
    var note = document.createElement('div');
    note.className = 'dl-test-data-note';
    note.textContent = text;
    node.appendChild(note);
}

// DL не выдаёт данные теста, когда выдача тестовых данных запрещена
// настройками курса (та же причина даёт canGetData=false и 403 на
// get-test-data) или данные недоступны — в этом случае показываем пояснение.
async function _fetchDlTestData(queueId, comment) {
    try {
        var response = await fetch('/ai/api/dl-test-data/', {
            method: 'POST',
            credentials: 'same-origin',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': getCsrfToken()
            },
            body: JSON.stringify({ queueId: queueId, comment: comment || '' })
        });
        var data = await response.json().catch(function () { return null; });
        if (!response.ok || !data || data.ok !== true) return null;
        return {
            solved: data.solved === true,
            tests: Array.isArray(data.tests) ? data.tests : []
        };
    } catch (error) {
        console.error('DL test data error:', error);
        return null;
    }
}

async function _showDlTestData(queueId, comment, statusNode, verdictText) {
    var result = await _fetchDlTestData(queueId, comment);
    if (!result || result.solved) return;
    if (statusNode && statusNode.isConnected) {
        if (result.tests.length) {
            _renderDlTestData(statusNode, result.tests);
        } else {
            _appendDlNote(statusNode, getUiString('dlTestUnavailable',
                'DL не выдал данные теста: выдача тестовых данных запрещена настройками курса или данные теста недоступны.'));
        }
    }
    // Данные теста переживают перезагрузку даже если узел уже оторван от DOM.
    persistDlMessage(verdictText, result.tests);
}

async function _pollDlResult(queueId, statusNode) {
    // queueId переживает перезагрузку (ai_dl_queue_<nodeId>): вердикт
    // до-поллится при следующем открытии страницы, даже если эту закрыли.
    function _forgetQueue() {
        try { localStorage.removeItem(_dlQueueKey(window.AI_TASK_NODE_ID || '')); } catch (e) {}
    }
    for (var attempt = 0; attempt < DL_POLL_MAX_ATTEMPTS; attempt++) {
        if (!statusNode || !statusNode.isConnected) return;
        try {
            var response = await fetch('/ai/api/get-solution-result/', {
                method: 'POST',
                credentials: 'same-origin',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': getCsrfToken()
                },
                body: JSON.stringify({ queueId: queueId })
            });
            var data = await response.json().catch(function () { return null; });
            if (data && data.isFinished === true) {
                var comment = String(data.comment || '').trim();
                var verdictText = comment ? 'DL: ' + comment
                                         : getUiString('dlEmptyComment', 'DL: тестирование завершено');
                // Машина (Дельта), на которой шла проверка (deltaName в ответе
                // get-solution-result). Показываем её, чтобы было видно, ГДЕ
                // именно проверялось решение.
                var deltaName = String((data && data.deltaName) || '').trim();
                if (deltaName) {
                    var machineTpl = getUiString('dlMachine', 'машина: {0}');
                    verdictText += ' (' + machineTpl.replace('{0}', deltaName) + ')';
                }
                _setDlMessageTextPersist(statusNode, verdictText);
                _forgetQueue();
                // Данные проваленного теста (входные/эталонные выходные).
                // Решённое решение сервер отсекает без вызовов DL.
                _showDlTestData(queueId, comment, statusNode, verdictText);
                return;
            }
            // 401/403 (протухшая сессия) и 404 (решения нет в DL) — ждать
            // бессмысленно; остальные ошибки (502/503 DL-апстрима) считаем
            // временными и продолжаем до лимита.
            if (response.status === 401 || response.status === 403 || response.status === 404) {
                _setDlMessageTextPersist(statusNode,
                    'DL: ' + ((data && data.error) || getUiString('dlResultUnavailableRaw', 'результат тестирования недоступен')));
                _forgetQueue();
                return;
            }
        } catch (error) {
            console.error('DL poll error:', error); // разовый сбой сети — не прерываем
        }
        await new Promise(function (resolve) { setTimeout(resolve, DL_POLL_INTERVAL_MS); });
    }
    // Таймаут: ключ НЕ удаляем — DL может завершиться позже, вердикт
    // до-поллится при следующем открытии страницы.
    _setDlMessageTextPersist(statusNode,
        getUiString('dlTimeout', 'DL: тестирование не завершилось за отведённое время'));
}

// Активный poll DL переживает перезагрузку страницы: queueId хранится в
// localStorage, при следующем открытии поллинг возобновляется (record_result
// на сервере сработает по isFinished). «Очистить контекст» запущенный тест
// не отменяет — ключ при clearContext не трогаем.
function _dlQueueKey(nodeId) { return 'ai_dl_queue_' + nodeId; }

async function testOnDl() {
    if (_dlTestRunning) return;

    var nodeId = window.AI_TASK_NODE_ID || '';
    if (!nodeId) {
        alert(getUiString('dlNoNode', 'Страница открыта без задачи — тестирование недоступно'));
        return;
    }

    var langSelect = document.getElementById('selectProgLng');
    var langId = langSelect ? langSelect.value : '';
    if (!langId) {
        alert(getUiString('dlNoLanguage',
            'Выберите язык программирования — по нему определяется расширение файла'));
        return;
    }
    var langName = (langSelect.selectedIndex >= 0)
        ? (langSelect.options[langSelect.selectedIndex].text || '') : '';

    var code = extractLastAiCode();
    if (!code) {
        alert(getUiString('dlNoCode', "В последнем ответе модели не найден блок кода"));
        return;
    }

    var btn = document.getElementById('testOnDlBtn');
    _dlTestRunning = true;
    if (btn) btn.disabled = true;

    var dlTesting = getUiString('dlTesting', 'DL: тестирование…');
    var statusNode = _appendDlMessage(dlTesting);
    persistDlMessage(dlTesting); // переживает перезагрузку ([[DL]]-запись)
    try {
        var response = await fetch('/ai/api/send-solution/', {
            method: 'POST',
            credentials: 'same-origin',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': getCsrfToken()
            },
            body: JSON.stringify({
                nodeId: nodeId,
                code: code,
                progLanguageId: langId,
                progLanguageName: langName,
                // Подписанное имя файла в DL: <модель>_<задача>.<ext>
                // (сервер строит его сам, если эти поля пусты).
                modelKey: selectedModelKey(),
                modelTitle: selectedModelTitle()
            })
        });
        var data = await response.json().catch(function () { return null; });
        if (!response.ok || !data || !(data.queueId > 0)) {
            var detail = (data && data.error) ? (': ' + data.error) : '';
            _setDlMessageTextPersist(statusNode,
                getUiString('dlSendFailed', 'DL: не удалось отправить решение на тестирование') + detail);
            return;
        }
        try { localStorage.setItem(_dlQueueKey(nodeId), String(data.queueId)); } catch (e) {}
        await _pollDlResult(data.queueId, statusNode);
    } catch (error) {
        console.error('DL test error:', error);
        _setDlMessageTextPersist(statusNode,
            getUiString('dlSendFailed', 'DL: не удалось отправить решение на тестирование'));
    } finally {
        _dlTestRunning = false;
        if (btn) btn.disabled = false;
    }
}

// Незавершённый poll DL (страницу закрыли посреди «тестирования…»):
// возобновляем по сохранённому queueId. DL-сообщение уже восстановлено из
// localStorage ([[DL]]-запись) — обновляем его же узел, а при отсутствии
// (например, после «Очистить контекст») создаём новое.
function _resumePendingDlPoll() {
    var nodeId = window.AI_TASK_NODE_ID || '';
    var queueId = 0;
    try {
        queueId = parseInt(localStorage.getItem(_dlQueueKey(nodeId)), 10) || 0;
    } catch (e) {}
    if (!queueId) return;
    if (_dlTestRunning) return; // параллельный ручной прогон уже идёт
    var dlNodes = document.querySelectorAll('#messages li[data-role="dl"]');
    // Контейнер DL-сообщения — прямой дочерний div (внутри него уже вердикт).
    var content = dlNodes.length ? dlNodes[dlNodes.length - 1].firstElementChild : null;
    if (!content) content = _appendDlMessage(getUiString('dlTesting', 'DL: тестирование…'));
    _pollDlResult(queueId, content);
}

let popup = document.getElementById("model-select-popup");
let availableModels = JSON.parse(document.getElementById("available-models-data").textContent);
let availableModelsByKey = {};
availableModels.forEach(function(model) { availableModelsByKey[model.key] = model; });
let filters = [];
let modelTags = document.getElementById("model-select-popup-models").children;

function updateModelList(filterName, newFilterState) {
    if (filters.includes(filterName) && !newFilterState) {
	filters = filters.filter(function(element) {
	    return element !== filterName;
	});
    } else if (!filters.includes(filterName) && newFilterState) {
	filters.push(filterName);
    }

    for (let i = 0; i < modelTags.length; i++) {
	let row = modelTags[i];
	let input = row.querySelector('input[name="model-select-item"]');
	if (row.dataset.modelRow !== "catalog" || !input) continue;
	let model = availableModelsByKey[input.value];
	if (!model) continue;
	let passes = true;
	filters.forEach(function(filter) {
	    if (!model.capabilities || model.capabilities[filter] !== true) passes = false;
	});

	row.style.display = passes ? "grid" : "none";
    }
}

document.getElementById("model-select-filter-vision").addEventListener("change", function(event) {
    updateModelList("vision", event.target.checked);
});

document.getElementById("model-select-filter-reasoning").addEventListener("change", function(event) {
    updateModelList("reasoning", event.target.checked);
});

document.getElementById("model-select-button").addEventListener("click", function(event) {
    event.stopPropagation();
    if (!popup.classList.contains("active")) {
	popup.classList.add("active");
    } else {
	popup.classList.remove("active");
    }
});

document.addEventListener("click", function(event) {
    if (popup.classList.contains("active") && !popup.contains(event.target)) {
	popup.classList.remove("active");
    }
});

// === window.onload — init для decide_task ===
window.onload = function () {
    console.log('Initializing WebSocket with client_id:', client_id);
    restoreInterfaceLanguage();
    restoreSelections();
    initWebSocket(renderSavedDlMessage);
    restorePersistedMessages();
    _resumePendingDlPoll();
    document.getElementById("selectLang").dispatchEvent(new Event("change"));
    initAccordionForMessages();
    updateVoiceStatus(getVoiceStatusText('ready'));
    initSelectionPersistence();
    initModelLimitsWidget();
    initFileAttach();

    var speakThinkCheckbox = document.getElementById('speakThinkContent');
    if (speakThinkCheckbox) {
        speakThinkCheckbox.addEventListener('change', function() {
            speakThinkEnabled = this.checked;
        });
    }
};
