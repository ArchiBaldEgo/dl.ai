/**
 * ai-common.js — общие хелперы для всех AI-страниц (chat, decide_task, find_error).
 *
 * Подключается ПЕРЕД страничным JS через <script defer>.
 * Содержит: cookies, CSRF, WebSocket init, voice (MediaRecorder + SpeechSynthesis),
 * accordion, markdown, think-tag parsing, localization, persistence.
 *
 * Страничные файлы (chat_template.js, decide_task.js, find_error.js) переопределяют
 * sendMessage, simulateSend, initWebSocket своей реализацией.
 */

// === Глобальные переменные (общие для всех страниц) ===
var ws = null;
var client_id = resolveClientId();
var notEnter = false;
var requestInFlight = false;
var isDialoguePage = document.body.classList.contains('ai-page--dialogue');

// Голосовые переменные для MediaRecorder
var mediaRecorder = null;
var audioChunks = [];
var isListening = false;
var audioStream = null;
var speechSynthesis = window.speechSynthesis;
var currentUtterance = null;
var speakThinkEnabled = true;

// Таймер для автоматической остановки записи
var recordingTimeout = null;
var MAX_RECORDING_TIME = 30000;

// Persistence keys.
// Selections live in a cookie (ai_state) so the server can read them (e.g. to
// reopen the last tab) and they survive a localStorage reset. Task text and
// program code stay in localStorage (ai_text_shared) — too large for a cookie.
var SHARED_TEXT_KEY = 'ai_text_shared';
var AI_STATE_COOKIE = 'ai_state';
var AI_STATE_MAX_AGE = 31536000; // 1 year

// Селекты, которые сохраняем и восстанавливаем
var PERSISTED_SELECT_IDS = [
    'select',        // модель
    'selectLang',    // язык интерфейса
    'selectType',    // тип страницы (чат/решить/ошибка)
    'selectProgLng', // язык программирования
    'selectTheme',   // тема
    'selectPrompt',  // промпт
];

// === ai_state cookie (selections): {tab, lang, model, progLng, topic, prompt, voiceMode} ===

function getAiState() {
    try {
        var m = document.cookie.match(new RegExp('(?:^|; )' + AI_STATE_COOKIE + '=([^;]*)'));
        if (m && m[1]) return JSON.parse(decodeURIComponent(m[1])) || {};
    } catch (e) {}
    return {};
}

function setAiState(partial) {
    try {
        var merged = getAiState();
        for (var k in partial) {
            if (partial.hasOwnProperty(k)) merged[k] = partial[k];
        }
        document.cookie = AI_STATE_COOKIE + '=' + encodeURIComponent(JSON.stringify(merged)) +
            '; path=/; max-age=' + AI_STATE_MAX_AGE + '; SameSite=Lax';
    } catch (e) {}
}

// Откуда взялось текущее значение #select: 'manual' (пользователь выбрал сам),
// 'auto' (авто-выбор лучшей по языку/скоупу) или null — кука ещё не прочитана.
// В ai_state пишется как modelAuto: 0 — ручной выбор (сохраняется при смене
// языка/темы), 1 — автоматический (пересчитывается под новый скоуп). Старая
// кука без флага трактуется как ручной выбор.
var modelChoiceSource = null;
// Синтетический change при авто-выборе не должен сделать выбор «ручным».
var _modelAutoSelecting = false;
// Авто-выбор запросили до restoreSelections (статистика пришла раньше onload).
var _pendingScopeDefault = false;

// Сохранение всех селектов в куку ai_state (по значениям, не индексам)
function saveSelections() {
    try {
        var st = {};
        var el;
        if ((el = document.getElementById('select'))) {
            st.model = el.value;
            st.modelAuto = modelChoiceSource === 'manual' ? 0 : 1;
        }
        if ((el = document.getElementById('selectLang')) && el.selectedIndex >= 0) {
            st.lang = el.options[el.selectedIndex].getAttribute('language');
        }
        if ((el = document.getElementById('selectType')) && el.selectedIndex >= 0) {
            var opt = el.options[el.selectedIndex];
            st.tab = opt ? (opt.getAttribute('data-link') || '') : '';
        }
        if ((el = document.getElementById('selectProgLng'))) st.progLng = el.value;
        if ((el = document.getElementById('selectTheme'))) st.topic = el.value;
        if ((el = document.getElementById('selectPrompt'))) st.prompt = el.value;
        var voiceControls = document.getElementById('voiceControls');
        st.voiceMode = (voiceControls && voiceControls.style.display !== 'none') ? 1 : 0;
        setAiState(st);
    } catch (e) {}
}

// Восстановление селектов из куки ai_state.
// progLng/topic/prompt восстанавливаются page-specific restorePageState() после
// заполнения селектов; здесь — модель, голосовой режим (язык — в restoreInterfaceLanguage).

// Модельный идентификатор без регистра и разделителей: ключи и title'ы,
// различающиеся только подчёркиваниями/пробелами/дефисами/регистром,
// считаются одной моделью.
function normalizeModelId(value) {
    return String(value || '').toLowerCase().replace(/[-_ ]+/g, '');
}

function findSelectOptionByModel(sel, stored) {
    var opt = Array.from(sel.options).find(function (o) { return o.value === stored; });
    if (opt) return opt;
    // Протухший/переименованный ключ (кука живёт 1 год): совпадаем по нормализации
    // — тогда селект тихо не «падает» на серверный дефолт, а показывает ту же модель.
    var target = normalizeModelId(stored);
    return target ? Array.from(sel.options).find(function (o) {
        return o.value && normalizeModelId(o.value) === target;
    }) : null;
}

function restoreSelections() {
    var modelRestored = false;
    try {
        var st = getAiState();
        // modelAuto === 1 → модель выбрана автоматически: НЕ восстанавливаем её
        // (дефолт пересчитается по восстановленному языку/скоупу). Явный 0 или
        // старая кука без флага — ручной выбор, возвращаем как раньше.
        if (st.model && st.modelAuto !== 1) {
            var sel = document.getElementById('select');
            if (sel) {
                var opt = findSelectOptionByModel(sel, st.model);
                if (opt) {
                    sel.selectedIndex = opt.index;
                    modelRestored = true;
                    if (opt.value !== st.model) {
                        // Селект не совпал с сохранённым — переписываем куку валидным
                        // ключом (лечение переименований прошло у всех сразу).
                        setAiState({ model: opt.value });
                    }
                } else {
                    // Ключ вовсе не опознан: селект остаётся на серверном дефолте
                    // (selected), куку переписываем реальным значением — иначе мусор
                    // в ai_state пережил бы год тишины.
                    setAiState({ model: sel.value });
                }
            }
        }
        if (st.voiceMode === 1) {
            var voiceControls = document.getElementById('voiceControls');
            if (voiceControls && voiceControls.style.display === 'none') toggleVoiceControls();
        }
    } catch (e) {}
    if (modelChoiceSource === null) {
        modelChoiceSource = modelRestored ? 'manual' : 'auto';
    }
    // Авто-выбор откладывался, пока кука не прочитана, — досчитываем теперь.
    if (_pendingScopeDefault) {
        _pendingScopeDefault = false;
        selectBestModelForScope();
    }
}

// Сохранение при изменении любого селекта
// === Кнопка Think (переключатель рассуждений для Ollama-моделей) ===
// Ollama умеет глушить/включать рассуждения полем think
// (docs.ollama.com/capabilities/thinking): ВЫКЛ = think:false («request no
// thinking output»), ВКЛ = think:true. Поле в WS-конверт уходит ТОЛЬКО у
// Ollama_* — остальным провайдерам API-переключателя нет. Состояние живёт в
// куке ai_state (как voiceMode), по умолчанию — выкл.
var AI_THINK_STATE_KEY = 'think';

function getThinkOn() {
    return getAiState()[AI_THINK_STATE_KEY] === 1;
}

// Видимость и подпись кнопки: показываем только при модели Ollama_*.
function refreshThinkToggleVisibility() {
    var btn = document.getElementById('thinkToggleBtn');
    var sel = document.getElementById('select');
    if (!btn || !sel) return;
    btn.hidden = (sel.value || '').indexOf('Ollama_') !== 0;
    btn.classList.toggle('ai-think-on', getThinkOn());
    updateThinkToggleLabel();
}

function updateThinkToggleLabel() {
    var btn = document.getElementById('thinkToggleBtn');
    if (!btn) return;
    var on = getThinkOn();
    btn.textContent = getUiString('thinkLabel', 'Think');
    btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    // Состояние читаем из всплывающей подсказки: chip держим коротким.
    btn.title = getUiString(on ? 'thinkOnTitle' : 'thinkOffTitle',
        on ? 'Включить рассуждения модели (think=true)'
           : 'Выключить рассуждения модели (think=false)');
}

function initThinkToggle() {
    var btn = document.getElementById('thinkToggleBtn');
    var sel = document.getElementById('select');
    if (!btn || !sel || btn.dataset.aiThinkInit) return;
    btn.dataset.aiThinkInit = '1';
    btn.addEventListener('click', function () {
        setAiState({ think: getThinkOn() ? 0 : 1 });
        refreshThinkToggleVisibility();
    });
    // restoreSelections ставит selectedIndex программно (change не диспатчится),
    // поэтому первичный пересчёт делаем здесь, после restoreSelections.
    sel.addEventListener('change', refreshThinkToggleVisibility);
    refreshThinkToggleVisibility();
}

// Для WS-конвертов страниц: undefined — кнопка скрыта (модель не Ollama) и
// поле think в JSON.stringify не попадёт; иначе true/false состояния кнопки.
function aiThinkEnabled() {
    var btn = document.getElementById('thinkToggleBtn');
    if (!btn || btn.hidden) return undefined;
    return getThinkOn();
}

function initSelectionPersistence() {
    // Ручной выбор модели — единственное место, где modelChoiceSource
    // становится 'manual' (авто-выбор диспатчит change под флагом
    // _modelAutoSelecting). Регистрируем ДО общих слушателей сохранения и
    // сохраняем сами — иначе modelAuto успел бы записаться как «авто».
    var modelSelect = document.getElementById('select');
    if (modelSelect) {
        modelSelect.addEventListener('change', function () {
            if (_modelAutoSelecting) return;
            modelChoiceSource = 'manual';
            saveSelections();
        });
    }
    for (var i = 0; i < PERSISTED_SELECT_IDS.length; i++) {
        if (PERSISTED_SELECT_IDS[i] === 'select') continue;
        var el = document.getElementById(PERSISTED_SELECT_IDS[i]);
        if (el) {
            el.addEventListener('change', saveSelections);
        }
    }
    // Сохраняем голосовой режим при переключении
    var voiceBtn = document.getElementById('voiceModeBtn');
    if (voiceBtn) {
        voiceBtn.addEventListener('click', function() {
            setTimeout(saveSelections, 100);
        });
    }
    // Общая локализация строк вне страничных апплаеров (optgroup-лейблы,
    // aria, модалка справки) — на изменении языка и на первом рендере.
    var langSel = document.getElementById('selectLang');
    if (langSel) langSel.addEventListener('change', applySharedUiLanguageTexts);
    applySharedUiLanguageTexts();
    // Цифры статистики и сортировка каталога по качеству — общий механизм
    // всех клиентских страниц (base_chat.html).
    initModelSelectorStats();
    initThinkToggle();
}

// === Статистика и порядок селектора моделей ===
// Каталог — ОДИН плоский список, сервер сортирует его по убыванию качества
// (ai/views.py::_build_model_selector). Цифры (% решённых · среднее время)
// показываются ТОЛЬКО когда статистика реально относится к выбранному скоупу:
//   чат (нет #selectProgLng) — цифр нет вообще;
//   «Реши задачу»/«В чём ошибка»: язык выбран и по нему есть данные — цифры
//   языка; язык+тема с данными — цифры темы; данных по скоупу нет — цифр нет.
// Ранжирование (порядок и авто-выбор) отделено от показа: без скоуп-данных
// падаем на глобальный агрегат из data-атрибутов
// (model_health.get_available_model_options: языковые scoped-строки).
// Модели без данных — в конце, по алфавиту. Цифры видны только в раскрытом
// списке; закрытый селектор показывает чистые названия.

function modelOptionStats(opt) {
    var avg = parseFloat(opt.getAttribute('data-avg-seconds'));
    var pct = parseFloat(opt.getAttribute('data-percent-solved'));
    return {
        avgSeconds: isNaN(avg) ? null : avg,
        percentSolved: isNaN(pct) ? null : pct,
    };
}

// === Скоуп-статистика задачных страниц (язык[, тема]) ===
// Цифры и порядок моделей на «Реши задачу»/«В чём ошибка» берутся из ответа
// /ai/api/model-stats/?progLng=&topic= — статистика по ВЫБРАННОМУ языку и
// теме (map по model_key), а не из глобальных data-атрибутов. Гонка ответов:
// применяется только ответ последнего запрошенного скоупа.
var scopedStatsMap = null;
var scopedStatsScope = null;
// 'scoped' — цифры и порядок по выбранному скоупу;
// 'global' — цифр нет, порядок и авто-выбор по глобальному агрегату.
var scopedStatsMode = 'global';
// Хук перезамера ширины селекта моделей (ставится в initModelSelectorStats):
// пришедшая статистика меняет ширину раскрытого списка — резервируем заново.
var _reserveModelSelectWidthHook = null;

function scopedModelOptionStats(opt) {
    var s = (scopedStatsMap && scopedStatsMap[opt.value]) || null;
    return {
        avgSeconds: s && s.avg_seconds != null ? s.avg_seconds : null,
        percentSolved: s && s.percent_solved != null ? s.percent_solved : null,
    };
}

// Есть ли хоть один непустой показатель в карте скоупа.
function scopeStatsHaveData(map) {
    if (!map) return false;
    for (var key in map) {
        if (!map.hasOwnProperty(key)) continue;
        var s = map[key];
        if (s && (s.avg_seconds != null || s.percent_solved != null)) return true;
    }
    return false;
}

// Цифры ДЛЯ ПОКАЗА в раскрытом списке: только фактический скоуп. В чате и в
// глобальном фолбэке цифр нет (пользователь просил не светить их без языка).
function displayStatsForOption(opt) {
    if (!document.getElementById('selectProgLng')) {
        return { avgSeconds: null, percentSolved: null };
    }
    if (scopedStatsMode !== 'scoped') {
        return { avgSeconds: null, percentSolved: null };
    }
    return scopedModelOptionStats(opt);
}

// Цифры ДЛЯ РАНЖИРОВАНИЯ/АВТО-ВЫБОРА: скоуп, если он дал данные, иначе
// глобальный агрегат сервера (в чате — только он; сортировка там не зовётся).
function rankingStatsForOption(opt) {
    if (document.getElementById('selectProgLng') && scopedStatsMode === 'scoped') {
        return scopedModelOptionStats(opt);
    }
    return modelOptionStats(opt);
}

function updateScopedModelStats() {
    var progLng = document.getElementById('selectProgLng');
    if (!progLng) return;  // чат: цифр нет вовсе, дефолт — серверный
    var languageId = progLng.value;
    var theme = document.getElementById('selectTheme');
    var topicId = theme ? theme.value : '';
    scopedStatsScope = languageId + '|' + topicId;
    var scope = scopedStatsScope;

    // Язык не выбран: запроса нет. Глобальный режим — цифры скрыты, порядок и
    // дефолт по глобальному агрегату (лучшая по всем языкам, где есть данные).
    if (!languageId) {
        scopedStatsMap = null;
        scopedStatsMode = 'global';
        stripModelOptionSuffixes();
        sortModelOptionsByStats();
        selectBestModelForScope();
        if (_reserveModelSelectWidthHook) _reserveModelSelectWidthHook();
        return;
    }

    var url = new URL('/ai/api/model-stats/', window.location.origin);
    url.searchParams.set('progLng', languageId);
    if (topicId) url.searchParams.set('topic', topicId);
    fetch(url.toString())
        .then(function (response) {
            if (!response.ok) throw new Error('HTTP error! status: ' + response.status);
            return response.json();
        })
        .then(function (data) {
            // Гонка: применяем ответ, только если скоуп запроса ещё актуален.
            if (scopedStatsScope !== scope) return;
            var map = (data && data.stats) || {};
            var hasData = scopeStatsHaveData(map);
            scopedStatsMap = hasData ? map : null;
            scopedStatsMode = hasData ? 'scoped' : 'global';
            // Суффиксы строятся заново на открытии списка — снимаем старые.
            stripModelOptionSuffixes();
            // Тема без статистики: порядок и выбор не трогаем — иначе список
            // прыгал бы на глобальную сортировку при каждом выборе темы.
            if (hasData || !topicId) sortModelOptionsByStats();
            // Дефолт считается по ЯЗЫКУ. При выбранной теме авто-выбор не
            // делаем: остаётся лучшая модель языка (цифры темы — только показ).
            if (!topicId) selectBestModelForScope();
            if (_reserveModelSelectWidthHook) _reserveModelSelectWidthHook();
        })
        .catch(function (error) {
            console.error('Error fetching model stats:', error);
            if (scopedStatsScope !== scope) return;
            scopedStatsMap = null;
            scopedStatsMode = 'global';
            stripModelOptionSuffixes();
            if (!topicId) {
                sortModelOptionsByStats();
                selectBestModelForScope();
            }
            if (_reserveModelSelectWidthHook) _reserveModelSelectWidthHook();
        });
}

// Человекочитаемый суффикс названия: «Model X    95% · 12с» — только целые
// числа (десятичные отбрасываются). Процент и секунды — ДВЕ независимые
// колонки, прижатые вправо; единицы (% и с) стоят в КАЖДОЙ строке сразу за
// числом, поэтому их глифы тоже образуют ровные столбцы. В заголовке группы
// единиц нет: подпись браузер рендерит отдельной строкой с другим отступом,
// и над колонками опций она строго не встаёт.
//
// Выравнивание — по ПИКСЕЛЯМ, не по числу символов: в пропорциональном
// шрифте пробел (~3.5px) и цифра (~7.9px) разной ширины, поэтому «95» и
// «100» съезжали, а секунды уезжали вслед за процентом. Добиваем строку
// набором пробелов разной ширины (figure space = ширина цифры, NBSP, thin,
// hair) до вычисленной колонки — точность меньше пикселя. Canvas недоступен
// → посимвольный запасной вариант (приблизительно). Если данных по модели
// нет вообще — суффикс не показывается (голое название); если есть только
// один показатель — показывается только он, но колонки не смещаются.
// Идемпотентен: базовое название кешируется в data-base-title.

// Неразрывный пробел: обычные пробелы в <option> схлопываются, NBSP — нет.
var NBSP = '\u00A0';
// Figure space (U+2007) по метрике равен цифре; thin/hair — для остатка
// меньше пробела.
var FIGURE_SPACE = '\u2007';
var THIN_SPACE = '\u2009';
var HAIR_SPACE = '\u200A';
// Минимальный зазор название → столбец данных, в NBSP.
var MODEL_STAT_GAP_MIN = 3;

var _statMeasureCtx = null;

// Ширина текста шрифтом селекта моделей — для пиксельного добивания названий
// до одного столбца. Canvas measureText даёт метрику того же шрифта, которым
// рендерятся опции. Недоступен → 0, вызывающий код падает на посимвольный
// запасной вариант.
function measureStatText(text) {
    var select = document.getElementById('select');
    if (!select || !document.createElement) return 0;
    if (!_statMeasureCtx) {
        var canvas = document.createElement('canvas');
        _statMeasureCtx = canvas.getContext ? canvas.getContext('2d') : null;
    }
    if (!_statMeasureCtx) return 0;
    var style = window.getComputedStyle(select);
    _statMeasureCtx.font = [style.fontStyle, style.fontWeight, style.fontSize, style.fontFamily].join(' ');
    return _statMeasureCtx.measureText(text).width;
}

// n неразрывных пробелов (посимвольный запасной вариант, n <= 0 → пусто).
function padStat(n) {
    return n > 0 ? new Array(n + 1).join(NBSP) : '';
}

