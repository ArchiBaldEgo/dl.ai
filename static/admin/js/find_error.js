/**
 * Фронтенд страницы «В чём ошибка?» — WebSocket-чат с AI для поиска ошибок в коде.
 *
 * Общие функции (cookies, CSRF, voice, accordion, markdown, localization, etc.)
 * берутся из ai-common.js. Включая логику селекторов языка программирования /
 * темы / промпта (initProblemSelectors / fetchProblemData) — она расшарена
 * с decide_task.js (DRY, см. CLAUDE.md). Этот файл содержит только переопределения:
 * - sendMessage() — taskText, codeText, progLng, topic, preprompt, type=3
 * - simulateSend() — taskText, codeText, progLng, type=3
 * - selectLang change handler — специфичный для find_error
 * - DOMContentLoaded — initProblemSelectors + input listeners + selectLang handler
 * - window.onload — init для find_error
 */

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
    var taskInput = document.getElementById("taskText");
    var codeInput = document.getElementById("codeText");
    var progLng = document.querySelector("#selectProgLng").value;
    var topic = document.querySelector("#selectTheme").value;
    var preprompt = document.querySelector("#selectPrompt").value;
    var attachment = getAttachmentPayload();

    if (fileUploading) { alert(getUiString('fileUploading', "Загрузка файла…")); return; }

    if (!value) {
        alert(getUiString('noModelsToday', "Сегодня нет доступных моделей. Повторите позже."));
        return;
    }

    if (!taskInput.value.trim() && !codeInput.value.trim() && !attachment) {
        alert(getUiString('enterTaskOrCode', "Пожалуйста, введите условие задачи или код программы"));
        return;
    }
    if (!progLng) {
        alert(getUiString('chooseProgLangFirst', "Выберите язык программирования перед отправкой"));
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
        type: '3',
        message: taskInput.value,
        // Узел DL: по нему сервер подмешивает принятое (решённое) решение
        // как эталон «Правильная программа»; нет решённой — только промпт.
        nodeId: window.AI_TASK_NODE_ID || '',
        value: value,
        language: language,
        think: aiThinkEnabled(),
        progLng: progLng,
        topic: topic,
        code: codeInput.value,
        preprompt: preprompt
    };
    if (attachment) payload.file = attachment;
    ws.send(JSON.stringify(payload));
    if (attachment) clearPendingFile(true);

    setRequestLock(true);
    notEnter = true;
    // НЕ очищаем поля ввода в режиме «В чём ошибка» — условие задачи и код
    // должны сохраняться при смене модели ИИ (пользовательские жалобы).
    saveSharedText();
}

// === Переопределение simulateSend (type=3, taskText + codeText + progLng) ===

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
    var input = document.getElementById("taskText");
    var codeInput = document.getElementById("codeText");
    var progLng = document.querySelector("#selectProgLng").value;
    var topic = document.querySelector("#selectTheme").value;
    var preprompt = document.querySelector("#selectPrompt").value;
    var attachment = getAttachmentPayload();

    if (fileUploading) { updateVoiceStatus(getUiString('fileUploading', "Загрузка файла…")); return; }
    if (!input.value.trim() && !codeInput.value.trim() && !attachment) {
        return;
    }
    if (!progLng) {
        updateVoiceStatus(getVoiceStatusText('select_prog_lang'));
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
        type: '3',
        message: input.value,
        nodeId: window.AI_TASK_NODE_ID || '',
        value: value,
        language: language,
        think: aiThinkEnabled(),
        progLng: progLng,
        topic: topic,
        preprompt: preprompt,
        code: codeInput.value
    };
    if (attachment) payload.file = attachment;
    ws.send(JSON.stringify(payload));
    if (attachment) clearPendingFile(true);

    setRequestLock(true);
    notEnter = true;
    updateVoiceStatus(getVoiceStatusText('messageSent'));
    // НЕ очищаем поля ввода в режиме «В чём ошибка» — условие задачи и код
    // должны сохраняться при смене модели ИИ (пользовательские жалобы).
    saveSharedText();
}

// === DOMContentLoaded: initProblemSelectors + input listeners + selectLang handler ===

