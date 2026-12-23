/**
 * chat_template.js — страница «Чат с DLAI» (type=1).
 *
 * Общие хелперы (cookies, CSRF, voice, accordion, markdown, localization, persistence)
 * находятся в ai-common.js, который подключается ПЕРЕД этим файлом.
 * Здесь только специфика чата: sendMessage (type=1), simulateSend, selectLang handler, window.onload.
 */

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
    var attachment = getAttachmentPayload();
    if (fileUploading) { updateVoiceStatus(getUiString('fileUploading', "Загрузка файла…")); return; }
    if (!input.value.trim() && !attachment) return;

    var payload = {
        type: '1',
        message: input.value,
        value: value,
        language: language,
        think: aiThinkEnabled()
    };
    if (attachment) payload.file = attachment;
    ws.send(JSON.stringify(payload));
    setRequestLock(true);
    notEnter = true;
    updateVoiceStatus(getVoiceStatusText('messageSent'));
    input.value = '';
    autoGrowComposer();
    if (attachment) clearPendingFile(true);
}

// Поле ввода растёт под текст, но остаётся компактным: пустое — одна-две
// строки (COMPOSER_MIN_HEIGHT = height в chat.css), длинный вопрос — до
// COMPOSER_MAX_HEIGHT. В классическом виде поле тянется по flex на всю
// высоту панели, поэтому inline-height там снимаем. Пустому полю inline
// height не ставим вообще: scrollHeight у скрытого/растянутого textarea
// может оказаться большим, и композер раздувался до максимума.
var COMPOSER_MIN_HEIGHT = 64;
var COMPOSER_MAX_HEIGHT = 160;

function autoGrowComposer() {
    var input = document.getElementById('messageText');
    if (!input) return;
    if (currentAiLayout() === 'classic' || !input.value) {
        input.style.height = '';
        return;
    }
    input.style.height = 'auto';
    input.style.height = Math.max(
        COMPOSER_MIN_HEIGHT,
        Math.min(input.scrollHeight, COMPOSER_MAX_HEIGHT)
    ) + 'px';
}

var CHAT_COPY = {
    Russian: {
        emptyTitle: 'Чем помочь?',
        emptyHint: 'Выберите пример или напишите свой запрос.',

        examples: ['Объясни рекурсию на примере', 'Покажи пример кода на Python', 'Помоги разобраться в ошибке в коде']
    },
    English: {
        emptyTitle: 'How can I help?',
        emptyHint: 'Choose an example or type your own request.',

        examples: ['Explain recursion with an example', 'Show me a Python code example', 'Help me understand an error in my code']
    },
    French: {
        emptyTitle: 'Comment puis-je aider ?',
        emptyHint: 'Choisissez un exemple ou écrivez votre demande.',

        examples: ['Explique la récursivité avec un exemple', 'Montre-moi un exemple de code en Python', 'Aide-moi à comprendre une erreur dans mon code']
    }
};

function chatCopy() {
    var select = document.getElementById('selectLang');
    var option = select.options[select.selectedIndex];
    return CHAT_COPY[option && option.getAttribute('language')] || CHAT_COPY.Russian;
}

function updateChatCopy() {
    var empty = document.getElementById('chatEmpty');
    if (!empty) return;
    var copy = chatCopy();
    document.getElementById('chatEmptyTitle').textContent = copy.emptyTitle;
    document.getElementById('chatEmptyHint').textContent = copy.emptyHint;
    empty.querySelectorAll('.chat-examples button').forEach(function(button, index) {
        button.textContent = copy.examples[index];
    });
}

// === Вид интерфейса: новый (одна колонка) / классический (две панели) ======
//
// Сам переключатель (кнопка #layoutToggleBtn, localStorage 'ai-ui-layout',
// выключение chat.css, перенос селектора модели в шапку/композер) живёт в
// ai-common.js — вид общий для чата и обоих задачных режимов. Здесь остаётся
// только чат-специфика: подсказка в поле ввода, у которой в старом виде был
// многострочный t.placeholder, а в новом — короткий chatPlaceholder.
function applyChatPlaceholder() {
    var input = document.getElementById('messageText');
    var select = document.getElementById('selectLang');
    if (!input || !select) return;
    var lang = select.options[select.selectedIndex].getAttribute('language');
    var dict = localization[lang] || {};
    var text = (currentAiLayout() === 'classic')
        ? (dict.placeholder || '')
        : (dict.chatPlaceholder || '');
    input.setAttribute('placeholder', text);
}

function sendMessage(event) {
    event.preventDefault();
    if (!ws) { alert(getUiString('notConnected', "Соединение не установлено. Пожалуйста, подождите...")); return; }
    if (ws.readyState !== WebSocket.OPEN) { alert(getUiString('notConnected', "Соединение не установлено. Пожалуйста, подождите...")); return; }
    if (requestInFlight) { alert(getUiString('waitResponse', "Дождитесь ответа модели перед новым запросом.")); return; }

    var value = getSelectedModelKey();
    var language = document.querySelector("#selectLang").value;
    var input = document.getElementById("messageText");
    var attachment = getAttachmentPayload();
    if (fileUploading) { alert(getUiString('fileUploading', "Загрузка файла…")); return; }
    if (!value) { alert(getUiString('noModelsToday', "Сегодня нет доступных моделей. Повторите позже.")); return; }
    if (!input.value.trim() && !attachment) { alert(getUiString('enterMessage', "Пожалуйста, введите сообщение")); return; }
    if (attachment && attachment.kind === 'image' && !currentModelSupportsVision()) {
        alert(getUiString('fileRequiresVision', "Картинку можно приложить только к модели со зрением. Выберите другую модель."));
        clearPendingFile(false);
        updateFileUi();
        return;
    }

    var payload = {
        type: '1',
        message: input.value,
        value: value,
        language: language,
        think: aiThinkEnabled()
    };
    if (attachment) payload.file = attachment;
    ws.send(JSON.stringify(payload));
    setRequestLock(true);
    notEnter = true;
    input.value = '';
    autoGrowComposer();
    if (attachment) clearPendingFile(true);
}