// Доступные пробельные символы и их ширина — от широких к узким. Figure
// space в большинстве шрифтов равен ширине цифры, поэтому цифровые колонки
// добиваются им без остатка; hair space закрывает остаток меньше пробела.
function statSpaceUnits() {
    var units = [];
    [FIGURE_SPACE, NBSP, THIN_SPACE, HAIR_SPACE].forEach(function (ch) {
        var w = measureStatText(ch);
        if (w > 0.05) units.push({ ch: ch, w: w });
    });
    units.sort(function (a, b) { return b.w - a.w; });
    return units;
}

// Пробелы ровно на targetPx с точностью меньше ширины самого узкого из
// доступных пробелов. Отрицательное/нулевое → пусто.
function padStatPx(targetPx, units) {
    if (!(targetPx > 0) || !units.length) return '';
    var out = '';
    var remaining = targetPx;
    for (var i = 0; i < units.length; i++) {
        var w = units[i].w;
        var count = Math.floor(remaining / w + 1e-6);
        if (count > 0) {
            out += new Array(count + 1).join(units[i].ch);
            remaining -= count * w;
        }
    }
    return out;
}

// Вешает суффикс на одну опцию по заранее посчитанным колонкам (cols).
// Вызывается из applyModelOptionSuffixes вторым проходом: колонки считаются
// по ВСЕМ опциям селекта, иначе каждая строка выравнивалась бы сама по себе.
// Столбец данных стартует от maxTitleW + минимальный зазор — иначе у самой
// длинной строки зазор был бы, а у остальных нет, и столбец съезжал бы.
// Процент и секунды прижаты вправо; единицы идут сразу за числом.
function applyModelOptionSuffix(item, cols) {
    var text = item.title;
    if (!item.hasStats) {
        item.opt.textContent = text;
        return;
    }
    if (cols.pixels) {
        text += padStatPx(cols.dataStart - item.titleW, cols.units);
        if (item.pct) {
            text += padStatPx(cols.pctW - item.pctW, cols.units) + item.pct + '%';
        } else if (item.sec) {
            // Процента нет — молча резервируем его колонку (цифры + «%» +
            // разделитель), чтобы секунды стояли в общем столбце.
            text += padStatPx(cols.pctW + cols.pctUnitW + cols.sepW, cols.units);
        }
        if (item.sec) {
            if (item.pct) text += cols.separator;
            text += padStatPx(cols.secW - item.secW, cols.units) + item.sec + cols.secUnit;
        }
    } else {
        // Запасной посимвольный вариант (canvas/шрифт недоступны).
        text += padStat(Math.max(MODEL_STAT_GAP_MIN, cols.maxTitleLen + MODEL_STAT_GAP_MIN - item.title.length));
        if (item.pct) {
            text += padStat(cols.pctChars - item.pct.length) + item.pct + '%';
        } else if (item.sec) {
            text += padStat(cols.pctChars + 4);  // «%» и « · »
        }
        if (item.sec) {
            if (item.pct) text += NBSP + '·' + NBSP;
            text += padStat(cols.secChars - item.sec.length) + item.sec + cols.secUnit;
        }
    }
    item.opt.textContent = text;
}

// Суффиксы доступны на всех клиентских страницах, где есть селектор моделей;
// цифры появляются только у фактического скоупа (см. displayStatsForOption).
function modelSuffixesEnabled() {
    return !!document.getElementById('model-select-popup-models');
}

// Суффикс статистики вешается на все опции селектора, у которых есть данные
// скоупа. Два прохода: первый собирает по всем опциям ширины колонок
// (название, процент, время), второй вешает суффиксы — тогда данные во всех
// строках стоят ровно в одном столбце, а не «каждая строка сама по себе».
function applyModelOptionSuffixes() {
    var modelSelect = document.getElementById('model-select-popup-models');
    if (!modelSelect || !modelSuffixesEnabled()) return;
    var items = [];
    var cols = {
        maxTitleW: 0, maxTitleLen: 0,
        pctW: 0, pctChars: 0, secW: 0, secChars: 0,
        nbspW: 0, pixels: false, units: [],
    };
    Array.prototype.forEach.call(modelSelect.children, function (opt) {
        var input = opt.querySelector('input');
        
        if (!input.value) return;  // заглушка «Сегодня нет доступных моделей» — не модель
        if (!input.hasAttribute('data-base-title')) {
            input.setAttribute('data-base-title', input.textContent.trim());
        }
        var title = input.getAttribute('data-base-title');
        var stats = displayStatsForOption(input);
        var item = {
            opt: input,
            title: title,
            // Десятичные отбрасываем (Math.floor) — в строках целые числа.
            pct: stats.percentSolved !== null ? String(Math.floor(stats.percentSolved)) : '',
            sec: stats.avgSeconds !== null ? String(Math.floor(stats.avgSeconds)) : '',
        };
        item.hasStats = !!(item.pct || item.sec);
        if (!item.hasStats) return;
        item.titleW = measureStatText(title);
        item.pctW = item.pct ? measureStatText(item.pct) : 0;
        item.secW = item.sec ? measureStatText(item.sec) : 0;
        cols.maxTitleW = Math.max(cols.maxTitleW, item.titleW);
        cols.maxTitleLen = Math.max(cols.maxTitleLen, title.length);
        if (item.pct) {
            cols.pctW = Math.max(cols.pctW, item.pctW);
            cols.pctChars = Math.max(cols.pctChars, item.pct.length);
        }
        if (item.sec) {
            cols.secW = Math.max(cols.secW, item.secW);
            cols.secChars = Math.max(cols.secChars, item.sec.length);
        }
        items.push(item);
    });
    if (!items.length) return;
    cols.units = statSpaceUnits();
    cols.nbspW = measureStatText(NBSP);
    cols.secUnit = getUiString('statSeconds', 'с');
    // Пиксельная раскладка возможна, только если шрифт замеряется и есть
    // хотя бы один пробельный символ ненулевой ширины.
    cols.pixels = cols.units.length > 0 && cols.nbspW > 0;
    if (cols.pixels) {
        cols.dataStart = cols.maxTitleW + MODEL_STAT_GAP_MIN * cols.nbspW;
        cols.pctUnitW = measureStatText('%');
        cols.separator = NBSP + '·' + NBSP;
        cols.sepW = measureStatText(cols.separator);
    }
    items.forEach(function (item) { applyModelOptionSuffix(item, cols); });
}

// Обратное применение: закрытый селектор показывает чистые названия
// (единая компактная ширина на всех страницах), статистика видна только
// в развёрнутом списке.
function stripModelOptionSuffixes() {
    var modelSelect = document.getElementById('model-select-popup-models');
    if (!modelSelect) return;
    Array.prototype.forEach.call(modelSelect.children, function (opt) {
        var input = opt.querySelector('input');

        var base = input.getAttribute('data-base-title');
        if (base !== null && base !== undefined) {
            opt.querySelector('span').textContent = base;
        }
    });
}

// Пересортировка КАТАЛОГА (прямые <option> в #select) по убыванию качества.
// Формула — та же, что в ai/services/model_stats.py::quality_scores:
// 0.5 * (1 - avg/maxAvg) + 0.5 * (pct/100); модели без данных — в конце,
// по алфавиту. Личные optgroup'ы (mine/shared/public) не трогаем — они
// остаются ниже каталога. Выбранная модель сохраняется по значению.
function sortModelOptionsByStats() {
    var modelSelect = document.getElementById('select');
    if (!modelSelect) return;
    var selectedValue = modelSelect.value;

    var catalog = Array.prototype.filter.call(modelSelect.children, function (el) {
        return el.tagName === 'OPTION' && el.value;
    });
    if (catalog.length < 2) return;

    var maxAvg = 0;
    catalog.forEach(function (opt) {
        var s = rankingStatsForOption(opt);
        if (s.avgSeconds !== null && s.avgSeconds > maxAvg) maxAvg = s.avgSeconds;
    });

    function scoreOf(opt) {
        var s = rankingStatsForOption(opt);
        if (s.avgSeconds === null && s.percentSolved === null) return null;
        var total = 0;
        if (s.avgSeconds !== null && maxAvg > 0) total += 0.5 * (1 - s.avgSeconds / maxAvg);
        if (s.percentSolved !== null) total += 0.5 * (s.percentSolved / 100);
        return total;
    }

    function titleOf(opt) {
        return (opt.getAttribute('data-base-title') || opt.textContent || '')
            .trim().toLowerCase();
    }

    function compare(a, b) {
        var sa = scoreOf(a);
        var sb = scoreOf(b);
        if (sa === null && sb !== null) return 1;
        if (sa !== null && sb === null) return -1;
        if (sa !== null && sb !== null && sa !== sb) return sb - sa;
        var ta = titleOf(a);
        var tb = titleOf(b);
        if (ta !== tb) return ta < tb ? -1 : 1;
        if (a.value === b.value) return 0;
        return a.value < b.value ? -1 : 1;
    }

    catalog.sort(compare);
    // Вставляем каталог перед первым optgroup (личные модели остаются ниже);
    // если групп нет — в конец.
    var firstGroup = null;
    for (var i = 0; i < modelSelect.children.length; i++) {
        if (modelSelect.children[i].tagName === 'OPTGROUP') {
            firstGroup = modelSelect.children[i];
            break;
        }
    }
    catalog.forEach(function (opt) { modelSelect.insertBefore(opt, firstGroup); });
    if (selectedValue) modelSelect.value = selectedValue;
}

// Авто-выбор лучшей модели текущего скоупа (при смене языка / без языка).
// Ручной выбор пользователя неприкосновенен; при неясной куке (onload ещё
// не прочитал её) решение откладывается до restoreSelections.
function selectBestModelForScope() {
    if (modelChoiceSource === 'manual') return;
    if (modelChoiceSource === null) {
        _pendingScopeDefault = true;
        return;
    }
    var modelSelect = document.getElementById('select');
    if (!modelSelect) return;
    var catalog = Array.prototype.filter.call(modelSelect.children, function (el) {
        return el.tagName === 'OPTION' && el.value;
    });
    if (!catalog.length) return;

    var maxAvg = 0;
    catalog.forEach(function (opt) {
        var s = rankingStatsForOption(opt);
        if (s.avgSeconds !== null && s.avgSeconds > maxAvg) maxAvg = s.avgSeconds;
    });

    var bestValue = '';
    var bestScore = null;
    catalog.forEach(function (opt) {
        var s = rankingStatsForOption(opt);
        if (s.avgSeconds === null && s.percentSolved === null) return;
        var score = 0;
        if (s.avgSeconds !== null && maxAvg > 0) score += 0.5 * (1 - s.avgSeconds / maxAvg);
        if (s.percentSolved !== null) score += 0.5 * (s.percentSolved / 100);
        if (bestScore === null || score > bestScore) {
            bestScore = score;
            bestValue = opt.value;
        }
    });
    // Данных нет вовсе — остаётся серверный дефолт (DEFAULT_MODEL_KEY/первая).
    if (!bestValue) return;
    modelChoiceSource = 'auto';
    if (modelSelect.value === bestValue) return;

    _modelAutoSelecting = true;
    try {
        modelSelect.value = bestValue;
        // Синтетический change обновляет зависимые виджеты (think, PDF,
        // лимиты), но не делает выбор ручным (гейт по _modelAutoSelecting).
        modelSelect.dispatchEvent(new Event('change'));
    } finally {
        _modelAutoSelecting = false;
    }
    saveSelections();
}

function initModelSelectorStats() {
    var modelSelect = document.getElementById('select');
    if (!modelSelect) return;

    /*
    Array.prototype.forEach.call(modelSelect.children, function (opt) {
        var input = opt.querySelector('input');
        var span = opt.querySelector('span');

        var dataPercentSolved = input.getAttribute('data-percent-solved');
        var dataAverageSeconds = input.getAttribute('data-avg-seconds');
        console.log(dataPercentSolved);
        if (dataPercentSolved) {
            span.textContent += " | " + dataPercentSolved + "% " + dataAverageSeconds + "s";

        }
    });
    */

    // Слушатели статистики вешаются ВСЕГДА, даже если какая-то optgroup
    // пуста/отсутствует: пустой каталог не должен выключать цифры у
    // оставшихся опций (раньше ранний return по отсутствующему элементу
    // сортировки выключал цифры везде).
    // Цифры статистики (целые; единицы «%» и «с» — в каждой строке) видны
    // ТОЛЬКО в развёрнутом списке: нативный select рендерит опции в момент
    // открытия, поэтому суффиксы вешаем на открытие (mousedown — мышь,
    // keydown — клавиатура: Enter/Space/стрелки/F4) и снимаем при закрытии
    // (change/blur/Escape). Закрытый селектор показывает чистые названия —
    // одинаковая компактная ширина на всех страницах.
    modelSelect.addEventListener('pointerdown', applyModelOptionSuffixes);
    modelSelect.addEventListener('mousedown', applyModelOptionSuffixes);
    modelSelect.addEventListener('keydown', function (event) {
        if (event.key === 'Escape') {
            stripModelOptionSuffixes();
        } else {
            applyModelOptionSuffixes();
        }
    });
    modelSelect.addEventListener('change', stripModelOptionSuffixes);
    modelSelect.addEventListener('blur', stripModelOptionSuffixes);

    // Закрытие списка «клик мимо селекта» не даёт ни change (значение то же),
    // ни blur (фокус остаётся на селекте) — суффиксы висели в закрытом
    // селекте до первого клика по странице. Снимаем их сразу: любой
    // pointerdown/click вне селекта закрывает список — момент закрытия.
    // Синтетический click по самому селекту (браузер стреляет им после выбора
    // опции в нативном списке) отличается от «открывающего» клика флагом
    // pointerdown: так выбор ТОЙ ЖЕ опции (без change) тоже снимает суффиксы.
    var selectPointerActive = false;
    modelSelect.addEventListener('pointerdown', function () { selectPointerActive = true; });
    document.addEventListener('pointerdown', function (event) {
        if (!modelSelect.contains(event.target)) stripModelOptionSuffixes();
    }, true);
    document.addEventListener('click', function (event) {
        var onModelSelect = modelSelect.contains(event.target);
        if (!onModelSelect || !selectPointerActive) stripModelOptionSuffixes();
        selectPointerActive = false;
    }, true);

    stripModelOptionSuffixes();

    // Стабильная ширина окна селектора: суффиксы статистики в закрытом виде
    // сняты, но нативный select следует ширине самой широкой опции, поэтому
    // при раскрытии (суффиксы вешаются на открытие) он «распрыгивается».
    // Резервируем min-width по самому широкому состоянию (с суффиксами,
    // уже с учётом CSS max-width) — закрытое окно всегда размером с раскрытый
    // список. Замер повторяется на resize (max-width в % от контейнера) и на
    // смене языка (единица «с»/«s» меняет длину суффикса).
    function reserveModelSelectWidth() {
        applyModelOptionSuffixes();
        var w = Math.ceil(modelSelect.getBoundingClientRect().width);
        stripModelOptionSuffixes();
        if (w > 0) modelSelect.style.minWidth = w + 'px';
    }
    _reserveModelSelectWidthHook = reserveModelSelectWidth;
    reserveModelSelectWidth();
    var resizeTimer = null;
    window.addEventListener('resize', function () {
        if (resizeTimer) clearTimeout(resizeTimer);
        resizeTimer = setTimeout(reserveModelSelectWidth, 200);
    });

    var selectLangEl = document.getElementById('selectLang');
    if (selectLangEl) {
        selectLangEl.addEventListener('change', reserveModelSelectWidth);
    }
}

// === Selectors: programming language / topic / prompt (shared by find-error & solve-problem) ===
// Логика выбора языка программирования / темы / промпта вынесена из find_error.js,
// чтобы /ai/solve-problem/ переиспользовал её без копипасты (DRY, см. CLAUDE.md).
// Состояние (progLng/topic/prompt) сохраняется в куке ai_state через savePageState.
var PROBLEM_DATA_KEY = 'ai_problem_data_cache';
var problemData = null;

// Причина отказа API-запроса человеческим текстом: JSON {"error": ...}
// (наши 403 с причиной), иначе — тело ответа. Обрезка — чтобы HTML-страница
// ошибки не раздувала интерфейс.
async function readApiErrorText(response) {
    var raw = '';
    try { raw = await response.text(); } catch (e) {}
    var text = raw || '';
    try {
        var parsed = JSON.parse(text);
        if (parsed && parsed.error) text = String(parsed.error);
    } catch (e) {}
    text = (text || '').replace(/\s+/g, ' ').trim();
    if (text.length > 300) text = text.slice(0, 300) + '…';
    return text || ('HTTP ' + response.status);
}

async function fetchProblemData() {
    if (problemData) return problemData;
    try {
        const cached = sessionStorage.getItem(PROBLEM_DATA_KEY);
        if (cached) {
            const parsed = JSON.parse(cached);
            // Only use cache if it has actual data (non-empty languages)
            if (parsed && parsed.languages && parsed.languages.length > 0) {
                problemData = parsed;
                return problemData;
            }
        }
    } catch (e) {}

    try {
        const uiLang = document.getElementById('selectLang').value || 'Русский';
        const url = new URL('/ai/api/problem-data/', window.location.origin);
        url.searchParams.set('ui_language', uiLang);
        const response = await fetch(url.toString());
        if (!response.ok) {
            // Причина отказа (403 — доступ закрыт, 5xx — сбой) должна быть
            // ВИДНА: иначе селекторы молча пустые и непонятно, что случилось.
            throw new Error(await readApiErrorText(response));
        }
        const data = await response.json();
        problemData = data;
        try {
            sessionStorage.setItem(PROBLEM_DATA_KEY, JSON.stringify(data));
        } catch (e) {}
        return data;
    } catch (error) {
        console.error('Error fetching problem data:', error);
        var reason = (error && error.message) ? error.message : '';
        return {
            languages: [], topics: [], prompts: [], shared_prompts: [],
            error: reason
        };
    }
}