document.addEventListener("DOMContentLoaded", async () => {
    // Селекторы языка программирования / темы / промпта — общая логика в ai-common.js (DRY).
    var problemSelectors = initProblemSelectors('find_error');

    const taskText = document.getElementById('taskText');
    const codeText = document.getElementById('codeText');
    if (taskText) taskText.addEventListener('input', saveSharedText);
    if (codeText) codeText.addEventListener('input', saveSharedText);

    // === selectLang change handler (специфичный для find_error) ===
    document.getElementById("selectLang").addEventListener("change", async function () {
        const selectedLang = this.options[this.selectedIndex].getAttribute("language");
        const submitBtn = document.querySelector("button[type='submit']");
        if (submitBtn) submitBtn.textContent = localization[selectedLang].send;
        const clearBtn = document.querySelector("#clearContextBtn");
        if (clearBtn) clearBtn.textContent = localization[selectedLang].clear;
        const codeTextEl = document.getElementById("codeText");
        if (codeTextEl) codeTextEl.setAttribute("placeholder", getUiString('problemCodePlaceholder', 'Вставьте код программы'));
        const taskTextEl = document.getElementById("taskText");
        if (taskTextEl) taskTextEl.setAttribute("placeholder", getUiString('taskplace', 'Вставьте сюда условие задачи'));
        const testPanelLink = document.getElementById("testPanelLink");
        if (testPanelLink) {
            testPanelLink.textContent = localization[selectedLang].testPanel;
        }
        const selectType1 = document.querySelector("#selectType option:nth-child(1)");
        if (selectType1) selectType1.textContent = localization[selectedLang].chat;
        const selectType2 = document.querySelector("#selectType option:nth-child(2)");
        if (selectType2) selectType2.textContent = localization[selectedLang].decideTask;
        const selectType3 = document.querySelector("#selectType option:nth-child(3)");
        if (selectType3) selectType3.textContent = localization[selectedLang].findError;
        const checkTextEl = document.querySelector(".check-text");
        if (checkTextEl) {
            checkTextEl.textContent = localization[selectedLang].enterHint;
        }
        const prepromptEl = document.querySelector(".preprompt");
        if (prepromptEl) {
            prepromptEl.textContent = localization[selectedLang].preprompt;
        }
        const taskLabel = document.querySelector(".task");
        if (taskLabel) taskLabel.textContent = getUiString('task', 'Задача:');
        const codeLabel = document.querySelector(".codetx");
        if (codeLabel) codeLabel.textContent = getUiString('codetx', 'Код программы:');
        updateAccordionLabels();
        updateLastUpdateLabel();

        const voiceModeBtn = document.getElementById("voiceModeBtn");
        if (voiceModeBtn) voiceModeBtn.textContent = localization[selectedLang].voiceMode;

        const voiceInputBtn = document.getElementById("voiceInputBtn");
        if (voiceInputBtn) voiceInputBtn.textContent = localization[selectedLang].voiceInput;

        const voiceOutputBtn = document.getElementById("voiceOutputBtn");
        if (voiceOutputBtn) voiceOutputBtn.textContent = localization[selectedLang].voiceOutput;

        const speakThinkLabel = document.getElementById("speakThinkLabel");
        if (speakThinkLabel) speakThinkLabel.textContent = localization[selectedLang].speakThinkLabel;

        // Перелокализация селекторов языка/темы/промпта в новом UI-языке
        // (значения-иды языка-независимы; restorePageState пере-применяет выбор).
        if (problemSelectors) await problemSelectors.repopulateOnUiLanguageChange();
        saveInterfaceLanguage();
        updateVoiceStatus(getVoiceStatusText('readyForVoice'));
    });

    restoreSharedText();

    // Автозагрузка условия задачи из DL-ссылки (?nid=…): кнопка «В чём ошибка?»
    // на странице задачи ведёт сюда. Раньше nid игнорировался и поле всегда
    // оставалось пустым. Загрузка идёт ПОСЛЕ restoreSharedText и перезаписывает
    // восстановленное (в приход с задачи пользователь хочет УСЛОВИЕ этой задачи).
    if (window.AI_TASK_NODE_ID) {
        await aiLoadTaskFromUrl(document.getElementById('taskText'), { force: true });
    }
});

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

// === window.onload: init для find_error ===

window.onload = function () {
    console.log('Initializing WebSocket with client_id:', client_id);
    restoreInterfaceLanguage();
    restoreSelections();
    initWebSocket();
    restorePersistedMessages();
    // MediaRecorder инициализируется при первом нажатии на кнопку записи
    document.getElementById("selectLang").dispatchEvent(new Event("change"));
    initAccordionForMessages();
    updateVoiceStatus(getVoiceStatusText('ready'));
    initSelectionPersistence();
    initModelLimitsWidget();
    initFileAttach();

    // Инициализация чекбокса think-блоков
    const speakThinkCheckbox = document.getElementById('speakThinkContent');
    if (speakThinkCheckbox) {
        speakThinkCheckbox.addEventListener('change', function() {
            speakThinkEnabled = this.checked;
        });
    }
};