// === selectLang change handler — обновляет UI на странице чата ===
document.getElementById("selectLang").addEventListener("change", function() {
    var selectedLang = this.options[this.selectedIndex].getAttribute("language");

    var submitBtn = document.querySelector("button[type='submit']");
    if (submitBtn) submitBtn.textContent = localization[selectedLang].send;

    var clearBtn = document.querySelector("#clearContextBtn");
    if (clearBtn) clearBtn.textContent = localization[selectedLang].clear;

    // Подсказка в поле ввода зависит от вида: новый чат — chatPlaceholder,
    // старый — многострочный t.placeholder (как было в репозитории).
    applyChatPlaceholder();

    var modelsButtonText = document.getElementById("model-select-button");
    if (modelsButtonText) modelsButtonText.textContent = localization[selectedLang].models;

    var testPanelLink = document.getElementById("testPanelLink");
    if (testPanelLink) testPanelLink.textContent = localization[selectedLang].testPanel;

    var opt1 = document.querySelector("#selectType option:nth-child(1)");
    if (opt1) opt1.textContent = localization[selectedLang].chat;
    var opt2 = document.querySelector("#selectType option:nth-child(2)");
    if (opt2) opt2.textContent = localization[selectedLang].decideTask;
    var opt3 = document.querySelector("#selectType option:nth-child(3)");
    if (opt3) opt3.textContent = localization[selectedLang].findError;

    var checkTextEl = document.querySelector(".check-text");
    if (checkTextEl) checkTextEl.textContent = localization[selectedLang].enterHint;

    var prepromptEl = document.querySelector(".preprompt");
    if (prepromptEl) prepromptEl.textContent = localization[selectedLang].preprompt;

    var voiceModeBtn = document.getElementById("voiceModeBtn");
    if (voiceModeBtn) voiceModeBtn.textContent = localization[selectedLang].voiceMode;
    var voiceInputBtn = document.getElementById("voiceInputBtn");
    if (voiceInputBtn) voiceInputBtn.textContent = localization[selectedLang].voiceInput;
    var voiceOutputBtn = document.getElementById("voiceOutputBtn");
    if (voiceOutputBtn) voiceOutputBtn.textContent = localization[selectedLang].voiceOutput;
    var speakThinkLabel = document.getElementById("speakThinkLabel");
    if (speakThinkLabel) speakThinkLabel.textContent = localization[selectedLang].speakThinkLabel;

    // Подписи кнопки вложения и статус файла — общий ai-common.js
    // (applySharedUiLanguageTexts → applyFileAttachLabels).

    saveInterfaceLanguage();
    updateAccordionLabels();
    updateLastUpdateLabel();
    updateLayoutToggle();
    updateVoiceStatus(getVoiceStatusText('readyForVoice'));
    updateChatCopy();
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

// === window.onload — инициализация страницы чата ===
window.onload = function() {
    var messageText = document.getElementById('messageText');
    if (!messageText) return;
    console.log('Initializing WebSocket with client_id:', client_id);
    restoreInterfaceLanguage();
    restoreSelections();
    initWebSocket();
    restorePersistedMessages();
    document.getElementById("selectLang").dispatchEvent(new Event("change"));
    initAccordionForMessages();
    // Лента раскрыта — открываем её на последнем сообщении, а не на первом.
    var messagesList = document.getElementById('messages');
    if (messagesList) messagesList.scrollTop = messagesList.scrollHeight;
    updateVoiceStatus(getVoiceStatusText('ready'));
    initSelectionPersistence();
    initModelLimitsWidget();
    // Вложение: после restoreSelections — состояние зависит от модели.
    initFileAttach();

    // Вид (новый/классический) применяет ai-common.js::initUiLayout на
    // DOMContentLoaded — кнопка #layoutToggleBtn общая для всех трёх режимов.

    var speakThinkCheckbox = document.getElementById('speakThinkContent');
    if (speakThinkCheckbox) {
        speakThinkCheckbox.addEventListener('change', function() {
            speakThinkEnabled = this.checked;
        });
    }

    messageText.addEventListener('input', autoGrowComposer);
    autoGrowComposer();

    var empty = document.getElementById('chatEmpty');
    empty.querySelectorAll('.chat-examples button').forEach(function(button) {
        button.addEventListener('click', function() {
            messageText.value = button.textContent;
            autoGrowComposer();
            messageText.focus();
        });
    });
    empty.hidden = false;

    // Условие задачи подставляется при переходе из DL по ссылке с ?nid=….
    if (window.AI_TASK_NODE_ID) {
        aiLoadTaskFromUrl(messageText, { force: true }).then(autoGrowComposer);
    }
};