// Инициализирует селекторы #selectProgLng/#selectTheme/#selectPrompt на странице.
// mode — режим страницы ('solve' | 'find_error'); промпты с чужим mode скрываются
// из селектора промптов (общие промпты не фильтруются — режимные SharedPrompt
// не попадают в /ai/api/problem-data/ и на сервере).
// Если хоть одного элемента нет (например, на /ai/chat/) — no-op, возвращает null.
// Возвращает handle с repopulateOnUiLanguageChange() для перелокализации при смене UI-языка.
function initProblemSelectors(mode) {
    mode = mode || '';
    var selectProgLng = document.getElementById('selectProgLng');
    var selectTheme = document.getElementById('selectTheme');
    var selectPrompt = document.getElementById('selectPrompt');
    if (!selectProgLng || !selectTheme || !selectPrompt) return null;

    function setSelectEnabled(selectElement, enabled) {
        if (!selectElement) return;
        selectElement.disabled = !enabled;
    }

    function selectFirstIfSingle(selectElement) {
        // Placeholder («Выберите …», value="") уже добавлен, поэтому одна
        // реальная опция даёт options.length === 2. Выбираем единственную
        // НЕПУСТУЮ опцию — так препромпт темы подставляется студенту сразу,
        // без ручного выбора (и то же работает для единственного языка/темы).
        if (!selectElement) return;
        const realOptions = Array.prototype.filter.call(
            selectElement.options,
            function (option) { return option.value !== ''; }
        );
        if (realOptions.length === 1) {
            selectElement.value = realOptions[0].value;
        }
    }

    function populateLanguages(languages) {
        // Пустой список + причина отказа (403/5xx) — показываем ПРИЧИНУ в
        // первой опции: иначе «выбор языка не работает» без объяснений.
        // textContent (не innerHTML): причина может прийти с сервера.
        var placeholder = getUiString('chooseLanguage', 'Выберите язык');
        if ((!languages || languages.length === 0) && problemData && problemData.error) {
            placeholder = problemData.error;
        }
        selectProgLng.innerHTML = '';
        var placeholderOption = document.createElement('option');
        placeholderOption.value = '';
        placeholderOption.textContent = placeholder;
        selectProgLng.appendChild(placeholderOption);
        if (languages && languages.length > 0) {
            languages.forEach(lang => {
                const option = new Option(lang.language_name, lang.id);
                selectProgLng.appendChild(option);
            });
        }
        selectFirstIfSingle(selectProgLng);
    }

    function populateTopics(languageId) {
        selectTheme.innerHTML = '<option value="">' + getUiString('chooseTheme', 'Выберите тему') + '</option>';
        const topics = (problemData && problemData.topics) || [];
        const filteredTopics = topics.filter(topic => topic.programming_language == languageId);
        filteredTopics.forEach(topic => {
            const option = new Option(topic.name || topic.topic_name, topic.id);
            selectTheme.appendChild(option);
        });
        selectFirstIfSingle(selectTheme);
        setSelectEnabled(selectTheme, languageId !== null && languageId !== undefined && selectTheme.options.length > 1);
    }

    function filterPrompts(prompts, languageId, topicId) {
        const languageValue = languageId ? String(languageId) : "";
        const topicValue = topicId ? String(topicId) : "";

        return prompts.filter(prompt => {
            // Режим страницы: промпты «не того» режима не предлагаются
            // (mode у промпта обязателен, но для страховки пустой mode пропускаем).
            if (mode && prompt.mode && prompt.mode !== mode) return false;
            const hasTopic = prompt.topic_id !== null && prompt.topic_id !== undefined && prompt.topic_id !== "";
            if (hasTopic) {
                if (topicValue) return String(prompt.topic_id) === topicValue;
                if (!languageValue) return false;
                return String(prompt.topic__programming_language) === languageValue;
            }
            // Промпт без темы, но с собственным языком («на весь язык»):
            // показываем только для этого языка.
            const promptLangId = prompt.programming_language_id;
            if (promptLangId !== null && promptLangId !== undefined && promptLangId !== "") {
                return !!languageValue && String(promptLangId) === languageValue;
            }
            return true;
        });
    }

    function populatePrompts(languageId, topicId) {
        selectPrompt.innerHTML = '<option value="">' + getUiString('choosePrompt', 'Выберите промпт') + '</option>';
        if (!problemData) return;

        // Кандидаты в селектор промптов.
        // - Язык НЕ выбран: только общие (универсальные, language_ids пустой)
        //   препромты. Специфичные для языка/темы скрываются, пока пользователь
        //   не выберет язык.
        // - Язык выбран (тема может быть и не выбрана): Общие (универсальные +
        //   привязанные к этому языку) + специфичные для (язык + тема).
        const langIdStr = languageId ? String(languageId) : '';
        const sharedList = (problemData.shared_prompts || []).slice();
        const sharedVisible = sharedList.filter(sp => {
            const ids = sp.language_ids || [];
            if (!languageId) return ids.length === 0;            // только универсальные
            return ids.length === 0 || ids.includes(languageId) || ids.includes(langIdStr);
        });

        let candidates = [];
        const sharedPrefix = getUiString('sharedPrefix', '[Общий]');
        sharedVisible.forEach(sp => {
            candidates.push({
                id: `shared_${sp.id}`,
                prompt_name: `${sharedPrefix} ${sp.name || sp.prompt_name}`,
                name: `${sharedPrefix} ${sp.name || sp.prompt_name}`,
                topic_id: null,
                topic__programming_language: langIdStr
            });
        });

        if (languageId) {
            // Специфичные для языка/темы промпты показываем только после выбора языка.
            const filteredPrompts = filterPrompts((problemData.prompts || []).slice(), languageId, topicId);
            filteredPrompts.forEach(prompt => { candidates.push(prompt); });
        }

        candidates.forEach(prompt => {
            const option = new Option(prompt.name || prompt.prompt_name, prompt.id);
            selectPrompt.appendChild(option);
        });
        selectFirstIfSingle(selectPrompt);
        // Общие промпты (topic_id=null) не требуют темы — селектор промптов
        // доступен, пока есть хоть один выбираемый промпт, даже если тема не
        // выбрана (например, у C++ нет тем).
        setSelectEnabled(selectPrompt, selectPrompt.options.length > 1);
    }

    function savePageState() {
        try {
            setAiState({
                progLng: selectProgLng.value,
                topic: selectTheme.value,
                prompt: selectPrompt.value
            });
        } catch(e) {}
    }

    function restorePageState() {
        try {
            const state = getAiState();
            if (!state.progLng) return;
            const langOpt = Array.from(selectProgLng.options).find(o => o.value === state.progLng);
            if (!langOpt) return;

            const languageId = parseInt(state.progLng);
            selectProgLng.value = state.progLng;
            populateTopics(languageId);
            populatePrompts(languageId, null);

            if (state.topic) {
                const topicOpt = Array.from(selectTheme.options).find(o => o.value === state.topic);
                if (topicOpt) {
                    selectTheme.value = state.topic;
                    const topicId = parseInt(state.topic);
                    populatePrompts(languageId, isNaN(topicId) ? null : topicId);
                    if (state.prompt) {
                        const promptOpt = Array.from(selectPrompt.options).find(o => o.value === state.prompt);
                        if (promptOpt) selectPrompt.value = state.prompt;
                    }
                }
            }
        } catch(e) {}
    }

    selectProgLng.addEventListener("change", () => {
        const languageId = parseInt(selectProgLng.value);
        selectTheme.innerHTML = '<option value="">Выберите тему</option>';
        selectPrompt.innerHTML = '<option value="">Выберите промпт</option>';
        setSelectEnabled(selectTheme, false);
        setSelectEnabled(selectPrompt, false);
        if (!isNaN(languageId)) {
            populateTopics(languageId);
            populatePrompts(languageId, null);
        } else {
            populatePrompts(null, null);
        }
        savePageState();
        // Скоуп-статистика (язык / язык+тема) под цифрами суффикса селекта
        // моделей: смена языка — новый запрос; язык снят — цифр нет.
        updateScopedModelStats();
    });

    selectTheme.addEventListener("change", () => {
        const topicId = parseInt(selectTheme.value);
        selectPrompt.innerHTML = '<option value="">Выберите промпт</option>';
        const languageId = parseInt(selectProgLng.value);
        setSelectEnabled(selectPrompt, false);
        populatePrompts(isNaN(languageId) ? null : languageId, isNaN(topicId) ? null : topicId);
        savePageState();
        updateScopedModelStats();
    });

    selectPrompt.addEventListener("change", savePageState);

    // Первичная загрузка + восстановление состояния (асинхронно, без await —
    // поведение совпадает с прежним inline-кодом find_error.js).
    (async () => {
        await fetchProblemData();
        populateLanguages(problemData.languages);
        setSelectEnabled(selectTheme, false);
        setSelectEnabled(selectPrompt, false);
        populatePrompts(null, null);
        restorePageState();
        // Восстановленный ai_state может нести сохранённый язык/тему —
        // скоуп-статистика подтягивается под восстановленный селект.
        updateScopedModelStats();
    })();

    return {
        repopulateOnUiLanguageChange: async () => {
            sessionStorage.removeItem(PROBLEM_DATA_KEY);
            problemData = null;
            await fetchProblemData();
            const languageId = parseInt(selectProgLng.value);
            populateLanguages(problemData.languages);
            if (!isNaN(languageId)) {
                populateTopics(languageId);
                populatePrompts(languageId, null);
            } else {
                populateTopics(null);
                populatePrompts(null, null);
            }
            restorePageState();
            updateScopedModelStats();
        }
    };
}

// === Cookie / CSRF / Session helpers ===

function getCookieValue(name) {
    const match = document.cookie.match(new RegExp('(?:^|; )' + name + '=([^;]*)'));
    return match ? decodeURIComponent(match[1]) : '';
}

function getMetaContent(name) {
    const meta = document.querySelector('meta[name="' + name + '"]');
    return meta ? meta.getAttribute('content') : null;
}

function getCsrfToken() {
    var cookies = document.cookie.split(';');
    for (var i = 0; i < cookies.length; i++) {
        var parts = cookies[i].trim().split('=');
        if (parts[0] === 'csrftoken') return parts[1];
    }
    return '';
}

// function getClientId()
function resolveClientId() {
    var sessionIdFromMeta = getMetaContent('external-session-id');
    var sessionId = sessionIdFromMeta || getCookieValue('DLSID');
    return sessionId ? 'dlsid_' + encodeURIComponent(sessionId) : 'dlsid_missing';
}

// === HTML / Markdown helpers ===

function escapeHtml(unsafe) {
    return unsafe
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

function parseThinkTag(inputText) {
    var thinkStartTag = '<think>';
    var thinkEndTag = '</think>';
    var startIdx = inputText.indexOf(thinkStartTag);
    var endIdx = inputText.indexOf(thinkEndTag);
    if (startIdx === -1 || endIdx === -1) {
        return {
            thinkContent: '',
            remainingText: escapeHtml(inputText).trim()
        };
    }
    var thinkContent = inputText.substring(
        startIdx + thinkStartTag.length,
        endIdx
    );
    var remainingText =
        inputText.substring(0, startIdx) +
        inputText.substring(endIdx + thinkEndTag.length);

    return {
        thinkContent: escapeHtml(thinkContent).trim(),
        remainingText: escapeHtml(remainingText).trim()
    };
}

function convertMarkdownToHTML(markdown) {
    markdown = markdown.replace(/</g, '&lt;').replace(/>/g, '&gt;');

    var codeBlocks = [];
    markdown = markdown.replace(/```([^\`]*)```/g, function(match, code) {
        var codeId = '%%CODEBLOCK' + codeBlocks.length + '%%';
        codeBlocks.push(code);
        return codeId;
    });
    var inlineCodeBlocks = [];
    markdown = markdown.replace(/`([^`]+)`/g, function(match, code) {
        var codeId = '%%INLINECODE' + inlineCodeBlocks.length + '%%';
        inlineCodeBlocks.push(code);
        return codeId;
    });
    markdown = markdown.replace(/^(#{1,6})\s*(.+)$/gm, function(match, hashes, content) {
        var level = hashes.length;
        return '<h' + level + '>' + content + '</h' + level + '>';
    });
    markdown = markdown.replace(/\*\*([^\*]+)\*\*/g, '<strong>$1</strong>');
    markdown = markdown.replace(/\_\_([^\_]+)\_\_/g, '<strong>$1</strong>');
    markdown = markdown.replace(/\*([^\*]+)\*/g, '<em>$1</em>');
    markdown = markdown.replace(/\_([^\_]+)\_/g, '<em>$1</em>');
    markdown = markdown.replace(/\[([^\]]+)\]\(([^)]+)\)/g, '<a href="$2">$1</a>');
    markdown = markdown.replace(/^\s*\*\s*(.+)$/gm, '<ul><li>$1</li></ul>');
    markdown = markdown.replace(/^\s*\d+\.\s*(.+)$/gm, '<ol><li>$1</li></ol>');
    markdown = markdown.replace(/!\[([^\]]+)\]\(([^)]+)\)/g, '<img src="$2" alt="$1" />');
    markdown = markdown.replace(/\n/g, '<br />');
    markdown = markdown.replace(/%%CODEBLOCK(\d+)%%/g, function(match, index) {
        return '<pre><code>' + codeBlocks[index] + '</code></pre>';
    });
    markdown = markdown.replace(/%%INLINECODE(\d+)%%/g, function(match, index) {
        return '<code>' + inlineCodeBlocks[index] + '</code>';
    });
    return markdown;
}

// === Terminal message detection ===

// === WS-статус сообщения (структурированное поле сервера) ===
// Каждое терминальное серверное сообщение несёт в конце строку
// «\n[[ai-status:<status>]]» (consumers.py ResponseFormatter): success /
// error / cleared / limit / processing. Маркер срезается перед рендером
// (stripAiStatus), но сохраняется в localStorage-персистенции — реплей
// после перезагрузки переигрывает тот же payload и статус не теряется
// (важно: серверные тексты теперь локализованы, русский substring-сниффинг
// на них не срабатывает; он оставлен фолбэком для старых сохранений).
var AI_WS_STATUS_MARKER_RE = /[\n\r]\[\[ai-status:([a-z]+)\]\]\s*$/;

function getAiWsStatus(raw) {
    var m = AI_WS_STATUS_MARKER_RE.exec(String(raw || ""));
    return m ? m[1] : '';
}

function stripAiStatus(raw) {
    var text = String(raw || "");
    return text.replace(AI_WS_STATUS_MARKER_RE, '');
}

function isTerminalAiMessage(payload) {
    var raw = String(payload || "");
    var status = getAiWsStatus(raw);
    if (status) return status !== 'processing';
    var text = raw.toLowerCase();
    return text.includes("запрос успешно обработан")
        || text.includes("request processed successfully")
        || text.includes("ошибка при обработке запроса")
        || text.includes("что-то пошло не так")
        || text.includes("неверный формат json")
        || text.includes("контекст очищен")
        || text.includes("context cleared");
}

// === Request lock ===

function setRequestLock(isLocked) {
    requestInFlight = isLocked;
    var sendBtn = document.querySelector("button[type='submit']");
    if (sendBtn) {
        sendBtn.disabled = isLocked;
    }
}

// === Pre-send guard: тема без промпта ===
// На страницах «Реши задачу» / «В чём ошибка?» есть селекторы темы (selectTheme)
// и промпта (selectPrompt). Если выбрана тема, но промпт не выбран —
// переспросить пользователя перед отправкой. Возвращает true, если можно
// отправлять; false — если пользователь отменил. На страницах без этих
// селекторов (чат) сразу true.
function confirmTopicWithoutPreprompt() {
    var topicEl = document.getElementById('selectTheme');
    var promptEl = document.getElementById('selectPrompt');
    if (!topicEl || !promptEl) return true;
    var topic = (topicEl.value || '').trim();
    var preprompt = (promptEl.value || '').trim();
    if (topic && !preprompt) {
        return confirm(getUiString('topicWithoutPrepromptConfirm',
            'Выбрана тема, но не выбран промпт. Отправить запрос с выбранной темой, но без промпта?'));
    }
    return true;
}

// === Voice: MediaRecorder ===

function toggleVoiceControls() {
    var voiceControls = document.getElementById('voiceControls');
    if (voiceControls.style.display === 'flex') {
        voiceControls.style.display = 'none';
        if (speechSynthesis.speaking) {
            speechSynthesis.cancel();
            updateVoiceStatus(getVoiceStatusText('speechStopped'));
            var btn = document.getElementById('voiceOutputBtn');
            if (btn) btn.classList.remove('speaking');
        }
        if (isListening && mediaRecorder && mediaRecorder.state === 'recording') {
            stopMediaRecording();
        }
    } else {
        voiceControls.style.display = 'flex';
    }
}

// Меню «Голосовой режим» — закрытие кликом мимо и Escape. Без этого панель
// оставалась открытой, пока не нажмёшь её кнопку ещё раз, и перекрывала поле
// ввода. Закрываем через toggleVoiceControls: он же останавливает запись и
// синтез речи, иначе микрофон остался бы включённым.
function initVoiceMenuDismiss() {
    var wrapper = document.querySelector('.voice-menu-wrapper');
    if (!wrapper) return;

    // Открытость считаем по двум признакам: класс .open (клик по кнопке) и
    // inline display:flex (панель восстановлена из cookie при загрузке, класс
    // тогда никто не ставит) — иначе закрытие не сработало бы для
    // восстановленного меню.
    function voiceMenuOpen() {
        if (wrapper.classList.contains('open')) return true;
        var controls = document.getElementById('voiceControls');
        return !!(controls && controls.style.display === 'flex');
    }

    function closeVoiceMenu() {
        if (!voiceMenuOpen()) return;
        wrapper.classList.remove('open');
        var controls = document.getElementById('voiceControls');
        if (controls && controls.style.display === 'flex') {
            toggleVoiceControls();
        }
        if (typeof saveSelections === 'function') saveSelections();
    }

    document.addEventListener('click', function (event) {
        if (!voiceMenuOpen()) return;
        var target = event.target;
        if (target && target.closest && target.closest('.voice-menu-wrapper')) return;
        closeVoiceMenu();
    });

    document.addEventListener('keydown', function (event) {
        if (event.key !== 'Escape') return;
        closeVoiceMenu();
    });
}

async function initMediaRecorder() {
    try {
        audioStream = await navigator.mediaDevices.getUserMedia({ audio: true });
        mediaRecorder = new MediaRecorder(audioStream);
        audioChunks = [];

        mediaRecorder.ondataavailable = function(event) {
            if (event.data.size > 0) audioChunks.push(event.data);
        };

        mediaRecorder.onstop = function() {
            if (audioChunks.length > 0) {
                var audioBlob = new Blob(audioChunks, { type: 'audio/webm' });
                sendAudioToServer(audioBlob);
            }
            if (audioStream) {
                audioStream.getTracks().forEach(function(track) { track.stop(); });
                audioStream = null;
            }
            if (recordingTimeout) {
                clearTimeout(recordingTimeout);
                recordingTimeout = null;
            }
            isListening = false;
            updateVoiceUI();
        };

        mediaRecorder.onerror = function(event) {
            console.error('MediaRecorder error:', event.error);
            updateVoiceStatus(getVoiceStatusText('error') + getVoiceStatusText('recording_error'));
            isListening = false;
            updateVoiceUI();
            if (audioStream) {
                audioStream.getTracks().forEach(function(track) { track.stop(); });
                audioStream = null;
            }
        };

        return true;
    } catch (error) {
        console.error('Microphone access error:', error);
        if (error.name === 'NotAllowedError') {
            updateVoiceStatus(getVoiceStatusText('microphone_denied'));
        } else if (error.name === 'NotFoundError') {
            updateVoiceStatus(getVoiceStatusText('microphone_not_found'));
        } else {
            updateVoiceStatus(getVoiceStatusText('notSupported'));
        }
        return false;
    }
}

async function sendAudioToServer(audioBlob) {
    updateVoiceStatus(getVoiceStatusText('recognizing'));

    var formData = new FormData();
    formData.append('audio', audioBlob, 'recording.webm');

    var langSelect = document.getElementById('selectLang');
    var selectedLang = langSelect.options[langSelect.selectedIndex].getAttribute('language');
    formData.append('language', selectedLang);

    try {
        var response = await fetch('/ai/transcribe/', {
            method: 'POST',
            body: formData,
            headers: { 'X-CSRFToken': getCsrfToken() }
        });

        if (!response.ok) {
            updateVoiceStatus(getVoiceStatusText(response.status === 429 ? 'rate_limited' : 'server_error'));
            return;
        }

        var data = await response.json();
        if (data.success && data.text) {
            var inputEl = document.getElementById('messageText') || document.getElementById('taskText');
            if (inputEl) {
                inputEl.value = data.text;
                updateVoiceStatus(getVoiceStatusText('recognized') + data.text);
                if (inputEl.value.trim()) simulateSend();
            }
        } else {
            updateVoiceStatus(getVoiceStatusText('recognition_failed'));
        }
    } catch (error) {
        console.error('Transcription error:', error);
        updateVoiceStatus(getVoiceStatusText('server_error'));
    }
}

async function startMediaRecording() {
    if (mediaRecorder && mediaRecorder.state === 'recording') return;

    if (speechSynthesis.speaking) {
        speechSynthesis.cancel();
        updateVoiceStatus(getVoiceStatusText('speechStopped'));
        var btn = document.getElementById('voiceOutputBtn');
        if (btn) btn.classList.remove('speaking');
    }

    var success = await initMediaRecorder();
    if (!success) return;

    mediaRecorder.start();
    isListening = true;
    updateVoiceUI();
    updateVoiceStatus(getVoiceStatusText('listening'));

    recordingTimeout = setTimeout(function() {
        if (mediaRecorder && mediaRecorder.state === 'recording') {
            stopMediaRecording();
            updateVoiceStatus(getVoiceStatusText('max_time_exceeded'));
        }
    }, MAX_RECORDING_TIME);
}

function stopMediaRecording() {
    if (mediaRecorder && mediaRecorder.state === 'recording') {
        mediaRecorder.stop();
    }
}

function toggleVoiceInput() {
    if (isListening) {
        stopMediaRecording();
    } else {
        startMediaRecording();
    }
}

// === Voice: SpeechSynthesis ===

function getSpeechSynthesisLanguage(lang) {
    var languageMap = { 'Russian': 'ru-RU', 'English': 'en-US', 'French': 'fr-FR' };
    return languageMap[lang] || 'en-US';
}

function speakLastResponse() {
    var messages = document.getElementById('messages');
    var assistantMessages = messages.querySelectorAll('.msg-assistant');

    if (assistantMessages.length === 0) {
        updateVoiceStatus(getVoiceStatusText('noResponse'));
        return;
    }
    if (isListening) stopMediaRecording();

    var lastMsg = assistantMessages[assistantMessages.length - 1];
    var reply = lastMsg.querySelector('.chat-reply');
    var panel = reply || lastMsg.querySelector('.panel') || lastMsg;
    var text = panel.innerText || panel.textContent || '';
    if (reply && speakThinkEnabled) {
        lastMsg.querySelectorAll('.chat-detail-content').forEach(function(detail) {
            text += '\n' + detail.textContent;
        });
    }
    if (!text.trim()) {
        updateVoiceStatus(getVoiceStatusText('textEmpty'));
        return;
    }
    if (speechSynthesis.speaking) {
        speechSynthesis.cancel();
        updateVoiceStatus(getVoiceStatusText('speechStopped'));
        var btn = document.getElementById('voiceOutputBtn');
        if (btn) btn.classList.remove('speaking');
        return;
    }
    speakText(text);
}

function speakText(text) {
    if (speechSynthesis.speaking) speechSynthesis.cancel();

    var cleanText = cleanSpeechText(text);
    if (!cleanText.trim()) {
        updateVoiceStatus(getVoiceStatusText('noText'));
        return;
    }

    var langSelect = document.getElementById('selectLang');
    var selectedLang = langSelect.options[langSelect.selectedIndex].getAttribute('language');

    currentUtterance = new SpeechSynthesisUtterance(cleanText);
    currentUtterance.lang = getSpeechSynthesisLanguage(selectedLang);
    currentUtterance.rate = 0.9;
    currentUtterance.pitch = 1;

    currentUtterance.onstart = function() {
        updateVoiceStatus(getVoiceStatusText('speaking'));
        var btn = document.getElementById('voiceOutputBtn');
        if (btn) btn.classList.add('speaking');
    };
    currentUtterance.onend = function() {
        updateVoiceStatus(getVoiceStatusText('speechEnd'));
        var btn = document.getElementById('voiceOutputBtn');
        if (btn) btn.classList.remove('speaking');
    };
    currentUtterance.onerror = function() {
        updateVoiceStatus(getVoiceStatusText('speechError'));
        var btn = document.getElementById('voiceOutputBtn');
        if (btn) btn.classList.remove('speaking');
    };

    speechSynthesis.speak(currentUtterance);
}

function cleanSpeechText(text) {
    if (!text) return '';
    var cleanText = text;

    if (speakThinkEnabled) {
        cleanText = cleanText.replace(/Показать:.*?(Скрыть:|$)/g, '');
        cleanText = cleanText.replace(/Скрыть:.*?(Показать:|$)/g, '');
        cleanText = cleanText.replace(/<[^>]*>/g, '');
        return cleanText.trim();
    }

    cleanText = cleanText.replace(/<think>[\s\S]*?<\/think>/g, '');

    var technicalPatterns = [
        /^\d{2}:\d{2}:\d{2}\s+Запрос успешно обработан\s*$/gm,
        /^\d{2}:\d{2}:\d{2}\s+Request processed successfully\s*$/gm,
        /Модель:\s*.+/gi,
        /Время обработки запроса:\s*.+сек/gi,
        /Потрачено токенов:\s*\d+/gi,
        /^Скрыть:\s*(Ассистент|Assistant|Vous)\s*$/gim,
        /^Показать:\s*(Ассистент|Assistant|Vous)\s*$/gim,
        /^\d{2}:\d{2}:\d{2}\s*$/gm
    ];
    technicalPatterns.forEach(function(pattern) { cleanText = cleanText.replace(pattern, ''); });

    cleanText = cleanText.replace(/Показать:.*?(Скрыть:|$)/g, '');
    cleanText = cleanText.replace(/Скрыть:.*?(Показать:|$)/g, '');
    cleanText = cleanText.replace(/<[^>]*>/g, '');

    var servicePatterns = [
        /\b(?:Ассистент|Assistant|Vous|Вы|User|Пользователь)\s*:\s*/gi,
        /\b(?:Скрыть|Показать|Hide|Show)\s*:\s*/gi,
        /\bЗапрос успешно обработан\b/gi,
        /\bRequest processed successfully\b/gi,
        /\bОбрабатываю запрос пользователя\b/gi,
        /\bProcessing user request\b/gi,
        /\bКонтекст очищен\b/gi,
        /\bContext cleared\b/gi,
        /\bСоединение установлено\b/gi,
        /\bConnection established\b/gi,
        /\bГотов к работе\b/gi,
        /\bReady to work\b/gi,
        /\bСообщение отправлено\b/gi,
        /\bMessage sent\b/gi
    ];
    servicePatterns.forEach(function(pattern) { cleanText = cleanText.replace(pattern, ''); });

    cleanText = cleanText.replace(/\n\s*\n/g, '\n');
    cleanText = cleanText.replace(/\s+/g, ' ').trim();
    return cleanText;
}

function stopSpeech() {
    if (speechSynthesis.speaking) {
        speechSynthesis.cancel();
        updateVoiceStatus(getVoiceStatusText('speechStopped'));
    }
    if (isListening && mediaRecorder && mediaRecorder.state === 'recording') {
        stopMediaRecording();
    }
    var btn = document.getElementById('voiceOutputBtn');
    if (btn) btn.classList.remove('speaking');
}

// === Voice UI helpers ===

function updateVoiceUI() {
    var voiceBtn = document.getElementById('voiceInputBtn');
    var voiceIndicator = document.getElementById('voiceIndicator');
    if (voiceBtn) {
        if (isListening) voiceBtn.classList.add('recording');
        else voiceBtn.classList.remove('recording');
    }
    if (voiceIndicator) {
        if (isListening) voiceIndicator.classList.add('active');
        else voiceIndicator.classList.remove('active');
    }
}

function updateVoiceStatus(message) {
    var voiceStatus = document.getElementById('voiceStatus');
    if (voiceStatus) voiceStatus.textContent = message;
}

// === Гейт DL «canUseAi»: WS закрыт кодом 4404 = AI в курсе запрещён =====
//
// Сервер (ai/consumers.py) закрывает соединение с кодом 4404 и reason
// «AI в этом курсе запрещён (dl.gsu.by)». Без разбора кода пользователь видел
// бы молчаливое «Соединение закрыто» — непонятно, почему чат не работает.
// Поэтому клиент сам показывает внятное ТРЁХЯЗЫЧНОЕ сообщение (язык —
// только #selectLang, как и весь остальной клиентский текст).
// Текст сервера не показываем: он русский и не локализован.
var AI_DISABLED_CLOSE_CODE = 4404;

function isAiDisabledClose(event) {
    return !!event && event.code === AI_DISABLED_CLOSE_CODE;
}

// Код причины отказа DL (aiRestriction.code) сервер ставит ПЕРВЫМ в reason
// закрытия — «COMPETITION_AI_DISABLED: <текст DL>». Берём только код: текст DL
// русский, а клиентский текст обязан быть трёхъязычным, поэтому локализованное
// сообщение остаётся нашим, а код дописывается латиницей (язык-нейтрален).
function aiDisabledCodeFromReason(reason) {
    var match = /^([A-Z][A-Z0-9_]+):/.exec(reason || '');
    return match ? match[1] : '';
}

function showAiDisabledMessage(event) {
    var messages = document.getElementById('messages');
    if (!messages) return;
    var text = getUiString('aiDisabled', 'В этом курсе использование ИИ запрещено.');
    var code = aiDisabledCodeFromReason(event && event.reason);
    if (code) text += ' (' + code + ')';
    var item = document.createElement('li');
    item.dataset.role = 'other';
    var content = document.createElement('div');
    content.className = 'ai-disabled-notice';
    content.textContent = text;
    item.appendChild(content);
    messages.appendChild(item);
    messages.scrollTo({ top: messages.scrollHeight, behavior: 'smooth' });
    updateVoiceStatus(text);
}

// === Localization (shared across all pages) ===

var localization = {
    Russian: {
        send: "Отправить",
        clear: "Очистить контекст",
        placeholder: "Задайте вопрос (желательно на английском во избежание ошибок), для красивого форматирования оберните код в ```(буква Ё на клавиатуре)\nПример форматирования кода:\n```\nprint('Hello, world!')\n```",
        adminPanel: "Админ-Панель",
        myModels: "Мои AI-модели",
        chatPlaceholder: "Введите ваш запрос",
        responseDetails: "Детали ответа",
        solveStarterHint: "Вставьте условие задачи и выберите язык программирования.",
        solveStarterAction: "Ввести условие",
        findErrorStarterHint: "Вставьте код и добавьте условие задачи, если оно есть.",
        findErrorStarterAction: "Перейти к коду",
        problemCodePlaceholder: "Вставьте код программы",
        modelLabel: "Модель",
        programmingLanguageLabel: "Язык программирования",
        topicLabel: "Тема",
	models: "Модели",
        testPanel: "Тест-панель",
        chat: "Чат с DLAI",
        decideTask: "Реши задачу",
        findError: "В чём ошибка?",
        enterHint: "При нажатии на Enter будет отправляться вопрос (для переноса строки Enter+Shift)",
        preprompt: "Промпт",
        chooseLanguage: "Выберите язык",
        chooseTheme: "Выберите тему",
        choosePrompt: "Выберите промпт",
        topicWithoutPrepromptConfirm: "Выбрана тема, но не выбран промпт. Отправить запрос с выбранной темой, но без промпта?",
        voiceMode: "Голосовой режим",
        voiceInput: "Голосовой ввод",
        voiceOutput: "Озвучить ответ",
        speakThinkLabel: "Озвучивать дополнительную информацию",
        themeToggle: "Сменить тему",
        thinkLabel: "Think",
        thinkOnTitle: "Включить рассуждения модели (think=true)",
        thinkOffTitle: "Выключить рассуждения модели (think=false) — ответ сразу, без think-блока",
        lastUpdate: "Последнее обновление",
        // Кнопка «?» — инструкция пользователя (модалка, initUserDocs).
        userDocs: "Инструкция пользователя",
        docsDownload: "Скачать .md",
        docsClose: "Закрыть",
        docsLoadError: "Не удалось загрузить инструкцию",
        docsTranslationFailed: "Перевод на этот язык временно недоступен — показана русская версия.",
        // Суффикс статистики моделей (раскрытый список селектора).
        statSeconds: "с",
        // Маркер shared-промпта — JS-зеркало _SHARED_PROMPT_PREFIX из ai/core/i18n.py.
        sharedPrefix: "[Общий]",
        // Кнопка «Тестирование» — отправка кода модели в DL (страница «Реши задачу»).
        dlTestButton: "Тестирование",
        // AI запрещён в текущем курсе флагом DL canUseAi — WS закрывается
        // кодом 4404 (см. consumers.py AI_DISABLED_CLOSE_CODE).
        aiDisabled: "В этом курсе использование ИИ запрещено (dl.gsu.by не разрешил доступ для вашей учётной записи). Обратитесь к преподавателю или в техническую поддержку.",
        dlTesting: "DL: тестирование…",
        dlNoCode: "В последнем ответе модели не найден блок кода",
        dlNoLanguage: "Выберите язык программирования — по нему определяется расширение файла",
        dlNoNode: "Страница открыта без задачи — тестирование недоступно",
        dlTimeout: "DL: тестирование не завершилось за отведённое время",
        dlSendFailed: "DL: не удалось отправить решение на тестирование",
        dlEmptyComment: "DL: тестирование завершено",
        // Машина (Дельта), на которой DL проверял решение (deltaName).
        dlMachine: "машина: {0}",
        // Данные проваленного теста (get-test-data) на странице «Реши задачу».
        dlTestHeading: "Тест № {0}",
        dlTestInput: "Входные данные",
        dlTestOutput: "Выходные данные (эталон)",
        dlTestTruncated: "(начало)",
        dlTestUnavailable: "DL не выдал данные теста: выдача тестовых данных запрещена настройками курса или данные теста недоступны.",
        // Картинку можно прикрепить только к модели со зрением.
        fileAttach: "Файл",
        fileAttachTitle: "Прикрепить файл (картинки — только для моделей со зрением)",
        fileRemove: "Убрать файл",
        fileUploading: "Загрузка файла…",
        fileReady: "Файл приложен: {0}",
        fileUnsupported: "Этот тип файла не поддерживается",
        fileTooLarge: "Файл слишком большой (максимум {0} МБ)",
        fileBad: "Не удалось прочитать файл",
        fileNoText: "В файле не найден текст",
        fileEncrypted: "Файл защищён паролем — прикрепите другой",
        fileActiveContent: "Файл содержит активное содержимое и отклонён",
        fileRequiresVision: "Картинку можно приложить только к модели со зрением. Выберите другую модель.",
        fileTokenExpired: "Вложение устарело — прикрепите файл ещё раз",
        fileBinary: "Файл выглядит бинарным — прикрепите текстовый файл",
        fileSendFailed: "Не удалось отправить файл на сервер",
        fileStoreUnavailable: "Хранилище вложений временно недоступно",
        sessionExpired: "Сессия истекла. Обновите страницу.",
        voiceStatus: {
            listening: "Запись голоса",
            recognized: "Распознано: ",
            recognizing: "Распознаю...",
            error: "Ошибка: ",
            readyForVoice: "Готов к голосовому вводу",
            notSupported: "Голосовой ввод не поддерживается вашим браузером или нет микрофона",
            startError: "Ошибка запуска записи",
            noResponse: "Нет ответов для озвучивания",
            textEmpty: "Текст для озвучивания пуст",
            noText: "Нет текста для озвучивания",
            speaking: "Озвучиваю...",
            speechEnd: "Озвучивание завершено",
            speechError: "Ошибка озвучивания",
            speechStopped: "Озвучивание остановлено",
            connectionError: "Ошибка: соединение не установлено",
            waitForModel: "Дождитесь ответа модели перед новым запросом",
            messageSent: "Сообщение отправлено",
            connectionEstablished: "Соединение установлено.",
            connectionClosed: "Соединение закрыто",
            wsError: "Ошибка соединения",
            ready: 'Готов к работе. Нажмите "Голосовой режим" для активации голосовых функций.',
            recording_error: "Ошибка записи",
            recognition_failed: "Не удалось распознать речь",
            server_error: "Ошибка связи с сервером",
            rate_limited: "Слишком много запросов. Попробуйте позже.",
            microphone_denied: "Разрешите доступ к микрофону",
            microphone_not_found: "Микрофон не найден",
            max_time_exceeded: "Превышено время записи",
            select_prog_lang: "Выберите язык программирования",
            taskLoadError: "Не удалось загрузить условие задачи",
            taskNotFound: "Задача не найдена",
            task: "Задача:",
            codetx: "Код программы:",
            taskplace: "Вставьте сюда условие задачи",
            tokensRemaining: "Осталось"
        },
        groqLoading: "Загрузка лимитов...",
        groqUnavailable: "Лимиты недоступны",
        groqTokens: "токенов",
        groqRequests: "запросов/min",
        groqRequestsDaily: "запросов/день",
        groqRemaining: "Осталось",
        loadTimeFooter: "Загрузка: {total} с",
        // Строки, которые не переписываются страничными selectLang-апплерами:
        // аккордеон, optgroup-лейблы селектора моделей, модалка справки,
        // aria-метки, алерты отправки (см. applySharedUiLanguageTexts).
        showLabel: "Показать:",
        hideLabel: "Скрыть:",
        myModelsGroup: "Мои модели",
        sharedModelsGroup: "Доступные мне",
        publicModelsGroup: "Публичные",
        noModels: "Сегодня нет доступных моделей",
        modelName: "Название модели",
        docsTour: "Подсказки",
        openMenu: "Открыть меню",
        notConnected: "Соединение не установлено. Пожалуйста, подождите...",
        notConnectedShort: "Соединение не установлено",
        waitResponse: "Дождитесь ответа модели перед новым запросом.",
        noModelsToday: "Сегодня нет доступных моделей. Повторите позже.",
        enterMessage: "Пожалуйста, введите сообщение",
        enterTaskOrCode: "Пожалуйста, введите условие задачи или код программы",
        chooseProgLangFirst: "Выберите язык программирования перед отправкой",
        emptyTaskText: "Пустое условие задачи",
        dlResultUnavailableRaw: "результат тестирования недоступен",
        contextCleared: "Контекст очищен"
    },
    English: {
        send: "Send",
        clear: "Clear Context",
        placeholder: "Ask a question (preferably in English to avoid errors), for nice formatting wrap the code in ```\nExample of code formatting:\n```\nprint('Hello, world!')\n```",
        adminPanel: "Admin Panel",
        myModels: "My AI models",
        chatPlaceholder: "Type your request",
        responseDetails: "Response details",
        solveStarterHint: "Enter the problem statement and choose a programming language.",
        solveStarterAction: "Enter the problem",
        findErrorStarterHint: "Paste your code and add the problem statement if you have it.",
        findErrorStarterAction: "Go to the code field",
        problemCodePlaceholder: "Paste your code here",
        modelLabel: "Model",
        programmingLanguageLabel: "Programming language",
        topicLabel: "Topic",
	models: "Models",
        testPanel: "Test Panel",
        chat: "Chat with DLAI",
        decideTask: "Solve the task",
        findError: "What's the error?",
        enterHint: "Press Enter to send the question (Shift+Enter for a new line)",
        preprompt: "Prompt",
        chooseLanguage: "Choose language",
        chooseTheme: "Choose theme",
        choosePrompt: "Choose prompt",
        topicWithoutPrepromptConfirm: "A topic is selected but no prompt is chosen. Send the request with the selected topic but without a prompt?",
        voiceMode: "Voice mode",
        voiceInput: "Voice input",
        voiceOutput: "Speak answer",
        speakThinkLabel: "Voice extra information",
        themeToggle: "Toggle theme",
        thinkLabel: "Think",
        thinkOnTitle: "Enable model reasoning (think=true)",
        thinkOffTitle: "Disable model reasoning (think=false) — answer right away, no think block",
        lastUpdate: "Last updated",
        // «?» button — user docs modal (initUserDocs).
        userDocs: "User guide",
        docsDownload: "Download .md",
        docsClose: "Close",
        docsLoadError: "Failed to load the guide",
        docsTranslationFailed: "This language is temporarily unavailable — showing the Russian version.",
        // Model stats suffix (expanded selector list).
        statSeconds: "s",
        // Mirror of _SHARED_PROMPT_PREFIX from ai/core/i18n.py.
        sharedPrefix: "[Shared]",
        // «Testing» button — submit the model's code to DL («Реши задачу» page).
        dlTestButton: "Testing",
        // AI disabled for the current course (DL canUseAi=false) — the WS is
        // closed with code 4404 (see consumers.py AI_DISABLED_CLOSE_CODE).
        aiDisabled: "Using AI is not allowed in this course (dl.gsu.by did not grant access for your account). Please contact your teacher or technical support.",
        dlTesting: "DL: testing…",
        dlNoCode: "No code block found in the model's last reply",
        dlNoLanguage: "Select a programming language — it determines the file extension",
        dlNoNode: "The page is opened without a task — testing is unavailable",
        dlTimeout: "DL: testing did not finish within the allotted time",
        dlSendFailed: "DL: failed to submit the solution for testing",
        dlEmptyComment: "DL: testing finished",
        // The machine (Delta) that ran the DL check (deltaName).
        dlMachine: "machine: {0}",
        // Failed-test data (get-test-data) on the «Реши задачу» page.
        dlTestHeading: "Test #{0}",
        dlTestInput: "Input",
        dlTestOutput: "Output (expected)",
        dlTestTruncated: "(beginning)",
        dlTestUnavailable: "DL did not provide the test data: test-data issuance is disabled by the course settings or the test data is unavailable.",
        fileAttach: "File",
        fileAttachTitle: "Attach a file (images — vision models only)",
        fileRemove: "Remove file",
        fileUploading: "Uploading file…",
        fileReady: "File attached: {0}",
        fileUnsupported: "This file type is not supported",
        fileTooLarge: "The file is too large (maximum {0} MB)",
        fileBad: "Could not read the file",
        fileNoText: "No text found in the file",
        fileEncrypted: "The file is password-protected — attach another one",
        fileActiveContent: "The file contains active content and was rejected",
        fileRequiresVision: "An image can only be attached to a model with vision. Choose another model.",
        fileTokenExpired: "The attachment has expired — attach the file again",
        fileBinary: "The file looks binary — attach a text file",
        fileSendFailed: "Failed to send the file to the server",
        fileStoreUnavailable: "Attachment storage is temporarily unavailable",
        sessionExpired: "The session has expired. Please reload the page.",
        voiceStatus: {
            listening: "Voice recording",
            recognized: "Recognized: ",
            recognizing: "Recognizing...",
            error: "Error: ",
            readyForVoice: "Ready for voice input",
            notSupported: "Voice input not supported in your browser or no microphone",
            startError: "Error starting recording",
            noResponse: "No responses to speak",
            textEmpty: "Text to speak is empty",
            noText: "No text to speak",
            speaking: "Speaking...",
            speechEnd: "Speaking finished",
            speechError: "Speech error",
            speechStopped: "Speech stopped",
            connectionError: "Error: connection not established",
            waitForModel: "Wait for model response before new request",
            messageSent: "Message sent",
            connectionEstablished: "Connection established.",
            connectionClosed: "Connection closed",
            wsError: "Connection error",
            ready: 'Ready. Click "Voice mode" to activate voice features.',
            recording_error: "Recording error",
            recognition_failed: "Recognition failed",
            server_error: "Server connection error",
            rate_limited: "Too many requests. Please try again later.",
            microphone_denied: "Microphone access denied",
            microphone_not_found: "Microphone not found",
            max_time_exceeded: "Max recording time exceeded",
            select_prog_lang: "Select programming language",
            taskLoadError: "Failed to load task statement",
            taskNotFound: "Task not found",
            task: "Task:",
            codetx: "Program code:",
            taskplace: "Paste the task condition here",
            tokensRemaining: "Remaining"
        },
        groqLoading: "Loading limits...",
        groqUnavailable: "Limits unavailable",
        groqTokens: "tokens",
        groqRequests: "requests/min",
        groqRequestsDaily: "requests/day",
        groqRemaining: "Remaining",
        loadTimeFooter: "Load: {total} s",
        // Strings not rewritten by per-page selectLang appliers: accordion,
        // model-optgroup labels, docs modal, aria labels, send alerts.
        showLabel: "Show:",
        hideLabel: "Hide:",
        myModelsGroup: "My models",
        sharedModelsGroup: "Shared with me",
        publicModelsGroup: "Public",
        noModels: "No models available today",
        modelName: "Model name",
        docsTour: "Guide tips",
        openMenu: "Open menu",
        notConnected: "Connection not established. Please wait...",
        notConnectedShort: "Connection not established",
        waitResponse: "Wait for the model response before a new request.",
        noModelsToday: "No models available today. Please try again later.",
        enterMessage: "Please enter a message",
        enterTaskOrCode: "Please enter the task condition or the program code",
        chooseProgLangFirst: "Select a programming language before submitting",
        emptyTaskText: "Empty task condition",
        dlResultUnavailableRaw: "testing result is unavailable",
        contextCleared: "Context cleared"
    },
    French: {
        send: "Envoyer",
        clear: "Effacer le contexte",
        placeholder: "Posez une question (de préférence en anglais pour éviter les erreurs), pour un bon formatage, encadrez le code dans ```\nExemple de formatage du code:\n```\nprint('Hello, world!')\n```",
        adminPanel: "Panneau Admin",
        myModels: "Mes modèles IA",
        chatPlaceholder: "Saisissez votre requête",
        responseDetails: "Détails de la réponse",
        solveStarterHint: "Saisissez l’énoncé et choisissez un langage de programmation.",
        solveStarterAction: "Saisir l’énoncé",
        findErrorStarterHint: "Collez votre code et ajoutez l’énoncé si vous l’avez.",
        findErrorStarterAction: "Aller au champ de code",
        problemCodePlaceholder: "Collez votre code ici",
        modelLabel: "Modèle",
        programmingLanguageLabel: "Langage de programmation",
        topicLabel: "Sujet",
	models: "Modèles",
        testPanel: "Panneau Test",
        chat: "Chat avec DLAI",
        decideTask: "Résoudre la tâche",
        findError: "Quelle est l'erreur?",
        enterHint: "Appuyez sur Entrée pour envoyer la question (Shift+Enter pour une nouvelle ligne)",
        preprompt: "Prompt",
        chooseLanguage: "Choisir la langue",
        chooseTheme: "Choisir le thème",
        choosePrompt: "Choisir le prompt",
        topicWithoutPrepromptConfirm: "Un thème est sélectionné mais aucun prompt n'est choisi. Envoyer la requête avec le thème sélectionné mais sans prompt ?",
        voiceMode: "Mode vocal",
        voiceInput: "Saisie vocale",
        voiceOutput: "Lire la réponse",
        speakThinkLabel: "Informations supplémentaires vocales",
        themeToggle: "Changer le thème",
        thinkLabel: "Think",
        thinkOnTitle: "Activer le raisonnement du modèle (think=true)",
        thinkOffTitle: "Désactiver le raisonnement du modèle (think=false) — réponse directe, sans bloc think",
        lastUpdate: "Dernière mise à jour",
        // Bouton « ? » — modale du guide utilisateur (initUserDocs).
        userDocs: "Guide de l'utilisateur",
        docsDownload: "Télécharger .md",
        docsClose: "Fermer",
        docsLoadError: "Impossible de charger le guide",
        docsTranslationFailed: "Cette langue est temporairement indisponible — la version russe est affichée.",
        // Suffixe statistiques des modèles (liste déroulante ouverte).
        statSeconds: "s",
        // Miroir de _SHARED_PROMPT_PREFIX de ai/core/i18n.py.
        sharedPrefix: "[Partagé]",
        // Bouton « Test » — envoi du code du modèle vers DL (page « Реши задачу »).
        dlTestButton: "Test",
        // AI désactivé pour le cours courant (DL canUseAi=false) — le WS est
        // fermé avec le code 4404 (voir consumers.py AI_DISABLED_CLOSE_CODE).
        aiDisabled: "L'utilisation de l'IA n'est pas autorisée dans ce cours (dl.gsu.by n'a pas accordé l'accès à votre compte). Veuillez contacter votre enseignant ou le support technique.",
        dlTesting: "DL : test en cours…",
        dlNoCode: "Aucun bloc de code trouvé dans la dernière réponse du modèle",
        dlNoLanguage: "Choisissez un langage de programmation — il détermine l'extension du fichier",
        dlNoNode: "La page est ouverte sans tâche — le test est indisponible",
        dlTimeout: "DL : le test ne s'est pas terminé dans le délai imparti",
        dlSendFailed: "DL : échec de l'envoi de la solution pour le test",
        dlEmptyComment: "DL : test terminé",
        // La machine (Delta) qui a effectué le test DL (deltaName).
        dlMachine: "machine : {0}",
        // Données du test échoué (get-test-data) sur la page « Résoudre la tâche ».
        dlTestHeading: "Test n° {0}",
        dlTestInput: "Données d'entrée",
        dlTestOutput: "Sortie (attendue)",
        dlTestTruncated: "(début)",
        dlTestUnavailable: "DL n'a pas fourni les données du test : la diffusion des données de test est interdite par les paramètres du cours ou les données sont indisponibles.",
        fileAttach: "Fichier",
        fileAttachTitle: "Joindre un fichier (images — modèles avec vision uniquement)",
        fileRemove: "Retirer le fichier",
        fileUploading: "Chargement du fichier…",
        fileReady: "Fichier joint : {0}",
        fileUnsupported: "Ce type de fichier n'est pas pris en charge",
        fileTooLarge: "Le fichier est trop volumineux (maximum {0} Mo)",
        fileBad: "Impossible de lire le fichier",
        fileNoText: "Aucun texte trouvé dans le fichier",
        fileEncrypted: "Le fichier est protégé par mot de passe — joignez-en un autre",
        fileActiveContent: "Le fichier contient du contenu actif et a été rejeté",
        fileRequiresVision: "Une image ne peut être jointe qu'à un modèle doté de la vision. Choisissez un autre modèle.",
        fileTokenExpired: "La pièce jointe a expiré — joignez le fichier à nouveau",
        fileBinary: "Le fichier semble binaire — joignez un fichier texte",
        fileSendFailed: "Échec de l'envoi du fichier au serveur",
        fileStoreUnavailable: "Le stockage des pièces jointes est temporairement indisponible",
        sessionExpired: "La session a expiré. Rechargez la page.",
        voiceStatus: {
            listening: "Enregistrement vocal",
            recognized: "Reconnu : ",
            recognizing: "Reconnaissance...",
            error: "Erreur : ",
            readyForVoice: "Prêt pour la saisie vocale",
            notSupported: "Saisie vocale non supportée par votre navigateur ou pas de microphone",
            startError: "Erreur de démarrage de l'enregistrement",
            noResponse: "Aucune réponse à lire",
            textEmpty: "Texte à lire vide",
            noText: "Pas de texte à lire",
            speaking: "Lecture...",
            speechEnd: "Lecture terminée",
            speechError: "Erreur de lecture",
            speechStopped: "Lecture arrêtée",
            connectionError: "Erreur : connexion non établie",
            waitForModel: "Attendez la réponse du modèle avant une nouvelle requête",
            messageSent: "Message envoyé",
            connectionEstablished: "Connexion établie.",
            connectionClosed: "Connexion fermée",
            wsError: "Erreur de connexion",
            ready: 'Prêt. Cliquez sur "Mode vocal" pour activer les fonctions vocales.',
            recording_error: "Erreur d'enregistrement",
            recognition_failed: "Échec de reconnaissance",
            server_error: "Erreur de connexion au serveur",
            rate_limited: "Trop de requêtes. Réessayez plus tard.",
            microphone_denied: "Accès au micro refusé",
            microphone_not_found: "Microphone introuvable",
            max_time_exceeded: "Durée d'enregistrement dépassée",
            select_prog_lang: "Sélectionnez le langage de programmation",
            taskLoadError: "Impossible de charger l'énoncé de la tâche",
            taskNotFound: "Tâche non trouvée",
            task: "Tâche :",
            codetx: "Code du programme :",
            taskplace: "Collez ici l'énoncé de la tâche",
            tokensRemaining: "Restant"
        },
        groqLoading: "Chargement des limites...",
        groqUnavailable: "Limites indisponibles",
        groqTokens: "jetons",
        groqRequests: "requêtes/min",
        groqRequestsDaily: "requêtes/jour",
        groqRemaining: "Restant",
        loadTimeFooter: "Chargement : {total} s",
        // Chaînes non réécrites par les apllicateurs selectLang des pages :
        // accordéon, libellés des groupes de modèles, modale d'aide, aria, alertes.
        showLabel: "Afficher :",
        hideLabel: "Masquer :",
        myModelsGroup: "Mes modèles",
        sharedModelsGroup: "Partagés avec moi",
        publicModelsGroup: "Publics",
        noModels: "Aucun modèle disponible aujourd'hui",
        modelName: "Nom du modèle",
        docsTour: "Aide",
        openMenu: "Ouvrir le menu",
        notConnected: "Connexion non établie. Veuillez patienter...",
        notConnectedShort: "Connexion non établie",
        waitResponse: "Attendez la réponse du modèle avant une nouvelle requête.",
        noModelsToday: "Aucun modèle disponible aujourd'hui. Réessayez plus tard.",
        enterMessage: "Veuillez saisir un message",
        enterTaskOrCode: "Veuillez saisir l'énoncé de la tâche ou le code du programme",
        chooseProgLangFirst: "Choisissez un langage de programmation avant d'envoyer",
        emptyTaskText: "Énoncé de la tâche vide",
        dlResultUnavailableRaw: "résultat du test indisponible",
        contextCleared: "Contexte effacé"
    }
};

function getVoiceStatusText(key, param) {
    param = param || '';
    var selectLang = document.getElementById('selectLang');
    var lang = selectLang.options[selectLang.selectedIndex].getAttribute('language');
    var msg = (localization[lang] && localization[lang].voiceStatus && localization[lang].voiceStatus[key])
              || (localization.Russian.voiceStatus[key]) || key;
    return msg + param;
}

function getUiString(key, defaultValue) {
    defaultValue = defaultValue || '';
    var selectLang = document.getElementById('selectLang');
    var lang = selectLang.options[selectLang.selectedIndex].getAttribute('language');
    var dict = localization[lang] || {};
    return dict[key] || (dict.voiceStatus && dict.voiceStatus[key]) || defaultValue;
}

// === Вложение файла (все клиентские страницы) ==============================
//
// Одно вложение на сообщение. Текст/PDF/DOCX/XLSX сервер извлекает в текст и
// отдаёт любой модели; картинка (PNG/JPEG/GIF/WebP) разрешена только модели со
// зрением и передаётся настоящим multimodal-вложением. Байты картинки не идут
// через WS: HTTP-загрузка возвращает одноразовый токен, сам файл лежит в
// Django-кэше (ai/services/file_upload.py). Гейт на сервере — consumers.py.
var pendingFile = null;
var fileUploading = false;
var _fileAttachWired = false;

function getFormCsrfToken() {
    var field = document.querySelector('#chatForm input[name="csrfmiddlewaretoken"]');
    if (field && field.value) return field.value;
    return (typeof getCsrfToken === 'function') ? getCsrfToken() : '';
}

// В новом интерфейсе модель выбирается радиокнопками в popup-селекторе
// (#model-select-popup-models); #select остаётся только в классическом DOM.
function getSelectedModelRadio() {
    var radio = document.querySelector(
        '#model-select-popup-models input[name="model-select-item"]:checked');

    if (!radio) console.error("Error no radio, broken template or script.");
}

function getSelectedModelKey() {
    var radio = getSelectedModelRadio();
    if (radio && radio.value) return radio.value;
}

function currentModelSupportsVision() {
    var radio = getSelectedModelRadio();
    if (radio) return radio.getAttribute('data-vision') === '1';
}

function fileUiText(key, fallback, value) {
    var text = getUiString(key, fallback);
    return (value === undefined) ? text : String(text).replace('{0}', value);
}

function fileNeedsVision(name) {
    return /\.(png|jpe?g|gif|webp)$/i.test(String(name || ''));
}

function setFileStatus(text, isError) {
    var el = document.getElementById('fileAttachStatus');
    if (!el) return;
    el.textContent = text || '';
    el.title = text || '';
    if (isError) el.classList.add('is-error');
    else el.classList.remove('is-error');
}

function clearPendingFile(clearStatus) {
    pendingFile = null;
    var clearBtn = document.getElementById('fileClearBtn');
    if (clearBtn) clearBtn.hidden = true;
    var input = document.getElementById('fileInput');
    if (input) input.value = '';
    if (clearStatus !== false) setFileStatus('', false);
    updateFileUi();
}

function updateFileUi() {
    var wrap = document.getElementById('fileAttach');
    if (!wrap) return;
    // Спокойный акцент на кнопке, пока файл ждёт отправки (CSS .has-file).
    wrap.classList.toggle('has-file', !!pendingFile);
    var btn = document.getElementById('fileAttachBtn');
    // Документы сервер принимает и без выбранной модели (модель нужна только
    // для vision-гейта картинок), поэтому блокируем кнопку лишь на время
    // загрузки — иначе в окружении без моделей она выглядит «сломанной».
    if (btn) btn.disabled = fileUploading;
    // Картинка, а модель без зрения (или не выбрана) — очищаем и объясняем.
    if (pendingFile && pendingFile.kind === 'image' && !currentModelSupportsVision()) {
        clearPendingFile(false);
        setFileStatus(getUiString('fileRequiresVision', ''), true);
    }
}

function fileErrorMessage(code) {
    switch (code) {
        case 'file_requires_vision': return getUiString('fileRequiresVision', '');
        case 'file_unsupported_type': return getUiString('fileUnsupported', '');
        case 'file_too_large': {
            var wrap = document.getElementById('fileAttach');
            var maxMb = wrap ? wrap.getAttribute('data-max-mb') : '';
            return fileUiText('fileTooLarge', '', maxMb || '10');
        }
        case 'file_no_text': return getUiString('fileNoText', '');
        case 'file_encrypted': return getUiString('fileEncrypted', '');
        case 'file_active_content': return getUiString('fileActiveContent', '');
        case 'file_binary': return getUiString('fileBinary', '');
        case 'file_token_expired': return getUiString('fileTokenExpired', '');
        case 'file_store_unavailable': return getUiString('fileStoreUnavailable', '');
        case 'session': return getUiString('sessionExpired', '');
        default: return getUiString('fileBad', '');
    }
}

function uploadFile(file) {
    if (!file || fileUploading) return;
    if (fileNeedsVision(file.name) && !currentModelSupportsVision()) {
        setFileStatus(getUiString('fileRequiresVision', ''), true);
        return;
    }
    var wrap = document.getElementById('fileAttach');
    var maxMb = parseInt(wrap ? wrap.getAttribute('data-max-mb') : '0', 10);
    if (maxMb > 0 && file.size > maxMb * 1024 * 1024) {
        setFileStatus(fileUiText('fileTooLarge', '', maxMb), true);
        return;
    }
    // Модель не обязательна: документ сервер превратит в текст для любой
    // модели (или до её выбора), а картинку уже отсеял vision-гейт выше.
    var model = getSelectedModelKey();

    fileUploading = true;
    updateFileUi();
    setFileStatus(getUiString('fileUploading', ''), false);

    var form = new FormData();
    form.append('file', file);
    form.append('model', model);
    var headers = {};
    var token = getFormCsrfToken();
    if (token) headers['X-CSRFToken'] = token;

    fetch('/ai/api/file/', {
        method: 'POST',
        headers: headers,
        body: form,
        credentials: 'same-origin'
    }).then(function (response) {
        return response.text().then(function (text) {
            var data = null;
            try { data = JSON.parse(text); } catch (e) { data = null; }
            if (!data) {
                // HTML вместо JSON — протухшая сессия (редирект на логин).
                throw { code: (response.status === 401 || response.status === 403) ? 'session' : 'fileBad' };
            }
            // _deny_access отдаёт {"error": ...} без code — это отказ доступа,
            // а не повреждённый файл.
            if (!data.ok && !data.code) {
                data.code = (response.status === 401 || response.status === 403) ? 'session' : 'fileBad';
            }
            return data;
        });
    }).then(function (data) {
        if (!data.ok) throw { code: data.code || 'fileBad' };
        pendingFile = {
            kind: data.kind,
            name: data.name,
            mime: data.mime,
            size: data.size,
            text: data.text,
            truncated: !!data.truncated,
            pages: data.pages,
            token: data.token
        };
        var clearBtn = document.getElementById('fileClearBtn');
        if (clearBtn) clearBtn.hidden = false;
        setFileStatus(fileUiText('fileReady', '', data.name), false);
    }).catch(function (error) {
        pendingFile = null;
        var clearBtn = document.getElementById('fileClearBtn');
        if (clearBtn) clearBtn.hidden = true;
        setFileStatus(fileErrorMessage(error && error.code), true);
    }).then(function () {
        fileUploading = false;
        updateFileUi();
    });
}

function getAttachmentPayload() {
    return pendingFile;
}

function applyFileAttachLabels() {
    var btn = document.getElementById('fileAttachBtn');
    if (btn) {
        btn.textContent = '📎 ' + getUiString('fileAttach', 'Файл');
        btn.title = getUiString('fileAttachTitle', '');
        btn.setAttribute('aria-label', btn.title);
    }
    var clearBtn = document.getElementById('fileClearBtn');
    if (clearBtn) {
        clearBtn.title = getUiString('fileRemove', '');
        clearBtn.setAttribute('aria-label', clearBtn.title);
    }
    if (pendingFile) {
        setFileStatus(fileUiText('fileReady', '', pendingFile.name), false);
    }
}

function initFileAttach() {
    var wrap = document.getElementById('fileAttach');
    if (!wrap) return;
    var input = document.getElementById('fileInput');
    var attachBtn = document.getElementById('fileAttachBtn');
    var clearBtn = document.getElementById('fileClearBtn');
    if (!_fileAttachWired) {
        _fileAttachWired = true;
        if (attachBtn && input) {
            attachBtn.addEventListener('click', function () {
                if (attachBtn.disabled) return;
                input.click();
            });
        }
        if (input) {
            input.addEventListener('change', function () {
                var file = input.files && input.files[0];
                if (file) uploadFile(file);
                input.value = '';
            });
        }
        if (clearBtn) {
            clearBtn.addEventListener('click', function () { clearPendingFile(true); });
        }
        // Смена модели (popup-радио или классический #select) — пересчёт
        // доступности кнопки и vision-гейта для уже прикреплённой картинки.
        var popupModels = document.getElementById('model-select-popup-models');
        if (popupModels) popupModels.addEventListener('change', updateFileUi);
    }
    updateFileUi();
    applyFileAttachLabels();
}

// === Accordion: единый источник подписей (правило триязычного клиента) ===
// Роли и префиксы «Показать:/Скрыть:» зависят только от текущего языка UI;
// один хелпер вместо четырёх копий roleLabels (ai-common.js ×3, find_error.js).
function _accordionLabels() {
    var selectLang = document.getElementById('selectLang');
    var langAttr = selectLang ? selectLang.options[selectLang.selectedIndex].getAttribute('language') : 'Russian';
    var roleLabels = {
        Russian: { user: 'Вы', assistant: 'Ассистент', other: 'Другое', dl: 'DL' },
        English: { user: 'You', assistant: 'Assistant', other: 'Others', dl: 'DL' },
        French: { user: 'Vous', assistant: 'Assistant', other: 'Autres', dl: 'DL' }
    };
    function getRoleLabel(role) {
        return (roleLabels[langAttr] && roleLabels[langAttr][role]) ? roleLabels[langAttr][role] : role;
    }
    return {
        role: getRoleLabel,
        show: function (label) { return getUiString('showLabel', 'Показать:') + ' ' + label; },
        hide: function (label) { return getUiString('hideLabel', 'Скрыть:') + ' ' + label; }
    };
}

// === Interface language persistence (in the ai_state cookie) ===

function saveInterfaceLanguage() {
    try {
        var selectLang = document.getElementById('selectLang');
        if (selectLang && selectLang.selectedIndex >= 0) {
            setAiState({ lang: selectLang.options[selectLang.selectedIndex].getAttribute('language') });
        }
    } catch (e) {}
}

function restoreInterfaceLanguage() {
    try {
        var savedLang = getAiState().lang;
        if (!savedLang) return;
        var selectLang = document.getElementById('selectLang');
        if (!selectLang) return;
        var option = Array.from(selectLang.options).find(function(o) { return o.getAttribute('language') === savedLang; });
        if (option) selectLang.selectedIndex = option.index;
    } catch (e) {}
}

// === Shared text persistence ===

function saveSharedText() {
    try {
        var messageText = document.getElementById('messageText') || document.getElementById('taskText');
        var codeText = document.getElementById('codeText');
        var saved = JSON.parse(localStorage.getItem(SHARED_TEXT_KEY) || '{}');
        if (messageText) saved.message = messageText.value;
        if (codeText) saved.code = codeText.value;
        localStorage.setItem(SHARED_TEXT_KEY, JSON.stringify(saved));
    } catch (e) {}
}

function restoreSharedText() {
    try {
        var saved = JSON.parse(localStorage.getItem(SHARED_TEXT_KEY) || '{}');
        var messageText = document.getElementById('messageText') || document.getElementById('taskText');
        var codeText = document.getElementById('codeText');
        if (messageText && saved.message !== undefined) messageText.value = saved.message;
        if (codeText && saved.code !== undefined) codeText.value = saved.code;
    } catch (e) {}
}

// === Автозагрузка условия задачи по nodeId (найден в DL-ссылке: ?nid=…) ===
//
// Со страницы задачи dl.gsu.by кнопки ведут на /ai/chat/ / /ai/find-error/
// / /ai/solve-problem/ с параметрами ?uid=…&nid=…&compiler_b64=….
// Раньше «В чём ошибка?» и «Чат с DLAI» nid игнорировали вовсе (на странице
// задач он не задан) — текст задачи никогда не подставлялся в поле.
// Эта функция — простой лоадер, общий для find_error.js и chat_template.js
// (decide_task.js использует собственную расширенную версию с per-node
// localStorage и гонкой последовательности — там префилл с давних пор есть).
//
// DL-сессия юзера могла протухнуть: task-info отвечает 302 на dl.gsu.by,
// fetch падает с «Failed to fetch» — поле остаётся как было, показываем
// статус честно. Одн повтор на транзиентный сбой.
var _aiTaskLoadSeq = 0;

// === Общие хелперы страниц (были инлайн-скриптами в шаблонах) ========
//
// Правило проекта: в шаблонах — только разметка, весь JS — в файлах
// (static/admin/js/*.js). Раньше в base_chat.html/chat.html/decide-task.html/
// find-error.html лежали три инлайн-скрипта; здесь им место.
//
// 1) initAiTaskNodeId — выставляет window.AI_TASK_NODE_ID из поля страницы
//    (data-node-id). Раньше — инлайн-скрипт в каждом из трёх шаблонов.
//    Порядок: DOMContentLoaded (раньше window.onload) — те же страничные
//    скрипты читают значение в window.onload, значит оно уже готово.
// 2) initTypeSwitcher — переключатель «Чат / Реши задачу / В чём ошибка?».
//    Раньше — инлайн-функция goToAiPage + атрибут onchange в шаблоне.

function initAiTaskNodeId() {
    // Поле с nid: у чата и «Реши задачу» — #messageText, у «В чём ошибка?» —
    // #taskText. Берём первое найденное с data-node-id.
    var hosts = ['messageText', 'taskText'];
    for (var i = 0; i < hosts.length; i++) {
        var el = document.getElementById(hosts[i]);
        if (el && el.dataset && el.dataset.nodeId) {
            window.AI_TASK_NODE_ID = el.dataset.nodeId;
            return;
        }
    }
    window.AI_TASK_NODE_ID = window.AI_TASK_NODE_ID || '';
}

function initTypeSwitcher() {
    var select = document.getElementById('selectType');
    if (!select) return;
    // Старый инлайн-обработчик (onchange="goToAiPage(this)") удалён — здесь
    // слушатель на change, чтобы разметка шаблона оставалась чистой.
    if (select.dataset.aiSwitchBound === '1') return;
    select.dataset.aiSwitchBound = '1';
    select.addEventListener('change', function () {
        var option = select.options[select.selectedIndex];
        var target = option && option.dataset ? option.dataset.link : '';
        if (!target) return;
        try { setAiState({ tab: target }); } catch (e) {}
        var query = window.location.search || '';
        window.location.href = query ? target + query : target;
    });
}

function updateDialogueCopy() {
    document.querySelectorAll('[data-dialogue-text]').forEach(function(element) {
        element.textContent = getUiString(element.dataset.dialogueText, element.textContent);
    });
    document.querySelectorAll('.chat-message-details > summary').forEach(function(summary) {
        summary.textContent = getUiString('responseDetails', 'Детали ответа');
    });
}

function initDialogueWorkspace() {
    if (!isDialoguePage) return;
    var slot = document.getElementById('composerModelSlot');
    var select = document.getElementById('select');
    if (slot && select) {
        slot.appendChild(select);
        var think = document.getElementById('thinkToggleBtn');
        if (think) slot.appendChild(think);
    }

    var start = document.querySelector('.problem-starter-action');
    if (start) {
        start.addEventListener('click', function() {
            document.getElementById(start.dataset.focusInput).focus();
        });
    }
    document.getElementById('selectLang').addEventListener('change', updateDialogueCopy);
    updateDialogueCopy();
}

// === Вид интерфейса: новый / классический (chat + оба задачных режима) =====
//
// Выбор общий для всех трёх страниц: localStorage ('ai-ui-layout') плюс
// атрибут data-ui на <html> (ставится инлайн-скриптом base_chat.html до первой
// отрисовки, поэтому переключение не мигает). Классический вид — это исходный
// каскад репозитория: chat.css (редизайн всех трёх режимов) ВЫКЛЮЧАЕТСЯ,
// работают ai.css и страничные CSS. Поэтому логика живёт здесь, а не в
// chat_template.js — вид нужен и в «Реши задачу», и в «В чём ошибка».
var AI_LAYOUT_KEY = 'ai-ui-layout';

var AI_LAYOUT_COPY = {
    Russian: {
        classic: 'Старый вид',
        modern: 'Новый вид',
        toClassic: 'Переключить на старый вид',
        toModern: 'Переключить на новый вид'
    },
    English: {
        classic: 'Classic view',
        modern: 'New view',
        toClassic: 'Switch to the classic view',
        toModern: 'Switch to the new view'
    },
    French: {
        classic: 'Vue classique',
        modern: 'Nouvelle vue',
        toClassic: 'Passer à la vue classique',
        toModern: 'Passer à la nouvelle vue'
    }
};

function aiLayoutCopy() {
    var select = document.getElementById('selectLang');
    var option = select && select.options[select.selectedIndex];
    return AI_LAYOUT_COPY[option && option.getAttribute('language')] || AI_LAYOUT_COPY.Russian;
}

function currentAiLayout() {
    return document.documentElement.getAttribute('data-ui') === 'classic' ? 'classic' : 'modern';
}

// Селектор модели: в новом виде он стоит у кнопок отправки (#composerModelSlot),
// в старом — в шапке перед переключателем режима (как было в репозитории).
function moveModelSelector(layout) {
    var select = document.getElementById('select');
    if (!select) return;
    var think = document.getElementById('thinkToggleBtn');
    if (layout === 'classic') {
        var row = document.querySelector('.line-panel > div:first-child');
        if (!row) return;
        var anchor = document.getElementById('selectType');
        if (anchor && anchor.parentNode === row) row.insertBefore(select, anchor);
        else row.appendChild(select);
        if (think) {
            if (anchor && anchor.parentNode === row) row.insertBefore(think, anchor);
            else row.appendChild(think);
        }
    } else {
        var slot = document.getElementById('composerModelSlot');
        if (!slot) return;
        slot.appendChild(select);
        if (think) slot.appendChild(think);
    }
}

// Ручка ресайза: в старом каркасе она лежала ВНУТРИ .dv (position: relative) —
// у левой кромки правой панели, как в ai.css/decide_task.css/find_error.css.
// В новом виде её место задаёт chat.css, поэтому возвращаем на исходное место.
var aiResizeHandleHome = null;

function placeResizeHandle(layout) {
    var handle = document.querySelector('.resize-button');
    var dv = document.querySelector('.dv');
    if (!handle || !dv) return;
    if (!aiResizeHandleHome) {
        aiResizeHandleHome = { parent: handle.parentNode, next: handle.nextSibling };
    }
    if (layout === 'classic') {
        if (handle.parentNode !== dv) dv.insertBefore(handle, dv.firstChild);
    } else if (aiResizeHandleHome.parent && handle.parentNode !== aiResizeHandleHome.parent) {
        aiResizeHandleHome.parent.insertBefore(handle, aiResizeHandleHome.next);
    }
}

function updateLayoutToggle() {
    var button = document.getElementById('layoutToggleBtn');
    if (!button) return;
    var copy = aiLayoutCopy();
    var layout = currentAiLayout();
    var text = button.querySelector('.layout-toggle-text');
    if (text) text.textContent = (layout === 'classic') ? copy.classic : copy.modern;
    var next = (layout === 'classic') ? copy.toModern : copy.toClassic;
    button.title = next;
    button.setAttribute('aria-label', next);
    button.setAttribute('aria-pressed', layout === 'classic' ? 'true' : 'false');
}

function aiChatStylesheet() {
    var links = document.querySelectorAll('link[rel="stylesheet"]');
    for (var i = 0; i < links.length; i++) {
        var href = links[i].getAttribute('href') || '';
        if (/\/chat\.css(\?|$)/.test(href)) return links[i];
    }
    return null;
}

function setChatStylesheet(enabled) {
    var link = aiChatStylesheet();
    if (!link) return;
    link.disabled = !enabled;
    if (link.sheet) link.sheet.disabled = !enabled;
}

// В старом интерфейсе сообщения приходили свёрнутыми — раскрывались кликом
// по полосе роли (accordion).
function collapseMessagesForClassic() {
    var messages = document.getElementById('messages');
    if (!messages) return;
    var L = _accordionLabels();
    var roles = window._accordionRoles || [];
    messages.querySelectorAll(':scope > li').forEach(function (li, idx) {
        var btn = li.querySelector('.accordion');
        var panel = li.querySelector('.panel');
        if (!btn || !panel) return;
        panel.classList.remove('open');
        btn.classList.remove('active');
        btn.textContent = L.show(L.role(roles[idx] || 'other'));
    });
}

// ai-common.js раскрывает всю ленту на странице диалога. В классическом виде
// сохраняем прежнее поведение: новые сообщения приходят свёрнутыми.
var aiExpandAllMessages = window.expandAllMessages;
window.expandAllMessages = function () {
    if (currentAiLayout() === 'classic') {
        collapseMessagesForClassic();
        return;
    }
    if (typeof aiExpandAllMessages === 'function') aiExpandAllMessages();
};

function applyUiLayout(layout) {
    document.documentElement.setAttribute('data-ui', layout);
    try { localStorage.setItem(AI_LAYOUT_KEY, layout); } catch (e) {}
    setChatStylesheet(layout !== 'classic');
    moveModelSelector(layout);
    placeResizeHandle(layout);
    updateLayoutToggle();
    // Chat-специфика (подсказка ввода, авто-рост поля) — если скрипт страницы
    // её определил: на задачных страницах этих функций нет.
    if (typeof applyChatPlaceholder === 'function') applyChatPlaceholder();
    if (typeof autoGrowComposer === 'function') autoGrowComposer();
    if (layout === 'classic') {
        collapseMessagesForClassic();
    } else if (typeof window.expandAllMessages === 'function') {
        // Назад в новый вид: лента снова раскрыта (в классическом она свёрнута).
        window.expandAllMessages();
    }
    var messages = document.getElementById('messages');
    if (messages) messages.scrollTop = messages.scrollHeight;
}

function toggleUiLayout() {
    applyUiLayout(currentAiLayout() === 'classic' ? 'modern' : 'classic');
}

function initUiLayout() {
    var button = document.getElementById('layoutToggleBtn');
    if (!button) return;
    button.addEventListener('click', toggleUiLayout);
    // Подпись кнопки переводится вместе с языком интерфейса.
    var selectLang = document.getElementById('selectLang');
    if (selectLang) selectLang.addEventListener('change', updateLayoutToggle);
    applyUiLayout(currentAiLayout());
}

// 3) initCommonPageActions — обработчики кнопок, которые раньше были
//    инлайновыми атрибутами в разметке (onclick="…"/onsubmit="…").
//    Правило проекта: в шаблонах — только разметка, весь JS — в файлах.
//    Здесь: голос (режим/ввод/вывод), «Очистить», ресайз формы и отправка.
//    Страничные скрипты (chat_template.js/decide_task.js/find_error.js)
//    переопределяют sendMessage — вызываем именно window.sendMessage,
//    чтобы подхватилась нужная версия.
function initCommonPageActions() {
    // Кнопки голоса и «Очистить» — делегирование по id (разметка может
    // перерисовываться, поэтому ищем элемент на клике, а не в init).
    document.addEventListener('click', function (event) {
        var target = event.target;
        if (!target || !target.closest) return;
        var btn = target.closest('button');
        if (!btn) return;
        if (btn.id === 'voiceModeBtn') {
            if (typeof toggleVoiceControls === 'function') toggleVoiceControls();
        } else if (btn.id === 'voiceInputBtn') {
            if (typeof toggleVoiceInput === 'function') toggleVoiceInput();
        } else if (btn.id === 'voiceOutputBtn') {
            if (typeof speakLastResponse === 'function') speakLastResponse();
        } else if (btn.id === 'clearContextBtn') {
            if (typeof clearContext === 'function') clearContext();
        }
    });

    // Ресайз формы переписки (за ручку 🠔).
    document.addEventListener('mousedown', function (event) {
        var handle = event.target.closest ? event.target.closest('.resize-button') : null;
        if (!handle) return;
        if (typeof startResize === 'function') startResize(event);
    });

    // Отправка формы переписки: прежний onsubmit="sendMessage(event)".
    // Привязка к #chatForm (форма переписки в base_chat.html), а не к любой
    // форме на странице: у «Моих моделей» своя форма (ai-um-form).
    document.addEventListener('submit', function (event) {
        var form = event.target;
        if (!form || form.id !== 'chatForm') return;
        // Страничный скрипт (chat_template.js/decide_task.js/find_error.js)
        // переопределяет sendMessage — зовём именно window.sendMessage.
        if (typeof window.sendMessage === 'function') {
            window.sendMessage(event);
        } else {
            event.preventDefault();
        }
    });
}

function _aiTaskCurrentUiLanguage() {
    var selectLangEl = document.getElementById('selectLang');
    if (selectLangEl && selectLangEl.selectedIndex >= 0) {
        return selectLangEl.options[selectLangEl.selectedIndex].getAttribute('language') || 'Russian';
    }
    return 'Russian';
}

async function aiLoadTaskFromUrl(targetTextarea, opts) {
    var force = !!(opts && opts.force);
    var nodeId = String(
        window.AI_TASK_NODE_ID ||
        (targetTextarea && targetTextarea.dataset && targetTextarea.dataset.nodeId) || ''
    ).trim();
    if (!nodeId) return false;
    if (!force && targetTextarea && targetTextarea.value.trim()) return true; // в поле есть рукописный текст
    var seq = ++_aiTaskLoadSeq;
    var lastError = null;
    for (var attempt = 0; attempt < 2; attempt++) {
        try {
            var url = new URL('/ai/api/task-info/', window.location.origin);
            url.searchParams.set('nodeId', nodeId);
            url.searchParams.set('removeHtmlTags', 'true');
            url.searchParams.set('ui_language', _aiTaskCurrentUiLanguage());
            var response = await fetch(url.toString());
            if (!response.ok) throw new Error('HTTP ' + response.status);
            var data = await response.json();
            var statement = data.statement || data.currentStatement || '';
            if (!String(statement).trim()) throw new Error('Пустое условие задачи');
            if (seq !== _aiTaskLoadSeq) return true; // уже начал более свежую загрузку
            if (targetTextarea) {
                targetTextarea.value = statement;
                if (typeof saveSharedText === 'function') saveSharedText();
            }
            return true;
        } catch (error) {
            lastError = error;
            if (attempt === 0) {
                await new Promise(function (resolve) { setTimeout(resolve, 700); });
                if (seq !== _aiTaskLoadSeq) return false;
            }
        }
    }
    console.error('aiLoadTaskFromUrl failed:', lastError);
    updateVoiceStatus(getUiString('taskLoadError', 'Не удалось загрузить условие задачи'));
    return false;
}

// === Accordion ===

// Роль сообщения для accordion. Приоритет: явная метка li.dataset.role
// (напр. 'dl' у результата тестирования), затем маркеры текста диалога
// (эхо пользователя / ответ ИИ — consumers.py), и только потом legacy-паритет
// i%2. Паритет ломается при вставке любого промежуточного сообщения, поэтому
// он остаётся лишь последним фолбэком для старой сохранённой переписки.
function _detectMessageRole(li, index) {
    if (li.dataset && li.dataset.role) return li.dataset.role;
    var text = li.textContent || '';
    if (text.indexOf('Обрабатываю запрос пользователя') !== -1) return 'user';
    if (text.indexOf('Запрос успешно обработан') !== -1) return 'assistant';
    return index % 2 === 0 ? 'user' : 'assistant';
}

function initAccordionForMessages() {
    var messages = document.getElementById('messages');
    var allMessages = messages.querySelectorAll(':scope > li');
    var roles = [];
    for (var i = 0; i < allMessages.length; i++) {
        roles.push(_detectMessageRole(allMessages[i], i));
    }

    var L = _accordionLabels();

    allMessages.forEach(function(li, idx) {
        if (!li.classList.contains('accordion-li')) {
            li.classList.add('accordion-li');
            var role = roles[idx] || 'other';
            li.classList.remove('msg-user', 'msg-assistant');
            if (role === 'user') li.classList.add('msg-user');
            if (role === 'assistant') li.classList.add('msg-assistant');
            if (role === 'dl') li.classList.add('msg-dl');

            var btn = document.createElement('button');
            btn.className = 'accordion';
            if (role === 'user') btn.classList.add('accordion-user');
            if (role === 'assistant') btn.classList.add('accordion-assistant');
            if (role === 'dl') btn.classList.add('accordion-dl');
            btn.textContent = L.show(L.role(role));

            var panel = document.createElement('div');
            panel.className = 'panel';
            while (li.firstChild) panel.appendChild(li.firstChild);
            li.appendChild(btn);
            li.appendChild(panel);

            btn.addEventListener('click', function() {
                panel.classList.toggle('open');
                btn.classList.toggle('active');
                btn.textContent = panel.classList.contains('open')
                    ? L.hide(L.role(role))
                    : L.show(L.role(role));
            });
        }
    });

    window._accordionRoles = roles;

    if (allMessages.length > 0) {
        if (isDialoguePage) {
            expandAllMessages();
            return;
        }
        var lastLi = allMessages[allMessages.length - 1];
        var lastBtn = lastLi.querySelector('.accordion');
        var lastPanel = lastLi.querySelector('.panel');
        if (lastBtn && lastPanel) {
            var lastRole = roles[allMessages.length - 1] || 'other';
            // По умолчанию ВСЕ ответы свёрнуты — раскрываются только по клику.
            lastPanel.classList.remove('open');
            lastBtn.classList.remove('active');
            lastBtn.textContent = L.show(L.role(lastRole));
        }
    }
}

// Чат: раскрыть все сообщения ленты (роль-чип остаётся переключателем —
// клик по нему по-прежнему сворачивает отдельное сообщение).
function expandAllMessages() {
    var messages = document.getElementById('messages');
    if (!messages) return;
    // Только прямые потомки #messages — вложенные li из markdown-списков
    // внутри панелей не трогаем (как в initAccordionForMessages).
    var allMessages = messages.querySelectorAll(':scope > li');
    var L = _accordionLabels();
    var roles = window._accordionRoles || [];
    // Автоскролл вниз — только если пользователь и так читал конец ленты.
    var wasAtBottom = (messages.scrollHeight - messages.scrollTop - messages.clientHeight) < 240;

    allMessages.forEach(function(li, idx) {
        var btn = li.querySelector('.accordion');
        var panel = li.querySelector('.panel');
        if (!btn || !panel) return;
        var role = roles[idx] || 'other';
        panel.classList.add('open');
        btn.classList.add('active');
        btn.textContent = L.hide(L.role(role));
    });

    if (wasAtBottom) {
        messages.scrollTo({ top: messages.scrollHeight, behavior: 'auto' });
    }
}

// Подпись «Последнее обновление» в сайдбаре (base_chat.html) — переводится
// вместе с остальными строками UI при смене языка интерфейса.
function updateLastUpdateLabel() {
    var label = document.querySelector('.ai-last-update-label');
    if (label) label.textContent = getUiString('lastUpdate', 'Последнее обновление');
}

function updateAccordionLabels() {
    var L = _accordionLabels();

    var allMessages = document.getElementById('messages').querySelectorAll(':scope > li');
    var roles = window._accordionRoles || [];
    allMessages.forEach(function(li, idx) {
        var btn = li.querySelector('.accordion');
        var panel = li.querySelector('.panel');
        if (btn && panel) {
            var role = roles[idx] || 'other';
            btn.textContent = panel.classList.contains('open')
                ? L.hide(L.role(role))
                : L.show(L.role(role));
        }
    });
}

function collapseAllMessages() {
    if (isDialoguePage) {
        expandAllMessages();
        return;
    }
    // Только прямые потомки #messages (как в initAccordionForMessages):
    // querySelectorAll('li') зацепил бы вложенные li из markdown-списков
    // внутри панелей — индексы ролей съезжали бы и кнопки получали «Други».
    var allMessages = document.getElementById('messages').querySelectorAll(':scope > li');
    var L = _accordionLabels();
    var roles = window._accordionRoles || [];

    // Все ответы свёрнуты — раскрываются только вручную (клик по кнопке).
    allMessages.forEach(function(li, idx) {
        var btn = li.querySelector('.accordion');
        var panel = li.querySelector('.panel');
        var role = roles[idx] || 'other';
        if (btn && panel) {
            panel.classList.remove('open');
            btn.classList.remove('active');
            btn.textContent = L.show(L.role(role));
        }
    });
}

// === Resize helpers ===

var isResizing = false;

function startResize(event) {
    isResizing = true;
    document.body.style.cursor = 'ew-resize';
    document.body.style.userSelect = 'none';
    window.addEventListener('mousemove', resize);
    window.addEventListener('mouseup', stopResize);
}

function resize(event) {
    if (!isResizing) return;
    var container = document.querySelector('.blo');
    if (!container) return;
    var newWidth = container.getBoundingClientRect().right - event.clientX;
    container.style.setProperty('--editor-width', newWidth + 'px');
}

function stopResize() {
    isResizing = false;
    document.body.style.cursor = '';
    document.body.style.userSelect = '';
    window.removeEventListener('mousemove', resize);
    window.removeEventListener('mouseup', stopResize);
}

// Протокол сохраняется в исходном виде. Разбираем только служебные строки
// в начале сообщения, включая старые записи без маркера статуса.
var CHAT_ECHO = /^<think>\d{2}:\d{2}:\d{2} (?:Обрабатываю запрос пользователя\. Вы:|Processing your request\. You:|Traitement de votre requête\. Vous :) ([\s\S]*)<\/think>\s*$/;
var CHAT_RESPONSE_HEADER = /^<think>\d{2}:\d{2}:\d{2} (?:Запрос успешно обработан|Request processed successfully|Requête traitée avec succès)<\/think>(?:\r?\n)?/;
var CHAT_RESPONSE_META = /^(?:Модель|Model|Modèle)[ \t]*:[^\r\n]*\r?\n(?:Время обработки запроса|Request processing time|Durée du traitement de la requête)[ \t]*:[^\r\n]*\r?\n(?:Потрачено токенов|Tokens spent|Jetons dépensés)[ \t]*:[^\r\n]*(?:\r?\n|$)/;
var CHAT_THINK = /^<think>([\s\S]*?)<\/think>/;

function renderChatMessage(raw) {
    var status = getAiWsStatus(raw);
    var text = stripAiStatus(raw).trim();
    var echo = CHAT_ECHO.exec(text);
    var header = CHAT_RESPONSE_HEADER.exec(text);
    var role = 'other';
    var metadata = '';
    var reasoning = '';

    if (echo) {
        role = 'user';
        text = echo[1];
    } else {
        if (status === 'processing') role = 'user';
        if (status === 'success' || (!status && header)) role = 'assistant';
        if (header) text = text.slice(header[0].length);
        var fields = role === 'assistant' && CHAT_RESPONSE_META.exec(text);
        if (fields) {
            metadata = fields[0].trim();
            text = text.slice(fields[0].length);
        }
        var think = CHAT_THINK.exec(text.trim());
        if (think) {
            reasoning = think[1];
            text = text.trim().slice(think[0].length);
        }
    }

    var messages = document.getElementById('messages');
    var atBottom = messages.scrollHeight - messages.scrollTop - messages.clientHeight < 120;
    var message = document.createElement('li');
    message.dataset.role = role;
    var body = document.createElement('div');
    if (role === 'assistant') {
        body.className = 'chat-reply';
        body.innerHTML = convertMarkdownToHTML(escapeHtml(text.trim()));
        body.querySelectorAll('a[href]').forEach(function(link) {
            if (!/^(?:https?:|mailto:)$/.test(link.protocol)) link.removeAttribute('href');
        });
    } else {
        body.className = role === 'user' ? 'chat-request' : 'chat-notice';
        body.textContent = text || reasoning;
        if (status === 'error' || status === 'limit') body.classList.add('is-error');
    }
    message.appendChild(body);

    if (role === 'assistant' && (metadata || reasoning)) {
        var details = document.createElement('details');
        details.className = 'chat-message-details';
        var summary = document.createElement('summary');
        summary.textContent = getUiString('responseDetails', 'Детали ответа');
        details.appendChild(summary);
        if (metadata) {
            var info = document.createElement('div');
            info.className = 'chat-detail-content';
            info.textContent = metadata;
            details.appendChild(info);
        }
        if (reasoning) {
            var thought = document.createElement('div');
            thought.className = 'chat-detail-content think';
            thought.textContent = reasoning;
            details.appendChild(thought);
        }
        message.appendChild(details);
    }

    messages.appendChild(message);
    initAccordionForMessages();
    if (atBottom) messages.scrollTop = messages.scrollHeight;
}

// === WebSocket рабочих режимов ===

function initWebSocket(renderExtra) {
    try {
        var wsProtocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
        var wsUrl = wsProtocol + '//' + window.location.host + '/ai/chat/ws/' + client_id + window.location.search;
        ws = new WebSocket(wsUrl);

        ws.onopen = function(event) {
            updateVoiceStatus(getVoiceStatusText('connectionEstablished'));
        };

        ws.onmessage = function(event) {
            if (renderExtra && renderExtra(event.data)) return;
            appendPersistedMessage(event.data);
            renderChatMessage(event.data);

            if (isTerminalAiMessage(event.data)) {
                setRequestLock(false);
                notEnter = false;
            }
        };

        ws.onerror = function(error) {
            updateVoiceStatus(getVoiceStatusText('wsError'));
            setRequestLock(false);
            notEnter = false;
        };

        ws.onclose = function(event) {
            if (isAiDisabledClose(event)) {
                showAiDisabledMessage(event);
            } else {
                updateVoiceStatus(getVoiceStatusText('connectionClosed'));
            }
            setRequestLock(false);
            notEnter = false;
        };
    } catch (error) {
        console.error('WebSocket init error:', error);
    }
}

// === Common: Enter key handler ===

document.addEventListener("keydown", function(event) {
    if (isDialoguePage && (event.target.tagName !== 'TEXTAREA' ||
        !event.target.form || event.target.form.id !== 'chatForm' || event.isComposing)) return;
    var checkbox = document.querySelector(".inp");
    if (event.key === "Enter" && (!checkbox || checkbox.checked) && !event.shiftKey && !notEnter) {
        sendMessage(event);
    }
});

// === Common: theme toggle (light/dark), persisted in localStorage('ai-theme') ===
// Атрибут data-theme на <html> выставляется инлайн-скриптом в <head> до отрисовки
// (без FOUC): сохранённый выбор, а если его нет — тема системы
// (prefers-color-scheme). Здесь только переключаем по клику и храним выбор.

var AI_THEME_KEY = 'ai-theme';

function currentTheme() {
    var t = document.documentElement.getAttribute('data-theme');
    return (t === 'dark') ? 'dark' : 'light';
}

function applyTheme(theme) {
    if (theme !== 'dark' && theme !== 'light') theme = 'light';
    document.documentElement.setAttribute('data-theme', theme);
    try { localStorage.setItem(AI_THEME_KEY, theme); } catch (e) {}
}

function initThemeToggle() {
    var btn = document.getElementById('themeToggleBtn');
    if (!btn) return;
    function updateTitle() {
        var label = getUiString('themeToggle', 'Сменить тему');
        btn.setAttribute('title', label);
        btn.setAttribute('aria-label', label);
    }
    btn.addEventListener('click', function() {
        applyTheme(currentTheme() === 'dark' ? 'light' : 'dark');
        updateTitle();
    });
    updateTitle();
    // Перелокализировать подсказку при смене языка интерфейса.
    var selectLang = document.getElementById('selectLang');
    if (selectLang) selectLang.addEventListener('change', updateTitle);
}

// === Кнопка «?» — инструкция пользователя (модалка) ===
// GET /ai/docs/?lang=… → {success, title, html, download_url, lang,
// translated, fingerprint} (ai/views.py chat_user_docs_view: глава
// «Инструкция для пользователя» из docs/DOCX.md, переводится на язык интерфейса
// en/fr; translated=false — переводчик не смог перевести хотя бы один блок,
// показываем плашку «показана русская версия»).
// HTML приходит уже отрендеренным и экранированным сервером (markdown → HTML
// из нашего docs/DOCX.md, пользовательский ввод в него не попадает). Закрытие —
// крестик, фон, Escape. Динамика: пока модалка открыта, поллинг каждые 10 с
// по fingerprint — правка файла видна без переоткрытия; смена языка
// интерфейса перезагружает док на выбранном языке.

function initUserDocs() {
    var btn = document.getElementById('userDocsBtn');
    var modal = document.getElementById('aiDocsModal');
    if (!btn || !modal) return;

    var titleEl = document.getElementById('aiDocsTitle');
    var bodyEl = document.getElementById('aiDocsBody');
    var chaptersEl = document.getElementById('aiDocsChapters');
    var downloadEl = document.getElementById('aiDocsDownload');
    var closeEl = document.getElementById('aiDocsClose');
    var pollTimer = null;
    var fingerprint = null;
    // Текущая вкладка модалки: сервер по умолчанию отдаёт «user». Список
    // вкладок приходит в ответе (chapters) — не хардкодим слаги на клиенте.
    var currentChapter = '';

    function localize() {
        var label = getUiString('userDocs', 'Инструкция пользователя');
        btn.setAttribute('title', label);
        btn.setAttribute('aria-label', label);
        if (closeEl) closeEl.setAttribute('aria-label', getUiString('docsClose', 'Закрыть'));
        if (downloadEl) downloadEl.textContent = '⇓ ' + getUiString('docsDownload', 'Скачать .md');
    }

    // Язык интерфейса — атрибут language текущей опции #selectLang
    // ("Russian"/"English"/"French"); сервер приводит его к ru/en/fr.
    function currentUiLang() {
        var selectLang = document.getElementById('selectLang');
        if (!selectLang || selectLang.selectedIndex < 0) return '';
        return selectLang.options[selectLang.selectedIndex].getAttribute('language') || '';
    }

    function docsUrl(lang, chapter) {
        var params = [];
        if (chapter) params.push('chapter=' + encodeURIComponent(chapter));
        if (lang) params.push('lang=' + encodeURIComponent(lang));
        return '/ai/docs/' + (params.length ? '?' + params.join('&') : '');
    }

    // Вкладки глав (одна глава → панель скрыта: не плодим пустую полосу).
    // Заголовки приходят с сервера уже локализованными/экранированными —
    // textContent, никакого innerHTML.
    function renderChapters(data) {
        if (!chaptersEl) return;
        var chapters = data.chapters || [];
        chaptersEl.innerHTML = '';
        if (chapters.length < 2) {
            chaptersEl.hidden = true;
            return;
        }
        chapters.forEach(function(chapter) {
            var tab = document.createElement('button');
            tab.type = 'button';
            tab.className = 'ai-docs-chapter-tab' + (chapter.slug === data.chapter ? ' active' : '');
            tab.setAttribute('role', 'tab');
            tab.setAttribute('aria-selected', chapter.slug === data.chapter ? 'true' : 'false');
            tab.dataset.chapter = chapter.slug;
            tab.textContent = chapter.title;
            tab.addEventListener('click', function() {
                if (currentChapter === chapter.slug) return;
                currentChapter = chapter.slug;
                fetchDocs();
            });
            chaptersEl.appendChild(tab);
        });
        chaptersEl.hidden = false;
    }

    function applyDocs(data) {
        currentChapter = data.chapter || currentChapter;
        titleEl.textContent = data.title || getUiString('userDocs', 'Инструкция пользователя');
        renderChapters(data);
        var scroll = bodyEl.scrollTop;
        bodyEl.innerHTML = data.html;
        // Честная плашка о сбое рантайм-перевода (на проде translate.google.com
        // недоступен без PROXY — все блоки остаются русскими): не-RU язык +
        // translated=false → предупреждение над содержимым. Только
        // createElement+textContent — контент модели/пользователя не рендерим сырым.
        if (data.translated === false && currentUiLang() !== 'Russian') {
            var notice = document.createElement('p');
            notice.className = 'ai-docs-trans-notice';
            notice.textContent = getUiString('docsTranslationFailed',
                'Перевод на этот язык временно недоступен — показана русская версия.');
            bodyEl.insertBefore(notice, bodyEl.firstChild);
        }
        bodyEl.scrollTop = scroll;
        if (downloadEl && data.download_url) downloadEl.setAttribute('href', data.download_url);
        fingerprint = data.fingerprint || null;
    }

    function fetchDocs() {
        bodyEl.textContent = getUiString('docsLoadError', 'Не удалось загрузить инструкцию') + '…';
        fetch(docsUrl(currentUiLang(), currentChapter), {credentials: 'same-origin'})
            .then(function(response) {
                if (!response.ok) throw new Error('HTTP ' + response.status);
                return response.json();
            })
            .then(function(data) {
                if (!data || !data.success || !data.html) throw new Error('bad payload');
                applyDocs(data);
            })
            .catch(function() {
                bodyEl.textContent = getUiString('docsLoadError', 'Не удалось загрузить инструкцию');
            });
    }

    function stopPolling() {
        if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
    }

    // Пока модалка открыта: раз в 10 с сверяем fingerprint главы; файл
    // изменился — заменяем тело (позиция прокрутки сохраняется). Ошибка
    // тика (сеть/сессия) просто пропускается — не пугаем пользователя.
    function startPolling() {
        stopPolling();
        pollTimer = setInterval(function() {
            fetch(docsUrl(currentUiLang(), currentChapter), {credentials: 'same-origin'})
                .then(function(response) {
                    if (!response.ok) throw new Error('HTTP ' + response.status);
                    return response.json();
                })
                .then(function(data) {
                    if (!data || !data.success || !data.html || !data.fingerprint) return;
                    var fp = data.fingerprint;
                    if (!fingerprint || fp[0] !== fingerprint[0] || fp[1] !== fingerprint[1]) {
                        applyDocs(data);
                    }
                })
                .catch(function() { /* пропускаем тик */ });
        }, 10000);
    }

    function open() {
        if (!modal.open) modal.showModal();
        fetchDocs();
        startPolling();
    }

    function close() {
        if (modal.open) modal.close();
        stopPolling();
    }

    btn.addEventListener('click', open);
    if (closeEl) closeEl.addEventListener('click', close);
    // Клик по backdrop (target === сам dialog) закрывает.
    modal.addEventListener('click', function(event) {
        if (event.target === modal) close();
    });
    // Нативный Escape/close всегда останавливает поллинг.
    modal.addEventListener('close', stopPolling);
    // Смена языка интерфейса: перелокализировать подсказки и перезагрузить
    // открытую модалку на выбранном языке.
    var selectLang = document.getElementById('selectLang');
    if (selectLang) selectLang.addEventListener('change', function() {
        localize();
        if (modal.open) fetchDocs();
    });
    localize();
}

document.addEventListener('DOMContentLoaded', initThemeToggle);
document.addEventListener('DOMContentLoaded', initUserDocs);
document.addEventListener('DOMContentLoaded', initAiTaskNodeId);
document.addEventListener('DOMContentLoaded', initTypeSwitcher);
document.addEventListener('DOMContentLoaded', initDialogueWorkspace);
document.addEventListener('DOMContentLoaded', initUiLayout);
document.addEventListener('DOMContentLoaded', initCommonPageActions);
document.addEventListener('DOMContentLoaded', initVoiceMenuDismiss);

// === Conversation persistence across reloads (until «Clear Context») ===
// Каждое пришедшее по WS сообщение диалога (эхо пользователя «Обрабатываю
// запрос пользователя. Вы: …» + ответ ИИ «Запрос успешно обработан…») сохраняется
// в localStorage и восстанавливается после перезагрузки страницы, чтобы переписка
// не пропадала, пока пользователь не нажмёт «Clear Context». Ключ привязан
// ТОЛЬКО к пользователю (client_id = dlsid_<DLSID>): чат, «Реши задачу» и
// «В чём ошибка» делят одну ленту, чтобы история не терялась при переходах.
// Служебные/транзитные сообщения («Контекст очищен», «Слишком много сообщений»,
// «Что-то пошло не так» и т.п.) не содержат маркеров диалога и не сохраняются.
var AI_MSGS_KEY_PREFIX = 'ai_msgs_';
var AI_MSGS_MAX_CHARS = 2000000; // ~2 МБ上限, чтобы не упереться в квоту localStorage

// Старые (до единой ленты) ключи были привязаны к pathname. При первом
// открытии любой из трёх страниц склеиваем их в общий ключ и удаляем.
var AI_MSGS_LEGACY_PATHS = ['/ai/chat', '/ai/solve-problem', '/ai/find-error'];

// [[DL]]-записи в том же массиве — DL-статусы кнопки «Тестирование» страницы
// «Реши задачу» (restore рендерит их через _appendDlMessage страничного скрипта).
var DL_MSG_MARKER = '[[DL]]';

// True во время реплея сохранённой переписки в restorePersistedMessages:
// без него реплей шёл бы через ws.onmessage → appendPersistedMessage и
// УДВАИВАЛ бы историю при каждой перезагрузке (на всех страницах).
var _restoringPersistedMessages = false;

function aiMessagesKey() {
    // Одна лента на пользователя для всех трёх клиентских страниц.
    return AI_MSGS_KEY_PREFIX + client_id;
}

function _legacyMessagesKey(path) {
    return AI_MSGS_KEY_PREFIX + client_id + ':' + path;
}

// Однократная миграция старых per-page переписок в общую ленту. Если общий
// ключ уже существует — старые только удаляем, чтобы не задвоить историю.
function _migrateLegacyMessages() {
    var sharedKey = aiMessagesKey();
    var hasShared = false;
    try {
        hasShared = localStorage.getItem(sharedKey) !== null;
    } catch (e) {
        return; // приватный режим / квота — миграция невозможна
    }
    var merged = [];
    for (var i = 0; i < AI_MSGS_LEGACY_PATHS.length; i++) {
        var key = _legacyMessagesKey(AI_MSGS_LEGACY_PATHS[i]);
        var raw = null;
        try { raw = localStorage.getItem(key); } catch (e) { raw = null; }
        if (!hasShared && raw) {
            try {
                var arr = JSON.parse(raw);
                if (Array.isArray(arr)) merged = merged.concat(arr);
            } catch (e) { /* битый старый ключ — пропускаем */ }
        }
        try { localStorage.removeItem(key); } catch (e) { /* ignore */ }
    }
    if (!hasShared && merged.length) {
        savePersistedMessages(merged);
    }
}

function loadPersistedMessages() {
    try {
        var raw = localStorage.getItem(aiMessagesKey());
        if (!raw) return [];
        var arr = JSON.parse(raw);
        return Array.isArray(arr) ? arr : [];
    } catch (e) { return []; }
}

function savePersistedMessages(arr) {
    try {
        // Не даём хранилищу разрастись сверх квоты: если превысили лимит —
        // отбрасываем самые старые сообщения, пока не уложимся.
        var s = JSON.stringify(arr);
        while (arr.length > 0 && s.length > AI_MSGS_MAX_CHARS) {
            arr.shift();
            s = JSON.stringify(arr);
        }
        localStorage.setItem(aiMessagesKey(), s);
    } catch (e) { /* квота / приватный режим — молча пропускаем */ }
}

// Сохраняем только настоящие реплики диалога: эхо пользователя и ответ ИИ.
// Транзитные/служебные сообщения этими маркерами не обладают. Отдельное
// исключение — [[DL]]-записи (статусы кнопки «Тестирование»).
function _isPersistableWsMessage(raw) {
    var s = String(raw || '');
    var status = getAiWsStatus(s);
    if (status) {
        // Диалоговые статусы («эхо запроса» и ответ ИИ); cleared/limit/error —
        // транзитные, не сохраняются.
        return status === 'processing' || status === 'success';
    }
    return s.indexOf('Обрабатываю запрос пользователя') !== -1
        || s.indexOf('Запрос успешно обработан') !== -1
        || s.lastIndexOf(DL_MSG_MARKER, 0) === 0;
}

function appendPersistedMessage(raw) {
    if (_restoringPersistedMessages) return;
    if (!_isPersistableWsMessage(raw)) return;
    var arr = loadPersistedMessages();
    arr.push(String(raw));
    savePersistedMessages(arr);
}

// === DL-статусы «Тестирование» («Реши задачу») ===
// Пишем [[DL]]<text>; последняя [[DL]]-запись заменяется НА МЕСТЕ —
// «DL: тестирование…» превращается в финальный вердикт без дублей
// (иском запись с конца независимо от позиции: пока DL тестировал,
// пользователь мог отправить новые реплики диалога).
// Вместе с вердиктом сохраняем и данные проваленного теста (если есть), чтобы
// блок «Входные данные / Выходные данные (эталон)» переживал перезагрузку.
// Формат обратной совместимости: без данных — обычный текст, с данными —
// JSON-конверт {"v":1,"text":"…","tests":[…]} после маркера.
function persistDlMessage(text, tests) {
    var payload = String(text || '');
    if (Array.isArray(tests) && tests.length) {
        try {
            payload = JSON.stringify({ v: 1, text: payload, tests: tests });
        } catch (e) { /* циклические/огромные данные — остаёмся на тексте */ }
    }
    var entry = DL_MSG_MARKER + payload;
    var arr = loadPersistedMessages();
    for (var i = arr.length - 1; i >= 0; i--) {
        if (String(arr[i]).lastIndexOf(DL_MSG_MARKER, 0) === 0) {
            arr[i] = entry;
            savePersistedMessages(arr);
            return;
        }
    }
    arr.push(entry);
    savePersistedMessages(arr);
}

// Текст [[DL]]-записи без маркера, или null (обычное сообщение диалога).
function parsePersistedDlMessage(raw) {
    var s = String(raw || '');
    return s.lastIndexOf(DL_MSG_MARKER, 0) === 0 ? s.slice(DL_MSG_MARKER.length) : null;
}

// Разобранная [[DL]]-запись: {text, tests}. Старые записи — просто текст,
// новые — JSON-конверт; битый JSON не должен терять вердикт.
function parsePersistedDlPayload(raw) {
    var text = parsePersistedDlMessage(raw);
    if (text === null) return null;
    var trimmed = text.replace(/^\s+/, '');
    if (trimmed.charAt(0) === '{') {
        try {
            var data = JSON.parse(trimmed);
            if (data && data.v === 1 && typeof data.text === 'string') {
                return {
                    text: data.text,
                    tests: Array.isArray(data.tests) ? data.tests : [],
                };
            }
        } catch (e) { /* старый/повреждённый конверт — читаем как текст */ }
    }
    return { text: text, tests: [] };
}

function clearPersistedMessages() {
    try { localStorage.removeItem(aiMessagesKey()); } catch (e) {}
}

// Воспроизводим сохранённую переписку при загрузке, прогоняя каждое сообщение
// через тот же onmessage-обработчик, что и при живом приёме — весь страничный
// рендер (accordion, think-блоки, markdown) переиспользуется без дублей логики.
// Вызывается из window.onload каждой страницы сразу после initWebSocket().
// [[DL]]-запись умеет рендерить только страница «Реши задачу»
// (_appendDlMessage из decide_task.js). В общей ленте такие записи попадают
// и на чат/«В чём ошибка» — там их пропускаем, иначе маркер виден текстом.
function _canRenderPersistedEntry(raw) {
    if (String(raw || '').lastIndexOf(DL_MSG_MARKER, 0) !== 0) return true;
    return typeof _appendDlMessage === 'function';
}

function restorePersistedMessages() {
    try {
        _migrateLegacyMessages();
        if (!ws || typeof ws.onmessage !== 'function') return;
        var arr = loadPersistedMessages();
        if (!arr.length) return;
        // Реплей идёт через ws.onmessage; глушим appendPersistedMessage,
        // иначе каждая перезагрузка удваивала бы сохранённую переписку.
        _restoringPersistedMessages = true;
        try {
            for (var i = 0; i < arr.length; i++) {
                if (!_canRenderPersistedEntry(arr[i])) continue;
                ws.onmessage({ data: arr[i] });
            }
        } finally {
            _restoringPersistedMessages = false;
        }
        var messages = document.getElementById('messages');
        if (messages) messages.scrollTo({ top: messages.scrollHeight, behavior: 'auto' });
    } catch (e) { console.error('restorePersistedMessages failed:', e); }
}

// === Common: clearContext (default — pages can override) ===

function clearContext() {
    if (!ws) return;
    if (ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ action: 'clear_context' }));
        clearPersistedMessages();
        var messages = document.getElementById('messages');
        messages.innerHTML = '';
        var clearMessage = document.createElement('li');
        clearMessage.innerHTML = '<div style="color: green;">' + escapeHtml(getUiString('contextCleared', 'Контекст очищен')) + '</div>';
        messages.appendChild(clearMessage);
        messages.scrollTo({ top: messages.scrollHeight, behavior: 'smooth' });
    } else {
        alert(getUiString('notConnectedShort', 'Соединение не установлено'));
    }
}

// === Общая локализация строк, которых страничные selectLang-апплеры не касаются ===
// (optgroup-лейблы селектора моделей, aria-метки, модалка справки, заглушка
// «нет моделей»). Языковой контекст тот же — #selectLang. Вызываем сразу
// (первый рендер) и на каждое изменение языка; регистрируется в
// initSelectionPersistence(), выполняющемся на всех трёх страницах.
function applySharedUiLanguageTexts() {
    var modelSelect = document.getElementById('select');
    if (modelSelect) {
        var groupLabels = {
            mine: getUiString('myModelsGroup', 'Мои модели'),
            shared: getUiString('sharedModelsGroup', 'Доступные мне'),
            public: getUiString('publicModelsGroup', 'Публичные')
        };
        Array.prototype.forEach.call(modelSelect.querySelectorAll('optgroup[data-ai-group]'), function (group) {
            var label = groupLabels[group.getAttribute('data-ai-group')];
            if (!label) return;
            group.label = label;
        });
        var noModelsOpt = modelSelect.querySelector('option[value=""]');
        if (noModelsOpt) noModelsOpt.textContent = getUiString('noModels', 'Сегодня нет доступных моделей');
    }
    var modelNameText = document.getElementById('model-select-popup-model-name-text');
    if (modelNameText) modelNameText.textContent = getUiString('modelName', 'Название модели');
    var themeBtn = document.getElementById('themeToggleBtn');
    if (themeBtn) {
        var themeLabel = getUiString('themeToggle', 'Сменить тему');
        themeBtn.setAttribute('aria-label', themeLabel);
        themeBtn.setAttribute('title', themeLabel);
    }
    var thinkBtn = document.getElementById('thinkToggleBtn');
    if (thinkBtn) updateThinkToggleLabel();
    // Верхняя панель: «Мои модели» и «Админ-Панель» (последняя рендерится
    // только при can_access_admin — здесь только текст для видимой ссылки).
    var myModelsBtn = document.getElementById('myModelsTopBtn');
    if (myModelsBtn) myModelsBtn.textContent = getUiString('myModels', 'Мои AI-модели');
    var adminPanelBtn = document.getElementById('adminPanelTopBtn');
    if (adminPanelBtn) adminPanelBtn.textContent = getUiString('adminPanel', 'Админ-Панель');
    var docsBtn = document.getElementById('userDocsBtn');
    if (docsBtn) {
        var docsLabel = getUiString('userDocs', 'Инструкция пользователя');
        docsBtn.setAttribute('aria-label', docsLabel);
        docsBtn.setAttribute('title', docsLabel);
    }
    var tourBtn = document.getElementById('aiDocsTourBtn');
    if (tourBtn) tourBtn.textContent = getUiString('docsTour', 'Подсказки');
    var docsDownload = document.getElementById('aiDocsDownload');
    if (docsDownload && docsDownload.lastChild) docsDownload.lastChild.textContent = ' ' + getUiString('docsDownload', 'Скачать .md');
    // Кнопка вложения — на всех трёх страницах; статус — из pendingFile.
    applyFileAttachLabels();
}

// === Common: language change handler (pages can extend via selectLang listener) ===
// Pages register their own additional selectLang change listeners for page-specific UI.

// === Common: model limits widget (remaining tokens/requests for the selected API model) ===
// Shows remaining tokens for Groq (rate-limit headers), ~N requests/day for OpenRouter
// (free API exposes no headers), and nothing for completely-free / Web_DeepSeek models.
var _modelLimitsTimer = null;
var OR_DAILY_LIMIT = 20;

function _currentLoc() {
    var selectLang = document.getElementById('selectLang');
    var langAttr = selectLang ? selectLang.options[selectLang.selectedIndex].getAttribute('language') : 'Russian';
    return localization[langAttr] || localization.Russian;
}

function updateModelLimitsWidget() {
    var modelSelect = document.getElementById('select');
    var widget = document.getElementById('modelLimitsWidget');
    if (!modelSelect || !widget) return;
    var selectedKey = modelSelect.value || '';
    var loc = _currentLoc();

    // Only API-keyed providers (Groq, OpenRouter) show a remaining counter.
    // Completely-free / Web_DeepSeek models are hidden.
    var isGroq = selectedKey.indexOf('Groq_') === 0;
    var isOpenRouter = selectedKey.indexOf('OR_') === 0;
    if (!isGroq && !isOpenRouter) {
        widget.style.display = 'none';
        if (_modelLimitsTimer) { clearInterval(_modelLimitsTimer); _modelLimitsTimer = null; }
        return;
    }

    widget.style.display = 'block';

    if (isOpenRouter) {
        // OpenRouter free API exposes no rate-limit headers; show the static daily cap.
        widget.innerHTML = '<span style="color:#7c3aed; font-weight:bold;">' +
            loc.groqRemaining + ': ~' + OR_DAILY_LIMIT + ' ' + loc.groqRequestsDaily +
            '</span>';
        return;
    }

    // Groq: fetch the rate-limit cache populated by the backend after each request.
    widget.textContent = loc.groqLoading;
    fetch('/ai/api/groq-limits/')
        .then(function(r) { return r.ok ? r.json() : Promise.reject(); })
        .then(function(data) {
            var info = (data.limits || {})[selectedKey];
            if (!info) { widget.textContent = loc.groqUnavailable; return; }
            var remT = info.remaining_tokens;
            var limT = info.limit_tokens;
            var remR = info.remaining_requests;
            var limR = info.limit_requests;
            var pct = limT > 0 ? Math.round((remT / limT) * 100) : 0;
            var color = pct > 50 ? '#4CAF50' : (pct > 20 ? '#FF9800' : '#F44336');
            widget.innerHTML = '<span style="color:' + color + '; font-weight:bold;">' +
                loc.groqRemaining + ': ' + remT + ' / ' + limT + ' ' + loc.groqTokens +
                ' (' + pct + '%)' +
                ' · ' + remR + ' / ' + limR + ' ' + loc.groqRequests +
                '</span>';
        })
        .catch(function() { widget.textContent = loc.groqUnavailable; });
}

function initModelLimitsWidget() {
    var modelSelect = document.getElementById('select');
    if (!modelSelect) return;
    modelSelect.addEventListener('change', function() {
        updateModelLimitsWidget();
        var selectedKey = this.value || '';
        if (selectedKey.indexOf('Groq_') === 0) {
            // Groq headers refresh after each request; poll to keep the counter live.
            if (!_modelLimitsTimer) _modelLimitsTimer = setInterval(updateModelLimitsWidget, 60000);
        } else {
            if (_modelLimitsTimer) { clearInterval(_modelLimitsTimer); _modelLimitsTimer = null; }
        }
    });
    updateModelLimitsWidget();
    if ((modelSelect.value || '').indexOf('Groq_') === 0) {
        if (!_modelLimitsTimer) _modelLimitsTimer = setInterval(updateModelLimitsWidget, 60000);
    }
}

// === Индикатор времени загрузки страницы (per-user, по центру внизу) ===
// Navigation Timing API: Level 2 (getEntriesByType('navigation')) с fallback на
// Level 1 (performance.timing) для старых Safari/Edge.
// ВАЖНО: loadEventEnd заполняется ТОЛЬКО после завершения события `load`, поэтому
// чтение отложено через setTimeout(0) — иначе во всех браузерах total = 0.
// Регистрация через addEventListener, а не window.onload=, т.к. chat_template.js:107
// перезаписывает window.onload присваиванием.
window.addEventListener('load', function () { setTimeout(updateLoadTimeFooter, 0); });

function _readNavTiming() {
    function pos(v) { return (typeof v === 'number' && isFinite(v) && v > 0) ? Math.round(v) : 0; }
    var total = 0;
    // Level 2: Navigation Timing entry (значения относительно timeOrigin)
    try {
        var entries = performance.getEntriesByType && performance.getEntriesByType('navigation');
        var nav = entries && entries.length ? entries[0] : null;
        if (nav) {
            var start = pos(nav.startTime); // для navigation-записи это 0
            total = Math.max(0, pos(nav.loadEventEnd) - start);
            // loadEventEnd может быть 0, если тайминг ещё не закрыт — берём domComplete.
            if (!total) {
                var end = pos(nav.domComplete) || pos(nav.domContentLoadedEventEnd) || pos(nav.responseEnd);
                total = end ? Math.max(0, end - start) : 0;
            }
        }
    } catch (e) {}
    // Level 1 fallback: performance.timing (абсолютные таймстампы от navigationStart)
    if (!total) {
        var t = (typeof performance !== 'undefined' && performance.timing) ? performance.timing : null;
        if (t) {
            var ns = pos(t.navigationStart);
            total = Math.max(0, pos(t.loadEventEnd) - ns);
            if (!total) {
                var end2 = pos(t.domComplete) || pos(t.domContentLoadedEventEnd) || pos(t.responseEnd);
                total = end2 ? Math.max(0, end2 - ns) : 0;
            }
        }
    }
    return { total: total };
}

function updateLoadTimeFooter() {
    try {
        var tm = _readNavTiming();
        var lang = 'Russian';
        try { if (typeof getAiState === 'function') lang = getAiState().lang || 'Russian'; } catch (e) {}
        var dict = (localization[lang]) || localization['Russian'] || {};
        var fmt = dict.loadTimeFooter || 'Загрузка: {total} с';
        var el = document.getElementById('load-time-footer');
        if (el) el.textContent = fmt.replace('{total}', (tm.total / 1000).toFixed(2));
    } catch (e) {}
}

window.addEventListener('keydown', function(event) {
    // Ищем обертку меню
    const menuWrapper = document.querySelector('.voice-menu-wrapper');
    
    // Проверяем, открыто ли меню (есть ли класс 'open')
    // Если меню нет или оно закрыто — выходим, хоткеи не работают
    if (!menuWrapper || !menuWrapper.classList.contains('open')) {
        return;
    }

    // Если меню открыто — перехватываем F2, F3, F4
    if (event.key === 'F2') {
        event.preventDefault(); // Отменяем стандартное действие браузера
        event.stopPropagation();
        document.getElementById('voiceInputBtn')?.click();
    } 
    else if (event.key === 'F3') {
        event.preventDefault();
        event.stopPropagation();
        document.getElementById('voiceOutputBtn')?.click();
    } 
    else if (event.key === 'F4') {
        event.preventDefault();
        event.stopPropagation();
        document.getElementById('speakThinkContent')?.click();
    }
});
