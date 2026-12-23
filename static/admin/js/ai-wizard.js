/**
 * ai-wizard.js — онбординг-тур (spotlight) для пользовательских страниц
 * и страниц админки. Vanilla ES6, без зависимостей и сборки.
 *
 * Решение «показывать ли тур» принимает сервер (ai/services/onboarding.py):
 * конфиг приходит в <script id="ai-wizard-config"> через json_script. При
 * show:false скрипт молчит — но делегированный слушатель кликов ставится
 * всегда, чтобы «Подсказки» (#aiDocsTourBtn) и [data-ai-wizard-restart]
 * могли показать тур повторно.
 *
 * Слои (.ai-wizard-blocker/.ai-wizard-spot/.ai-wizard-popover) вешаются на
 * document.body, стили — static/admin/css/ai-wizard.css.
 * Рендер только createElement + textContent (CLAUDE.md: никакого innerHTML
 * с данными). document.body.style.overflow не трогаем: страница продолжает
 * жить/скроллиться под туром, пятно едет за прокруткой.
 *
 * Экспорт: window.AIWizard = { start, stop, isActive }.
 * (window.onload НЕ используем — пользовательские страницы сами его выставляют.)
 *
 * v2: автостарт ждёт window.load; отметка «seen» — только по жесту
 * пользователя (автозакрытие цели флага не сжигает); подсветка — пересечение
 * цели с вьюпортом (без «сжатия до 60%»); общие шаги solve/find_error (common)
 * пропускаются, когда сервер сказал basics_seen; шаги чата common не имеют —
 * чат-тур всегда полный (строгий порядок — ранги); общий тур админки — три
 * ролевых scope'а (admin_pd/admin_staff/admin_super).
 *
 * v3: тур обязан идти СВЕРХУ ВНИЗ — порядок шагов движок сортирует по
 * вертикальной позиции цели (явный rank сильнее авторазмерки: хром админки);
 * цель, которую открыл хук (левое меню, меню «Процессы»), ДОЖИДАЕТСЯ
 * ограниченным ожиданием вместо мгновенного пропуска — переходы CSS
 * анимируются, и мгновенный замер пропускал ВСЕ шаги меню админки; повторные
 * замеры серии после первого кадра; у главных страниц админки — свои туры
 * (только контент страницы, хром расписывает главный экран).
 */
(function () {
    "use strict";

    // === Логирование ===
    function debug(source, scope, message) {
        var extra = Array.prototype.slice.call(arguments, 3);
        console.debug.apply(console, [`[${source}](${scope}) : ${message}`].concat(extra));
    }

    // === Константы раскладки ===
    var CONFIG_ID = "ai-wizard-config";
    var SPOT_PAD = 6;        // «подушка» вокруг подсвеченного элемента
    var POPOVER_GAP = 10;    // зазор между пятном и поповером
    var VIEW_MARGIN = 8;     // гарантированный отступ от краёв окна
    var ARROW_INSET = 20;    // ромб стрелки не прижимается к краям поповера
    var ARROW_SIZE = 12;
    var RECHECK_MS = 400;    // интервал пере-замера (живой DOM чата/меню)
    // Повторные замеры шага после первого кадра: открытие левого меню и меню
    // «Процессы» анимируется переходами, media-запросы по zoom применяются
    // асинхронно — первый замер может поймать цель ещё невидимой или за
    // кадром. Раскладка доезжает — пятно само появится.
    var REMEASURE_MS = 150;
    var REMEASURE_LATER = [REMEASURE_MS, RECHECK_MS, 750];
    var MISSED_TICKS = 3;    // тиков без видимой цели подряд — тур сдаётся
    var WAIT_TICK_MS = 120;  // шаг ожидания цели после хука (openNav и др.)
    var WAIT_MAX_TICKS = 14; // ≈1.7 с: дольше — цель не появится, шаг пропускаем
    var READY_DELAY_MS = 300;  // пауза ПОСЛЕ window.load перед автостартом
    var MAX_BOOT_WAIT_MS = 3000; // load не пришёл (завис ресурс) — стартуем без него
    // «Лист» — нижняя карточка на тесном экране; порог совпадает с breakpoint'ом
    // перестроения панелей чата (ai.css: stack ≤ 768), иначе в полосе 641–768
    // карточки валятся на вертикальный стек.
    var SHEET_MAX = 768;
    var SHEET_QUERY = "(max-width: 768px)";

    var POP_SHEET = "ai-wizard-popover--sheet";
    var POP_ENTER = "ai-wizard-popover--enter";
    var ARROW_BASE = "ai-wizard-arrow";
    var ARROW_OFF = "ai-wizard-arrow--hidden";
    // Класс стрелки — кромка ПОПОВЕРА, на которой ромб (к точке).
    var ARROW_EDGE = { bottom: "top", top: "bottom", right: "left", left: "right" };

    var BTN_BASE = "ai-wizard-btn";
    var BTN_PREV = BTN_BASE + " ai-wizard-btn-prev";
    var BTN_NEXT = BTN_BASE + " ai-wizard-btn-next";
    var BTN_DONE = BTN_BASE + " ai-wizard-btn-done";
    var BTN_SKIP = BTN_BASE + " ai-wizard-btn-skip";

    var LABEL_PREV = "Назад";
    var LABEL_NEXT = "Далее";
    var LABEL_DONE = "Готово";
    var LABEL_SKIP = "Скрыть";

    // === Локализация юзер-туров (правило триязычной клиентской части) ===
    // Только scope'ы chat/solve/find_error; админские туры остаются русскими.
    // Русские тексты живут в REGISTRY (источник истины), таблица несёт en/fr;
    // язык читается на старте тура из #selectLang (кука ai_state — фолбэк).
    var LABELS_TR = {
        ru: { prev: LABEL_PREV, next: LABEL_NEXT, done: LABEL_DONE, skip: LABEL_SKIP, progress: " из " },
        en: { prev: "Back", next: "Next", done: "Done", skip: "Hide", progress: " of " },
        fr: { prev: "Retour", next: "Suivant", done: "Prêt", skip: "Masquer", progress: " sur " }
    };

    var USER_STEP_TR = {
        en: {
            chat: {
                "#selectLang": { title: "Page language", text: "This changes the language of the interface: Russian, English, French." },
                "#model-select-button": { title: "Model selection", text: "These are different AI helper models. Click and pick who will answer you. The list is already ordered by quality — models that solve tasks more accurately and faster are on top. Not sure? Leave it as is: on “Solve the task” and “What’s the error?” the best model for the chosen language is picked automatically." },
                "#thinkToggleBtn": { title: "The Think button", text: "Visible only for Ollama models. Off — the model answers right away; on — you can first look at its reasoning (the “Thinking” block above the answer)." },
                "#selectType": { title: "Mode", text: "Modes: chat, “Solve the task”, “What's the error?”. Switch through the list." },
                "#themeToggleBtn": { title: "Light or dark", text: "Click — the page turns dark. Click again — light." },
                "#userDocsBtn": { title: "The “?” button", text: "This is the user guide. Click if anything is unclear. You can also show these tips again there." },
                "#voiceModeBtn": { title: "Voice mode", text: "Would you rather speak than type? Click it — you can speak by voice." },
                "#myModelsTopBtn": { title: "My models", text: "Here you can connect your own AI model: your key and address, so it appears in the model list. If you don’t need it, you can skip this." },
                "#adminPanelTopBtn": { title: "Admin panel", text: "The admin panel entry button. It is shown only if you have the rights: “Prompt developer” or higher." },
                "#messages": { title: "History", text: "History: everything you write and the model answers appears here." },
                "#messageText": { title: "Type your question here", text: "Just type your question into this field." },
                "#fileAttachBtn": { title: "File in chat", text: "Here you can attach a file or an image. Text files, PDF, DOCX and XLSX are available to any model: the server extracts the text and passes it to the model; the file itself is never stored. Images are allowed only for models with vision (they show a “Vision” badge on the “Model status” page). Don’t need it — skip." },
                '.buttons-block button[type="submit"]': { title: "The “Send” button", text: "When the question is written, click this button." },
                '#clearContextBtn': { title: "Erase everything", text: "This button clears the conversation and starts over." }
            },
            solve: {
                "#selectType": { title: "Where you are", text: "You are on the “Solve the task” page. Use this list to return to “Chat”." },
                "#selectLang": { title: "Page language", text: "This changes the interface language." },
                "#model-select-button": { title: "Model selection", text: "The list of model helpers that will solve the task. The best model for the chosen language is picked automatically." },
                "#selectProgLng": { title: "Programming language", text: "First choose the language of your code: C or Assembler." },
                "#selectTheme": { title: "Topic", text: "Pick a topic — it tells the model what the task is about." },
                "#selectPrompt": { title: "Preprompt", text: "A preprompt is a small hint for the model. The selected one is fine." }
            },
            find_error: {
                "#selectType": { title: "Where you are", text: "You are on the “What’s the error?” page. Use the list to return to “Chat” or “Solve the task”." },
                "#selectLang": { title: "Page language", text: "This changes the interface language." },
                "#model-select-button": { title: "Model selection", text: "Pick the model helper that will check your code. The numbers depend on the language and topic you choose below." },
                "#taskText": { title: "Task text", text: "Copy the task condition from dl.gsu.by here." },
                "#codeText": { title: "Code text", text: "And paste the whole program here." }
            },
            my_models: {
                "#selectLang": { title: "Page language", text: "This changes the language of the interface: Russian, English, French." },
                "#model-select-button": { title: "Model selection", text: "The common model list. Once you connect your own model, it will appear here in the “My models” group." },
                "#selectType": { title: "Modes", text: "From here you switch to “Chat”, “Solve the task” or “What's the error?”." },
                "#myModelsTopBtn": { title: "You are here", text: "This is the “My AI models” page. Here you connect your own models with your own key." },
                "#userDocsBtn": { title: "The “?” button", text: "The full user guide. You can also show these tips again there." },
                ".ai-um-intro": { title: "Why do this", text: "Your own model is useful if you have a provider key (OpenAI-compatible, Anthropic, Ollama, etc.). The model is visible only to you until you grant access yourself." },
                "#ai-um-form": { title: "Model form", text: "Title — how the model is named in the list. Provider — where it comes from. Model ID — its exact name at the provider." },
                "#ai-um-provider": { title: "Provider", text: "Choose where the model is registered. The API address will be filled in automatically; you can adjust it in the “Base URL” field if needed." },
                '#ai-um-form input[name="model_id"]': { title: "Model ID", text: "The exact model name at the provider — for example, gpt-4o-mini or llama3. If it is wrong, the model will not answer." },
                '#ai-um-form input[name="api_key"]': { title: "API key", text: "Your secret key from the provider. It is stored encrypted and never shown. When editing a model, leave the field empty to keep the key." },
                ".ai-um-row-checks": { title: "Model capabilities", text: "Tick “Vision” if the model accepts images (needed for images in chat) and “Think” if it can reason. “Public” makes the model visible to all users." },
                "#ai-um-save": { title: "Save", text: "Fill in the form and click. The model appears in the list below and in the model selector on all pages." },
                "#ai-um-table": { title: "My models", text: "All your models: “Edit” — change, “Delete” — remove, “Access” — grant it to a specific person." }
            }
        },
        fr: {
            chat: {
                "#selectLang": { title: "Langue de la page", text: "C’est ici que change la langue des textes : Russe, English, Français." },
                "#model-select-button": { title: "Choix du modèle", text: "Voici différents modèles-assistants. Clique et choisis celui qui te répondra. La liste est déjà triée par qualité — en haut, les modèles qui résolvent les tâches plus précisément et plus vite. Si tu ne sais pas, laisse tel quel : sur « Résoudre la tâche » et « Quelle est l’erreur ? », le meilleur modèle pour la langue choisie est sélectionné automatiquement." },
                "#thinkToggleBtn": { title: "Le bouton Think", text: "Visible seulement pour les modèles Ollama. Désactivé — le modèle répond tout de suite ; activé — tu peux d’abord voir son raisonnement (le bloc « Réflexions » au-dessus de la réponse)." },
                "#selectType": { title: "Mode", text: "Modes : chat, « Résoudre la tâche », « Quelle est l’erreur ? ». On change via la liste." },
                "#themeToggleBtn": { title: "Clair ou sombre", text: "Clique — la page devient sombre. Clique encore — claire à nouveau." },
                "#userDocsBtn": { title: "Le bouton « ? »", text: "C’est le guide utilisateur. Clique si quelque chose n’est pas clair. Tu peux aussi réafficher ces astuces ici." },
                "#voiceModeBtn": { title: "Mode vocal", text: "Tu préfères parler plutôt que taper ? Clique — tu peux parler avec la voix." },
                "#myModelsTopBtn": { title: "Mes modèles", text: "Ici, tu peux connecter ton propre modèle d’IA : ta clé et ton adresse, pour qu’il apparaisse dans la liste des modèles. Si tu n’en as pas besoin, tu peux ne pas l’ouvrir." },
                "#adminPanelTopBtn": { title: "Panneau admin", text: "Le bouton d’entrée du panneau admin. Il s’affiche seulement si tu as les droits : « Développeur de prompts » ou plus." },
                "#messages": { title: "Historique", text: "Historique : tout ce que tu écris et que le modèle répond s’affiche ici." },
                "#messageText": { title: "Tu écris ta question ici", text: "Écris simplement ta question dans ce champ." },
                "#fileAttachBtn": { title: "Fichier dans le chat", text: "Ici, tu peux joindre un fichier ou une image. Les fichiers texte, PDF, DOCX et XLSX sont disponibles pour tous les modèles : le serveur extrait le texte et le transmet au modèle ; le fichier lui-même n’est jamais conservé. Les images ne sont autorisées que pour les modèles dotés de la vision (ils ont un badge « Vision » sur la page « État des modèles »). Pas besoin — passe." },
                '.buttons-block button[type="submit"]': { title: "Le bouton « Envoyer »", text: "Quand la question est écrite, clique sur ce bouton." },
                '#clearContextBtn': { title: "Tout effacer", text: "Ce bouton efface la conversation et recommence." }
            },
            solve: {
                "#selectType": { title: "Où tu es", text: "Tu es sur la page « Résoudre la tâche ». Par cette liste, tu reviens au « Chat »." },
                "#selectLang": { title: "Langue de la page", text: "C’est ici que change la langue des textes." },
                "#model-select-button": { title: "Choix du modèle", text: "La liste des modèles-assistants qui résoudront la tâche. Le meilleur modèle pour la langue choisie est sélectionné automatiquement." },
                "#selectProgLng": { title: "Langage de programmation", text: "Choisis d’abord le langage de ton code : C ou Assembleur." },
                "#selectTheme": { title: "Thème", text: "Choisis un thème — il explique au modèle de quoi parle la tâche." },
                "#selectPrompt": { title: "Pré-promp", text: "Le pré-prompt est une petite indication pour le modèle. Celle déjà choisie suffit." }
            },
            find_error: {
                "#selectType": { title: "Où tu es", text: "Tu es sur la page « Quelle est l’erreur ? ». Par la liste, reviens au « Chat » ou à « Résoudre la tâche »." },
                "#selectLang": { title: "Langue de la page", text: "C’est ici que change la langue des textes." },
                "#model-select-button": { title: "Choix du modèle", text: "Choisis le modèle-assistant qui vérifiera ton code. Les chiffres dépendent de la langue et du thème choisis ci-dessous." },
                "#taskText": { title: "Texte de la tâche", text: "Colle ici l’énoncé de la tâche depuis dl.gsu.by." },
                "#codeText": { title: "Texte du code", text: "Et colle ici le programme en entier." }
            },
            my_models: {
                "#selectLang": { title: "Langue de la page", text: "C’est ici que change la langue des textes : Russe, English, Français." },
                "#model-select-button": { title: "Choix du modèle", text: "La liste commune des modèles. Après avoir connecté ton propre modèle, il apparaîtra ici dans le groupe « Mes modèles »." },
                "#selectType": { title: "Modes", text: "D’ici, tu passes au « Chat », à « Résoudre la tâche » ou à « Quelle est l’erreur ? »." },
                "#myModelsTopBtn": { title: "Tu es ici", text: "C’est la page « Mes modèles d’IA ». Ici, tu connectes tes propres modèles avec ta propre clé." },
                "#userDocsBtn": { title: "Le bouton « ? »", text: "Le guide utilisateur complet. Tu peux aussi y réafficher ces astuces." },
                ".ai-um-intro": { title: "À quoi ça sert", text: "Ton propre modèle est utile si tu as une clé de fournisseur (compatible OpenAI, Anthropic, Ollama, etc.). Le modèle n’est visible que par toi jusqu’à ce que tu donnes l’accès toi-même." },
                "#ai-um-form": { title: "Formulaire du modèle", text: "Titre — le nom du modèle dans la liste. Fournisseur — d’où il vient. ID du modèle — son nom exact chez le fournisseur." },
                "#ai-um-provider": { title: "Fournisseur", text: "Choisis où le modèle est enregistré. L’adresse de l’API se remplit toute seule ; tu peux la corriger dans le champ « Adresse de base »." },
                '#ai-um-form input[name="model_id"]': { title: "ID du modèle", text: "Le nom exact du modèle chez le fournisseur — par exemple gpt-4o-mini ou llama3. S’il est faux, le modèle ne répondra pas." },
                '#ai-um-form input[name="api_key"]': { title: "Clé API", text: "Ta clé secrète du fournisseur. Elle est stockée chiffrée et jamais affichée. Lors d’une modification, laisse le champ vide pour garder la clé." },
                ".ai-um-row-checks": { title: "Capacités du modèle", text: "Coche « Vision » si le modèle accepte des images (nécessaire pour les images dans le chat) et « Think » s’il sait raisonner. « Public » rend le modèle visible à tous." },
                "#ai-um-save": { title: "Enregistrer", text: "Remplis le formulaire puis clique. Le modèle apparaît dans la liste ci-dessous et dans le sélecteur de modèles de toutes les pages." },
                "#ai-um-table": { title: "Mes modèles", text: "Tous tes modèles : « Modifier » — changer, « Supprimer » — retirer, « Accès » — l’accorder à une personne précise." }
            }
        }
    };

    // Язык UI («Русский»/«English»/«Français»): текущий селект, иначе кука ai_state.
    function wizardUiLanguage() {
        var sel = document.getElementById("selectLang");
        if (sel && sel.value) return sel.value;
        try {
            var m = (document.cookie || "").match(/(?:^|;\s*)ai_state=([^;]*)/);
            if (m) {
                var state = JSON.parse(decodeURIComponent(m[1]));
                if (state && state.lang) return String(state.lang);
            }
        } catch (e) { /* нет куки или кривой JSON — дефолт (русский) */ }
        return "";
    }

    function uiSuffix(language) {
        var low = String(language || "").toLowerCase();
        if (low.indexOf("en") === 0) return "en";
        if (low.indexOf("fr") === 0) return "fr";
        return "ru";
    }

    // Локализация юзер-шагов по селектору цели (уникален в своём scope).
    function localizeUserSteps(scopeName, list) {
        var suffix = uiSuffix(wizardUiLanguage());
        var table = (USER_STEP_TR[suffix] || {})[scopeName];
        if (!table) return list;
        return list.map(function (st) {
            var tr = table[st.sel];
            if (!tr) return st;
            return Object.assign({}, st, { title: tr.title, text: tr.text });
        });
    }

    function currentLabels() {
        return LABELS_TR[cfg && cfg.lang ? cfg.lang : "ru"];
    }

    // === Реестр шагов (тексты — константы языка: правятся только здесь) ===
    // v3: маршрут строит движок — sortResolved ставит шаги сверху вниз по
    // позиции цели на экране. Списки ниже — полный НАБОР целей страницы,
    // а не маршрут. Явный rank (только у хрома админки) сильнее авторазмерки:
    // цели хрома скрыты на старте (меню «Процессы») или их вертикальная
    // позиция зависит от состояния левого меню.

    // Топ-бар («весь бар») и левое меню — хром главного экрана админки.
    // Порядок рангов = эталон пользователя: приветствие (внутри ФИО + права +
    // счётчик «Процессы») → открытые процессы → «Просмотр сайта» → поиск по
    // меню → левый бар; guest/выход — дополнительные шаги.
    var ADMIN_BAR = [
        { sel: "#aiProcessesToggle", title: "Приветствие", rank: 10, pos: "bottom", text: "Это приветствие. Внутри — твоё ФИО, бейдж уровня прав и счётчик «Процессы». Клик по имени открывает меню." },
        { sel: "#aiProcessesMenu", title: "Открытые процессы", rank: 11, pos: "left", onShow: "openProcesses", text: "Меню «Процессы»: свои запуски — что идёт сейчас и чем закончилось." },
        { sel: '#user-tools a[href="/ai/chat/"]', title: "Просмотр сайта", rank: 12, pos: "bottom", text: "Ссылка ведёт на пользовательскую часть: чат на /ai/chat/." },
        { sel: "#aiViewAsToggle", title: "Посмотреть как группа", rank: 13, pos: "bottom", text: "Кнопка суперадмина: выбираешь группу — и админка показывается РОВНО как её участник видит (ключи считаются по группе, супер-обход отключён). «Полная админка» в том же окне вернёт всё назад." },
        { sel: "#logout-form button", title: "Выход", rank: 14, pos: "bottom", text: "Выход из админки. Рядом смена пароля, если она доступна." },
        { sel: "#nav-filter", title: "Поиск по меню", rank: 20, pos: "right", onShow: "openNav", text: "Поиск: разделов много? Набери пару букв — останется нужное." },
        { sel: "#toggle-nav-sidebar", title: "Край страницы", rank: 21, pos: "right", text: "Тонкая кнопка у левого края: открывает и закрывает левый бар с разделами." },
        { sel: "#nav-sidebar", title: "Левый бар", rank: 22, pos: "right", onShow: "openNav", text: "Левый бар: все разделы. Дальше — по каждому." }
    ];

    // Разработчик промптов (есть у всех): документация, свой промпт, пакетное
    // решение, журнал, закреплённые.
    var ADMIN_PD_EXTRA = [
        { sel: '#nav-sidebar a[href="/ai/admin/docs/prompt-developer/"]', title: "Документация", text: "Инструкция для тебя как разработчика промптов.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href="/ai/admin/prompts/my/"]', title: "Мой промпт", text: "Здесь ты пишешь и меняешь свои промпты.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href="/ai/admin/arm/solve/"]', title: "Пакетное решение", text: "Проверка моделей сразу на всех задачах курса.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href="/ai/admin/ai/request_logs/"]', title: "Журнал запросов", text: "Видно твои запросы к моделям.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href="/ai/admin/pinned-runs/"]', title: "Закреплённые", text: "Закреплённые пакетные решения — быстрый доступ к прогонам.", pos: "right", optional: true, onShow: "openNav" }
    ];

    // Дополнительно staff-админам: настройки приложения, модели, обновления.
    var ADMIN_STAFF_EXTRA = [
        { sel: '#nav-sidebar a[href="/ai/admin/ai/aiappsettings/"]', title: "Настройка ИИ-приложения", text: "Главные настройки. Только для админов.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href="/ai/admin/arm/models/"]', title: "Состояние моделей", text: "Какие модели работают, а какие нет.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href="/ai/admin/updates/"]', title: "Обновления", text: "Что нового появилось в проекте.", pos: "right", onShow: "openNav" }
    ];

    // Дополнительно суперадминам: дефолтные промпты, тесты,
    // режим «посмотреть как другой», роль в шапке.
     var ADMIN_NAV_PAGES = [
        { sel: '#nav-sidebar a[href^="/ai/admin/ai/aiappsettings/"]', title: "Настройка ИИ-приложения", text: "Главные настройки: доступ к ИИ, сводка за сутки, последние прогоны. Свой тур — на самой странице.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href^="/ai/admin/pinned-runs/"]', title: "Закреплённые прогоны", text: "Закреплённые (★) завершённые прогоны — быстрый доступ.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href^="/ai/admin/tasks/"]', title: "Таски", text: "Доска задач: фронт работы и хотелки, поручение исполнителю, архив закрытых.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href^="/ai/admin/prompts/my/"]', title: "Мой промпт", text: "Твои промпты: список, поиск, кнопка «Добавить».", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href^="/ai/admin/prompt-defaults/"]', title: "Промпты по умолчанию", text: "Какие промпты подставляются автоматически по языку и теме.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href^="/ai/admin/docs/prompt-developer/"]', title: "Инструкция промпт-разработчика", text: "Как писать промпты — читать перед работой.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href^="/ai/admin/docs/developer/"]', title: "Документация разработчика", text: "Техническая документация проекта.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href^="/ai/admin/docs/superuser/"]', title: "Инструкция суперадмина", text: "Что меняет только суперадмин.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href^="/ai/admin/arm/solve/"]', title: "Пакетное решение", text: "Прогон моделей по всем задачам курса.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href^="/ai/admin/check-ai/batch/"]', title: "Пакетная проверка ИИ-генерации", text: "Пакетная проверка исходников на признаки использования ИИ через Pangram.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href^="/ai/admin/arm/models/"]', title: "Состояние моделей", text: "Какие модели доступны и почему нет.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href^="/ai/admin/ai/request_logs/"]', title: "Журнал запросов", text: "Все запросы к моделям: кто, что и чем закончилось.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href^="/ai/admin/test-console/"]', title: "Тестовая консоль", text: "Запуск тестов приложения и логи прошлых запусков.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href^="/ai/admin/test_data/"]', title: "Тестовые данные", text: "Генератор образцов: создаёт тестовые записи журнала и дневного отчёта — можно проверить, как выглядят страницы, не дожидаясь реальных запросов.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href^="/ai/admin/ai/tasksolution/"]', title: "Решённые задачи", text: "Кэш: задания, прошедшие тест в DL, достаются без модели.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href^="/ai/admin/updates/"]', title: "Обновления", text: "Что нового появилось в проекте.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href^="/ai/admin/ai/prompt/"]', title: "Промпты", text: "Таблица всех промптов; правка — по клику на название.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href^="/ai/admin/ai/tokens/"]', title: "Контроль токенов", text: "Сколько токенов потрачено: какие модели, кто, в каком режиме.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href^="/ai/admin/user-models/"]', title: "Мои AI-модели", text: "Свои модели: провайдер, ID модели, ключ. Видны только вам.", pos: "right", onShow: "openNav" },
        { sel: '#nav-sidebar a[href^="/ai/admin/dl-api-requests/"]', title: "Запросы по DL API", text: "Заявки на создание API к dl.gsu.by: актуальные и неактуальные.", pos: "right", onShow: "openNav" }
    ];


    var REGISTRY = {

        chat: [
            // Строгий порядок чата (ранг: явный rank сильнее геометрии):
            // язык → модель → think → режим → тема → «?» →
            // голосовой → «Мои модели» → «Админ-Панель» (по правам) →
            // история → ввод → отправить → очистить.
            // Шагов с common в чате НЕТ: basics_seen не режет чат — тур всегда
            // полный и строгий (ранги).
            { sel: "#selectLang", rank: 10, title: "Язык страницы", text: "Тут меняется язык надписей: Русский, English, Français. Сам текст вопросов и ответов — всегда на том языке, на котором ты пишешь.", pos: "bottom" },
            { sel: "#model-select-button", rank: 11, title: "Выбор модели", text: "Это разные помощники-модели: нажми и выбери, кто будет отвечать. Список уже разложен по качеству — сверху модели, которые решают задачи точнее и быстрее. Не знаешь, кого взять — оставь как есть: на страницах «Реши задачу» и «В чём ошибка» лучшая для выбранного языка модель подставляется сама.", pos: "bottom" },
            { sel: "#thinkToggleBtn", rank: 12, skipIfHidden: true, title: "Кнопка Think", text: "Видна только у моделей Ollama. Выключено — модель отвечает сразу; включено — сначала можно посмотреть её рассуждения (блок «Размышления» над ответом).", pos: "bottom" },
            { sel: "#selectType", rank: 14, title: "Режим", text: "Режимы: чат, «Реши задачу», «В чём ошибка». Через этот список переключаешься между страницами — всё твоё (модель, тема) запомнится.", pos: "bottom" },
            { sel: "#themeToggleBtn", rank: 15, title: "Светлое или тёмное", text: "Нажми — страница станет тёмной. Ещё раз — снова светлой. Как тебе удобнее читать.", pos: "bottom" },
            { sel: "#userDocsBtn", rank: 16, title: "Кнопка «?»", text: "Это полная инструкция — нажми, если что-то непонятно. Она есть на русском, английском и французском (язык как у страницы); если перевод не подгрузился — покажется русская версия. Там же можно снова показать эти подсказки.", pos: "bottom" },
            { sel: "#voiceModeBtn", rank: 17, title: "Голосовой ввод", text: "Хочешь говорить, а не печатать? Нажми — можно говорить голосом.", pos: "bottom" },
            { sel: "#myModelsTopBtn", rank: 18, title: "Мои модели", text: "Здесь можно подключить свою AI-модель: свой ключ и адрес — она появится в списке моделей. Не нужно — можно не открывать.", pos: "bottom" },
            { sel: "#adminPanelTopBtn", rank: 19, title: "Админ-Панель", text: "Кнопка входа в админ-панель. Видна, только если у тебя есть права: «Разработчик промптов» и выше.", pos: "bottom", roles: ["super", "staff", "prompt_dev"] },
            { sel: "#messages", rank: 20, title: "История", text: "История: всё, что ты пишешь и что отвечает модель, видно здесь.", pos: "center" },
            { sel: "#messageText", rank: 21, title: "Здесь пишешь вопрос", text: "Просто печатай свой вопрос в это поле.", pos: "top" },
            { sel: "#fileAttachBtn", rank: 22, title: "Файл в чате", text: "Сюда можно приложить файл или картинку. Текстовые файлы, PDF, DOCX и XLSX доступны любой модели: сервер извлекает текст и передаёт его модели, сам файл нигде не сохраняется. Картинки — только для моделей со зрением (у них в «Состоянии моделей» есть значок «Зрение»). Не нужно — пропусти.", pos: "top" },
            { sel: '.buttons-block button[type="submit"]', rank: 23, title: "Кнопка «Отправить»", text: "Написал вопрос — жми эту кнопку.", pos: "top" },
            { sel: '#clearContextBtn', rank: 24, title: "Стереть всё", text: "Эта кнопка стирает переписку и начинает сначала.", pos: "top" }
        ],

        // Эталон пользователя (v4): «Реши задачу — Язык программирования, тема,
        // промпт». Общие шаги (язык/модель/режим) добавляются сами, когда базу
        // ещё не показывали; всё остальное — только на чате.
        solve: [
            { sel: "#selectType", rank: 10, title: "Где ты", text: "Ты на странице «Реши задачу». Через этот список вернёшься в «Чат».", pos: "bottom", common: true },
            { sel: "#selectLang", rank: 11, title: "Язык страницы", text: "Тут меняется язык надписей.", pos: "bottom", common: true },
            { sel: "#model-select-button", rank: 12, title: "Выбор модели", text: "Список моделей — помощников, которые будут решать задачу. Выбери язык программирования ниже — лучшая модель для него подставится сама, а рядом с именами появятся цифры: % решённых задач и среднее время ответа по этому языку. Пока язык не выбран или статистики нет, цифр нет, а выбрана лучшая модель по всем языкам.", pos: "bottom", common: true },
            { sel: "#selectProgLng", rank: 13, title: "Язык программирования", text: "Выбери, на каком языке пишешь код: C или Ассемблер. От выбора зависит всё остальное: какие будут темы, промпты и цифры у моделей выше.", pos: "bottom" },
            { sel: "#selectTheme", rank: 14, title: "Тема", text: "Выбери тему — она объясняет модели, о чём задача. Выбрал тему — цифры у моделей пересчитаются под статистику именно этой темы.", pos: "top" },
            { sel: "#selectPrompt", rank: 15, title: "Промпт", text: "Промпт — маленькая подсказка для модели: как ей отвечать и оформлять код. Обычно подходит тот, что уже выбран.", pos: "top" }
        ],

        // Эталон пользователя (v4): «В чём ошибка — текст для задачи, текст для
        // кода». Селекты языка/темы/промпта объясняет тур «Реши задачу» —
        // здесь их не повторяем.
        find_error: [
            { sel: "#selectType", rank: 10, title: "Где ты", text: "Ты на странице «В чём ошибка». Через список вернёшься в «Чат» или в «Реши задачу».", pos: "bottom", common: true },
            { sel: "#selectLang", rank: 11, title: "Язык страницы", text: "Тут меняется язык надписи.", pos: "bottom", common: true },
            { sel: "#model-select-button", rank: 12, title: "Выбор модели", text: "Выбери помощника-модель, которая проверит код. Язык и тема ниже определяют цифры: % решённых задач и среднее время — по выбранному языку (и теме). Нет цифр — по такому выбору модель ещё не прогонялась; сам выбор модели при этом не меняется.", pos: "bottom", common: true },
            { sel: "#taskText", rank: 13, title: "Текст для задачи", text: "Вставь сюда условие задачи целиком — скопируй его со страницы dl.gsu.by, где задача написана.", pos: "top" },
            { sel: "#codeText", rank: 14, title: "Текст для кода", text: "А ниже вставь свою программу целиком — модель посмотрит её вместе с условием и скажет, где ошибка.", pos: "top" }
        ],

        // Клиентская страница «Мои AI-модели» (/ai/my-models/): шапка (как у
        // чата, поэтому шаги-«общие») → форма своей модели → список.
        // Порядок строгий (ранги), цели, скрытые правами/состоянием, выпадают.
        my_models: [
            { sel: "#selectLang", rank: 10, title: "Язык страницы", text: "Тут меняется язык надписей: Русский, English, Français.", pos: "bottom", common: true },
            { sel: "#model-select-button", rank: 11, title: "Выбор модели", text: "Общий список моделей. После подключения своей модели она появится здесь в группе «Мои модели».", pos: "bottom", common: true },
            { sel: "#selectType", rank: 12, title: "Режимы", text: "Отсюда переключаешься в «Чат», «Реши задачу» или «В чём ошибка».", pos: "bottom", common: true },
            { sel: "#myModelsTopBtn", rank: 13, title: "Ты здесь", text: "Это страница «Мои AI-модели». Здесь подключаются твои собственные модели с твоим ключом.", pos: "bottom" },
            { sel: "#userDocsBtn", rank: 14, title: "Кнопка «?»", text: "Полная инструкция пользователя. Там же можно снова показать эти подсказки.", pos: "bottom" },
            { sel: ".ai-um-intro", rank: 20, title: "Зачем это", text: "Своя модель нужна, если у тебя есть ключ провайдера (OpenAI-совместимого, Anthropic, Ollama и т. п.). Модель появится только у тебя — другие её не увидят, пока ты сам не откроешь доступ.", pos: "bottom" },
            { sel: "#ai-um-form", rank: 21, title: "Форма модели", text: "Название — как модель называть в списке. Провайдер — откуда она. ID модели — её точное имя у провайдера.", pos: "bottom" },
            { sel: "#ai-um-provider", rank: 22, title: "Провайдер", text: "Выбери, где зарегистрирована модель. От этого зависит адрес API, который подставится сам; при необходимости его можно поправить в поле «Базовый адрес».", pos: "bottom" },
            { sel: '#ai-um-form input[name="model_id"]', rank: 23, title: "ID модели", text: "Точное имя модели у провайдера — например, gpt-4o-mini или llama3. Если ошибиться, модель не ответит.", pos: "bottom" },
            { sel: '#ai-um-form input[name="api_key"]', rank: 24, title: "Ключ API", text: "Твой секретный ключ от провайдера. Он хранится зашифрованным и никому не показывается. При правке модели оставь поле пустым, чтобы не менять ключ.", pos: "bottom" },
            { sel: ".ai-um-row-checks", rank: 25, title: "Возможности модели", text: "Отметь «Зрение», если модель принимает изображения (это нужно для картинок в чате), и «Think», если она умеет рассуждать. «Публичная» — модель увидят все пользователи.", pos: "bottom" },
            { sel: "#ai-um-save", rank: 26, title: "Сохранить", text: "Заполнил — жми. Модель сразу появится в списке ниже и в селекторе моделей на всех страницах.", pos: "top" },
            { sel: "#ai-um-table", rank: 27, title: "Мои модели", text: "Здесь все твои модели: «Править» — изменить, «Удалить» — убрать, «Доступ» — выдать конкретному человеку.", pos: "top" }
        ],

        // Главный экран админки — свой scope на каждый уровень прав (флаг
        // независим), шаги ОДИНАКОВЫ: пункты меню, скрытые правами этого
        // уровня, отсутствуют в DOM и выпадают сами (v1-принцип: роль режется
        // DOM, без ветвлений). Сборка concat'ом, а не копия списка (DRY).
        admin_pd: ADMIN_BAR.concat(ADMIN_NAV_PAGES),

        admin_staff: ADMIN_BAR.concat(ADMIN_NAV_PAGES),

        admin_super: ADMIN_BAR.concat(ADMIN_NAV_PAGES),

        admin_arm_solve: [
            { sel: "#armCourseId", title: "Номер курса", text: "Это номер курса на dl.gsu.by. Он уже вписан — не меняй без нужды.", pos: "right" },
            { sel: "#armLoadTreeBtn", title: "Загрузить задачи", text: "Нажми — подтянутся задачи курса из dl.gsu.by.", pos: "right" },
            { sel: "#armTreeContainer", title: "Дерево задач", text: "Отметь задачи, на которых проверить модели.", pos: "right" },
            { sel: "#armTreeSelectAll", title: "Выбрать всё", text: "Отметит все задачи разом. Появляется после загрузки.", pos: "right" },
            { sel: "#armSelectAllModels", title: "Модели", text: "Отметь модели, которые будут решать. Ничего не отмечено — значит все.", pos: "bottom" },
            { sel: "#armLanguageSelect", title: "Язык", text: "Выбери язык: по нему раскрасится дерево (зелёный — решена, красный — были попытки, серый — не решалась) и строго по нему пойдёт прогон.", pos: "right" },
            { sel: "#armRefreshStatusesBtn", title: "Статусы из DL", text: "Загрузит посылки из dl.gsu.by по выбранному языку и обновит цвета задач.", pos: "right" },
            { sel: "#armExtensionInput", title: "Расширение", text: "Расширение файла определяется само, из выбранного языка.", pos: "right" },
            { sel: "#armTopicSelect", title: "Тема", text: "Станет доступной после выбора языка.", pos: "right" },
            { sel: "#armPromptSelect", title: "Промпт", text: "Обычно «По привязке» — подставится промпт по умолчанию. Можно выбрать свой.", pos: "right" },
            { sel: "#armSaveSolutions", title: "Кэш решений", text: "Если задача прошла тест в DL, её решение сохранится — потом достанется без вызова модели.", pos: "right" },
            { sel: "#armRecordStats", title: "Статистика", text: "Суперадмин может заносить результаты в базу — они попадут в селектор моделей чата.", pos: "right" },
            { sel: "#armRunName", title: "Название прогона", text: "Придумай короткое имя — так прогон потом легко найти в журнале.", pos: "right" },
            { sel: ".arm-warning", title: "Важно", text: "Пока идёт прогон, лучше не уходить со страницы — тестирование прервётся.", pos: "bottom" },
            { sel: "#armSolveSubmit", title: "Запустить", text: "Всё выбрал — жми эту кнопку. Прогон появится в «Процессах» в шапке.", pos: "top" },
            { sel: "#armSolveProcessesCard", title: "Процессы", text: "Здесь список запущенных прогонов. Оттуда он открывается в таблицу результатов.", pos: "top" }
        ],

        admin_model_status: [
            { sel: "#statusHealthWindowDate", title: "Окно проверки", text: "Модели проверяются раз в сутки в 04:00. Дата последнего окна — здесь.", pos: "bottom" },
            { sel: "#refreshModelsBtn", title: "Обновить сейчас", text: "Не хочешь ждать ночи — нажми, и модели проверятся сразу.", pos: "bottom" },
            { sel: "#refreshInProgressHint", title: "Идёт проверка", text: "Пока работает проверка, страница обновляется сама.", pos: "right" },
            { sel: "#modelStatusRowsBody", title: "Список моделей", text: "«Активна» — работает; «Неактивна» — надо разбираться. В таблице время, код и расшифровка.", pos: "top" },
            { sel: "#modelStatusRowsBody .cap-cell", title: "Возможности модели", text: "Зелёный — модель умеет и это уже реализовано в приложении. Зелёный зачёркнутый — модель умеет, но в приложении пока не реализовано. Серый зачёркнутый — модель не умеет.", pos: "left" }
        ],

        // === Туры главных страниц админки: только КОНТЕНТ страницы — бар и
        // меню расписывает главный экран, чтобы не повторяться. Сверху вниз
        // ставит движок; цель, которой нет в DOM, просто выпадает.

        // Журнал запросов (list + detail: resend-btn только там) + дневной
        // отчёт (путь /daily-report/ того же scope: на нём шаги журнала
        // выпадают сами — целей нет в DOM, и наоборот). Кнопок «Фильтровать»/
        // «Обновить таблицу» больше нет: любой фильтр применяется сам.
        admin_logs: [
            { sel: "#id_mode", title: "Режим запроса", text: "Выбираешь, какие записи показывать: Чат, «Реши задачу», «В чём ошибка» или пакетное решение. Выбрал — таблица обновится СРАЗУ сама, без кнопок. Верни «Все» — снова будут видны все записи.", pos: "bottom" },
            { sel: "#id_model", title: "Модель", text: "Ищи записи по модели: выбери её из списка — останутся только записи, где отвечала она. Работает сразу, как только выбрал.", pos: "bottom" },
            { sel: "#id_user", title: "ФИО", text: "Начни печатать фамилию (например, «Ива») — поиск найдёт человека по ФИО, ID или логину. Срабатывает само, через мгновение после набора: кнопки нажимать не нужно.", pos: "bottom" },
            { sel: "#id_date_from", title: "С какой даты", text: "Показать записи с этой даты включительно. Дата выбрана — таблица обновилась сама.", pos: "bottom" },
            { sel: "#id_date_to", title: "По какую дату", text: "И до какой даты (включая её). Можно заполнить только одну из двух границ — тогда период с одной стороны открыт.", pos: "bottom" },
            { sel: ".ai-logs-actions", title: "Кнопки под фильтрами", text: "«Дневной отчёт» — сводка за сегодня: кто из студентов сколько и о чём спрашивал. «Сбросить» — очистить все выбранные фильтры и показать журнал целиком.", pos: "bottom" },
            { sel: "table.ai-logs-table:not(.ai-batch-table)", title: "Таблица запросов", text: "Клик по строке раскроет подробный отчёт: что спрашивали, что ответила модель, к какой задаче это относится. Ничего не нашлось — чаще всего это фильтры, а не отсутствие записей: жми «Сбросить».", pos: "bottom" },
            { sel: "tr.ai-batch-row", title: "Пакетные решения в журнале", text: "Пакетные прогоны в журнале выглядят ровно так же, как на странице «Пакетное решение»: название прогона, курс, сколько задач решено и сколько нет, общее время. Клик по строке раскроет ответы моделей по каждой задаче.", pos: "bottom" },
            { sel: "#resend-btn", title: "Повторить", text: "Отправит модели тот же вопрос ещё раз — удобно сравнить свежий ответ со старым. Кнопка есть в раскрытом отчёте запроса.", pos: "bottom" },
            // Шаги дневного отчёта: live только на его странице — из тура
            // журнала выпадают (целей нет), как и шаги журнала на отчёте.
            { sel: "#daily-filter-student", title: "Поиск по ФИО", text: "Начни печатать фамилию — таблица сузится сама, через мгновение после набора. Никаких кнопок нажимать не нужно.", pos: "bottom" },
            { sel: "#daily-filter-group", title: "Фильтр «Группа»", text: "Выбери группу — в таблице останутся только её студенты. Список групп собирается из записей за сегодня, пустых групп в нём не будет. Выбор применяется сам, сразу.", pos: "bottom" },
            { sel: "#daily-filter-school", title: "Фильтр «Вуз/Школа»", text: "То же самое, но по вузу/школе. Можно включить оба фильтра сразу — например, одна группа одного вуза. Выбор применяется сам, сразу — кнопки нет.", pos: "bottom" },
            { sel: ".ai-daily-table", title: "Кто и сколько спрашивал", text: "Одна строка — один студент за сегодня: ФИО, группа и вуз/школа, когда спрашивал последний раз, последняя тема и промпт и сколько всего запросов. Клик по строке раскроет все его запросы за день, каждая запись — кликом ещё раз.", pos: "bottom" }
        ],

        admin_pinned_runs: [
            { sel: ".ai-pinned-table", title: "Закреплённые прогоны", text: "Клик по строке — результаты прогона откроются прямо здесь.", pos: "bottom" },
            { sel: ".ai-log-pin-btn", title: "Снять закрепление", text: "★ убирает прогон из закреплённых. Поставить ★ — в журнале запросов.", pos: "bottom" }
        ],

        admin_tasksolution: [
            { sel: "#ai-sol-table", title: "Решённые задачи", text: "Кто, какую задачу и какой моделью решил. Клик по строке (не по ссылке) — покажет сохранённый код.", pos: "bottom" }
        ],

        // Доска «Таски»: вкладки/создание/фильтры — общий хром; шаги, которых
        // нет в DOM (архив без фильтров, нет прав), движок пропускает сам.
        admin_tasks: [
            { sel: ".ai-task-tabs", title: "Доска тасков", text: "«Фронт работы» — важные задачи, «Хотелки» — пожелания, «Закрытые» — архив. У фронта и хотелок своя нумерация с №1: чем меньше номер, тем важнее.", pos: "bottom" },
            { sel: ".ai-tasks-create", title: "Новый таск", text: "Суперюзер создаёт таск: название обязательно, срок — сколько примерно займёт. Новый таск встаёт первым (№1), остальные сдвигаются вниз.", pos: "bottom" },
            { sel: ".ai-tasks-filter", title: "Фильтры", text: "«Кто взял» — таски конкретного разработчика; в архиве — тип таска, исполнитель и даты закрытия. Фильтр применяется сам, как только выбрал.", pos: "bottom" },
            { sel: ".ai-tasks-table", title: "Таблица тасков", text: "Каждая строка — таск: номер, название, описание, срок, кто взял и когда. Строки фронта и хотелок можно перетаскивать мышью — порядок сохранится.", pos: "bottom" },
            { sel: ".ai-task-btn-claim", title: "Взять", text: "Берёт свободный таск: он появится во «Моих тасках», а в строке — твоё ФИО и дата. Взять уже взятый таск нельзя.", pos: "left" },
            { sel: ".ai-task-btn-assign", title: "Поручено", text: "Только суперюзер: нажми «Поручено» и начни печатать фамилию/имя (в любом порядке) или ID — 12345 или id_12345. Выбери человека из найденных. Если его нет в группе «Разработчик», он будет добавлен автоматически, а после закрытия всех его тасков — исключён (членство, выданное вручную в «Группах доступа», не снимается).", pos: "left", roles: ["super"] },
            { sel: ".ai-task-btn-close", title: "Закрыть", text: "Таск уходит с доски в архив «Закрытые»: кто дал, кто выполнил, кто закрыл и даты. Закрывает суперюзер; если таск был кому-то поручен, закрытым запишется этот разработчик.", pos: "left" },
            { sel: ".ai-task-btn-reopen", title: "Вернуть", text: "Случайно закрытый таск суперюзер возвращает на доску — сразу тому же исполнителю.", pos: "left" }
        ],

        admin_aiappsettings: [
            { sel: "#id_is_enabled", title: "Главный выключатель", text: "Выкл — доступ к ИИ закрыт у всех сразу. Вкл — работать можно. Не забудь после изменения нажать «Сохранить» внизу формы.", pos: "right" },
            { sel: ".ai-daily-report-bar", title: "Сводка за сутки", text: "Сколько было запросов и решённых задач за последние сутки — на глаз видно, «живой» ли сервис.", pos: "right" },
            { sel: "table.ai-recent-logs-table:not(.ai-batch-table)", title: "Последние запросы", text: "Одна строка — один запрос: кто спрашивал, время отправки и получения, из какого режима, с какого языка/темы и промпта, какая модель и чем закончилось. Клик по строке раскроет полный запрос и ответ целиком.", pos: "bottom" },
            { sel: "table.ai-batch-table", title: "Пакетные решения", text: "Пакетные прогоны показаны ТАК ЖЕ, как в «Журнале запросов» и на странице «Пакетное решение»: название прогона, курс, решено/не решено, общее время. Клик по строке — результаты прогона (раскроются под ним).", pos: "bottom" },
            { sel: ".submit-row input[name=_save]", title: "Сохранить", text: "После изменения настроек не забудь нажать.", pos: "right" }
        ],

        admin_updates: [
            { sel: '.ai-updates-filter input[name="q"]', title: "Поиск", text: "Ищет по описанию и автору коммита. Печатай — список сузится сам, кнопки нет.", pos: "bottom" },
            { sel: '.ai-updates-filter select[name="author"]', title: "Автор", text: "Записи одного человека; применяется сразу, как только выбрал. Поправить имя автора — в справочнике AuthorAlias.", pos: "bottom" },
            { sel: '.ai-updates-filter input[name="date_from"]', title: "Период", text: "С какой даты показывать; применяется само, как только выбрал дату.", pos: "bottom" },
            { sel: "#content-main table", title: "История изменений", text: "Дата, автор, что сделано — новые сверху.", pos: "bottom" },
            { sel: 'a[href*="updatelog/"]', title: "Скрытые записи", text: "Коммиты, ещё не показанные пользователям в этом списке.", pos: "bottom" }
        ],

        admin_test_console: [
            { sel: "#tcRunSubmitBtn", title: "Запустить проверки", text: "Полный прогон тестов приложения; ход — полоса рядом.", pos: "right" },
            { sel: "#tcSimpleBanner", title: "Что происходит", text: "Короткий статус: что запущено и чем окончилось.", pos: "bottom" },
            { sel: "#tcSummary", title: "Итог", text: "Сколько тестов прошло и сколько упало.", pos: "top" },
            { sel: "#tcLog", title: "Лог прогона", text: "Полный вывод тестов.", pos: "top" },
            { sel: "#tcHistoryList", title: "История запусков", text: "Прошлые прогоны; клик — открыть их лог.", pos: "top" }
        ],

        admin_my_prompt: [
            { sel: "a.addlink", title: "Добавить промпт", text: "Откроется форма нового промпта: имя и текст на трёх языках, темы.", pos: "bottom" },
            { sel: '#changelist input[name="q"]', title: "Поиск", text: "Ищет по названию и тексту промпта.", pos: "bottom" },
            { sel: "#changelist-filter", title: "Фильтры", text: "Оставить только нужное: язык, тема, владелец.", pos: "bottom" },
            { sel: "#result_list", title: "Список промптов", text: "Твои промпты. Клик по названию — открыть и править.", pos: "top" }
        ],

        admin_prompt_defaults: [
            { sel: "#pdLanguage", title: "Язык", text: "Для какого языка программирования задаём привязку.", pos: "right" },
            { sel: "#pdTopic", title: "Тема", text: "Подтема курса; станет активной, когда выбран язык.", pos: "right" },
            { sel: "#pdMode", title: "Вид ARM", text: "Где подставлять: на «Реши задачу» или «В чём ошибка».", pos: "right" },
            { sel: "#pdPrompt", title: "Промпт", text: "Он подставится по умолчанию у всех пользователей.", pos: "right" },
            { sel: "#pdSaveBtn", title: "Сохранить", text: "Жми — привязка появится в списке ниже.", pos: "right" },
            { sel: "#content-main table", title: "Существующие привязки", text: "Всё, что задано: «Изменить» — поправить, «Удалить» — убрать.", pos: "top" }
        ],

        // Генератор тестовых записей журнала (только суперюзер): страница
        // одна-экранная — 4 шага.
        admin_test_data: [
            { sel: ".test-data-page h2", title: "Генератор тестовых записей", text: "Страница-помощник: она создаёт фальшивые записи в «Журнале запросов», чтобы было что смотреть и фильтровать. Настоящих запросов студентов она не трогает и ничего не ломает.", pos: "bottom" },
            { sel: ".help-test-data", title: "Что появится в журнале", text: "После нажатия кнопки в журнале появится случайная запись: случайный студент (или сам админ), случайный режим — чат, «Реши задачу» или «В чём ошибка» — и случайная модель. Нажимаешь кнопку несколько раз — записей станет несколько.", pos: "bottom" },
            { sel: "[data-emit-request] .button", title: "Кнопка «Emit Request»", text: "Одно нажатие = одна новая тестовая запись в журнале. Чтобы проверить фильтры журнала, наделай записей пять-десять и иди в «Журнал запросов» — они появятся там наверху.", pos: "bottom" },
            { sel: "#emit-status", title: "Статус", text: "Здесь коротко напишется, что запись создана (или что пошло не так). Тестовые записи выглядят в журнале как настоящие — если захочешь их убрать, удали в стоковом списке журнала (/ai/admin/ai/airequestlog/) или просто оставь: ничему не мешают.", pos: "bottom" }
        ],

        // Контроль токенов: сколько потрачено, какие модели, кто, в каком режиме.
        admin_tokens: [
            { sel: ".ai-tokens-filters", title: "Фильтры", text: "Период (с даты и по дату), режим, модель, кто и источник. Набери и нажми «Показать» — цифры пересчитаются за выбранный срез.", pos: "bottom" },
            { sel: ".ai-tokens-cards", title: "Итог", text: "Две сводки: по журналу запросов и по парам пакетного решения. Считается промпт + ответ. Это два разреза одного расхода, складывать их между собой не надо.", pos: "bottom" },
            { sel: ".ai-tokens-panel", title: "Разрезы", text: "Отдельно по моделям, пользователям, режимам и дням. У web-моделей (Web DeepSeek, Web Kimi) токены не считаются — они помечены «учёт недоступен».", pos: "top" }
        ],

        // Мои AI-модели: личная модель пользователя (провайдер + модель + ключ).
        admin_user_models: [
            { sel: ".ai-um-form", title: "Форма модели", text: "Название, провайдер, ID модели у провайдера, базовый адрес (для совместимых) и ключ. Модель должна работать без VPN — адрес провайдера должен быть доступен из сети университета.", pos: "bottom" },
            { sel: ".ai-um-form input[name=api_key]", title: "Ключ API", text: "Ключ хранится зашифрованным и в открытом виде нигде не показывается. Оставь поле пустым, чтобы не менять ключ.", pos: "bottom" },
            { sel: ".ai-um-table", title: "Список", text: "Твои модели. «Править» — изменить, «Удалить» — убрать. Другие пользователи их не видят.", pos: "top" }
        ],

        // Запросы по DL API: заявки пользователей на создание API к dl.gsu.by.
        admin_dl_api_requests: [
            { sel: ".ai-dlapi-tabs", title: "Две вкладки", text: "«Актуальные» — заявки, по которым API ещё не создан. «Неактуальные» — уже сделанные.", pos: "bottom" },
            { sel: ".ai-dlapi-table", title: "Заявки", text: "Описание, кто попросил и когда. Кнопка «API создано» переносит заявку в «Неактуальные» и запоминает, кто и когда сделал.", pos: "top" }
        ],

        // Перенос БД: установка/обновление локальной базы из дампа.
        // Шаги «Файлы в папке» и «Результат» выпадают на пустой странице
        // сами — их целей нет в DOM, движок их пропускает.
        admin_db_transfer: [
            { sel: "#id_path", title: "Имя файла дампа", text: "Впиши только имя файла, который лежит в папке db_import: например backup.sql. Полный путь вставлять не нужно — файл должен быть в этой папке. Подходят .sql и .sql.gz.", pos: "right" },
            { sel: "#db-transfer-files", title: "Файлы в папке", text: "Дампы, которые уже лежат в db_import. Нажми на имя — поле выше заполнится само, чтобы не набирать руками.", pos: "top" },
            { sel: "#id_delete_old", title: "Старую базу можно оставить", text: "Без галочки прежняя база остаётся под именем dl_ai_old_<дата> — её можно вернуть. Галочка удаляет её сразу, освобождая место.", pos: "right" },
            { sel: ".submit-row input[type=submit]", title: "Установить БД", text: "Кнопка создаёт временную базу, заливает в неё дамп и только после проверки таблиц переключает базы. Рабочая база не пропадает даром.", pos: "top" },
            { sel: "#db-transfer-result", title: "Результат", text: "Шаги установки: что сделано и где ошибка, если она была. Блок появляется после нажатия кнопки.", pos: "top" }
        ],

        admin_check_ai: [
            { sel: ".check-ai-tabs", title: "Выбор режима", text: "«Одиночная» проверяет одно решение. «Пакетная» ставит несколько программ в очередь. «Протокол» показывает историю обоих видов проверок.", pos: "bottom" },
            { sel: "#check-ai-form #id_name", title: "Название проверки", text: "Укажи название, чтобы найти одиночную проверку в протоколе. Поле можно оставить пустым.", pos: "bottom" },
            { sel: "#id_text", title: "Текст решения", text: "Вставь код сюда и оставь поле файла пустым. Высоту окна можно изменить за нижний угол. Браузер запомнит её для твоей учётной записи.", pos: "bottom" },
            { sel: "#id_file", title: "Файл решения", text: "Если решение сохранено в файле, выбери его здесь и оставь поле текста пустым. Поддерживаются текстовые файлы и исходники до 1 МиБ.", pos: "bottom" },
            { sel: "#check-ai-submit", title: "Отправка на проверку", text: "Кнопка отправляет выбранный текст или файл в Pangram. Результат появится ниже формы.", pos: "top" },
            { sel: "#check-ai-result", title: "Как читать результат", text: "Pangram оценивает доли текста, написанного ИИ, с помощью ИИ и человеком. Для коротких фрагментов вывод об авторстве ненадёжен. Проценты можно раскрыть вручную.", pos: "top" }
        ],

        admin_check_ai_batch: [
            { sel: ".check-ai-tabs", title: "Разделы проверки", text: "Здесь можно поставить исходники в очередь или открыть прошлый пакет. Все пакеты доступны во вкладке «Протокол».", pos: "bottom" },
            { sel: "#check-ai-new-batch", title: "Новая пакетная проверка", text: "Нажми, чтобы открыть форму для нового пакета.", pos: "bottom" },
            { sel: "#check-ai-batch-form #id_name", title: "Название проверки", text: "Дай проверке название, чтобы найти её в истории. Если оставить поле пустым, пакет будет виден по номеру.", pos: "bottom" },
            { sel: "#check-ai-folders", title: "Добавить папку", text: "Выбери папку с решениями. Подпапки сохранятся в результатах. Чтобы добавить ещё одну папку, повтори выбор.", pos: "bottom" },
            { sel: "#check-ai-archive", title: "Добавить архив", text: "Вместо папки можно выбрать готовый архив RAR, ZIP или 7z — DL.AI распакует его сам и проверит каждый исходник внутри.", pos: "bottom" },
            { sel: "#check-ai-selection", title: "Проверка выбранных файлов", text: "Сверь число выбранных и пропущенных файлов. Сюда попадают поддерживаемые исходники. Кнопка «Очистить выбор» сбрасывает список перед отправкой.", pos: "top" },
            { sel: "#check-ai-batch-form [type=submit]", title: "Очередь проверок", text: "Кнопка ставит исходники в очередь Pangram. Файлы проверяются по одному, а очередь продолжит работать после закрытия страницы.", pos: "top" },
            { sel: "#check-ai-batch-results [role=status]", title: "Ход проверки", text: "Счётчик показывает, сколько файлов уже обработано. Он обновляется сам по мере поступления результатов.", pos: "bottom" },
            { sel: "#check-ai-batch-results .check-ai-result-tree details.arm-tree-folder > summary", title: "Папки и программы", text: "Раскрой папку или подпапку, чтобы увидеть оценки и время проверки отдельных программ. Папка показывает среднюю долю ИИ и среднюю длительность проверки файлов внутри неё.", pos: "bottom" },
            { sel: "#check-ai-recent-batches h2", title: "Последние проверки", text: "Открой пакет по названию или номеру, чтобы увидеть прогресс, средние оценки по папкам и результаты отдельных программ.", pos: "top" }
        ],

        admin_check_ai_protocol: [
            { sel: ".check-ai-tabs", title: "История проверок", text: "Здесь видны доступные тебе одиночные и пакетные проверки, включая старые пакеты и те, что ещё в очереди.", pos: "bottom" },
            { sel: "#check-ai-protocol thead", title: "Что записано в протоколе", text: "Одна строка — одна проверка. Здесь указаны название, кто её запустил, московское время запуска и результат.", pos: "bottom" },
            { sel: "#check-ai-protocol button[data-programs-url]", title: "Развернуть пакет", text: "Кнопка открывает дерево папок прямо в протоколе. Раскрывай папки по одной, чтобы увидеть оценки и время проверки каждой программы.", pos: "bottom" },
            { sel: "#check-ai-protocol tbody td:nth-child(4)", title: "Как читать итог", text: "Итог показывает процент ИИ и число файлов. У пакета процент считается по успешно проверенным программам после завершения проверки.", pos: "bottom" },
            { sel: "#check-ai-protocol .paginator", title: "Другие записи", text: "Перейди на следующую страницу, чтобы увидеть более ранние проверки.", pos: "top" }
        ],

        admin_check_ai_suspicious: [
            { sel: "#check-ai-protocol thead", title: "Подозрительные программы", text: "Сюда попадают красные результаты с долей участия ИИ от 60%. Раскрой пакет и нужную папку, чтобы увидеть программы.", pos: "bottom" },
            { sel: "#check-ai-protocol tbody", title: "Просмотр исходника", text: "Если исходник сохранён, название программы открывает страницу с её кодом.", pos: "top" }
        ]
    };

    // === Состояние тура ===
    var active = false;
    var cfg = null;            // конфиг активации (scope/role/mark_url)
    var steps = [];            // шаги, прошедшие фильтр роли и наличия
    var index = -1;
    var checkAiTour = null;
    var CHECK_AI_TOUR_KEY = "ai_wizard:check_ai_continuation";

    var blocker = null;
    var spot = null;
    var popover = null;
    var arrow = null;
    var parts = {};            // title/text/progress + кнопки

    var pollTimer = null;      // setInterval(RECHECK_MS)
    var bootTimer = null;      // отложенный автостарт после boot()
    var bootCancelled = false; // ручной запуск отменяет отложенный автостарт
    var marked = false;        // отметку «seen» шлём один раз за активацию
    var interacted = false;    // был ли в этом туре жест пользователя
    var missedTicks = 0;       // тиков подряд без видимой цели текущего шага
    var pendingWait = false;   // show() ждёт появления цели после хука
    var runSeq = 0;            // номер активации: rAF с прошлого тура отбрасываем

    // Восстановление хуками изменённого состояния админ-хрома.
    var navOpenedByTour = false;   // тур открыл закрытую левую навигацию
    var procOpenedByTour = false;  // тур открыл меню «Процессы»

    // === Мелкие хелперы ===

    function querySel(sel) {
        try {
            return document.querySelector(sel);
        } catch (e) {
            return null; // некорректный селектор шага — шаг пропустится
        }
    }

    // «Видим» = есть layout-размер (offset* или rect). display:none/hidden -> нет.
    function isVisible(el) {
        if (!el) return false;
        var r = el.getBoundingClientRect();
        return Boolean(el.offsetWidth || el.offsetHeight || el.getClientRects().length) &&
            (r.width > 0 || r.height > 0);
    }

    function clampNum(v, lo, hi) {
        return Math.max(lo, Math.min(v, hi));
    }

    function getCsrfToken() {
        // Прод переименовывает куки-префиксы Django (CSRF_COOKIE_NAME=
        // ai_csrftoken, DEPLOY.md): точное имя «csrftoken» там не встречается,
        // и отметка «seen» уходила БЕЗ токена → 403 → флаг «просмотрено»
        // никогда не записывался. Читаем и штатное, и переименованное имя.
        var cookies = document.cookie.split(";");
        for (var i = 0; i < cookies.length; i++) {
            var parts_ = cookies[i].trim().split("=");
            var name = parts_[0].toLowerCase();
            if (name === "csrftoken" || name.slice(-"csrftoken".length) === "csrftoken") {
                return parts_.slice(1).join("=");
            }
        }
        // CSRF_COOKIE_HTTPONLY=True (настройка по умолчанию в проекте): куку
        // JS не видит, токен получался пустым и отметка падала с 403. Берем
        // токен из формы — {% csrf_token %} есть на каждой странице админки.
        var input = document.querySelector('input[name="csrfmiddlewaretoken"]');
        if (input && input.value) return input.value;
        var meta = document.querySelector('meta[name="csrf-token"]');
        return meta ? (meta.getAttribute("content") || "") : "";
    }

    // === Слои тура ===

    function ensureLayers() {
        if (blocker) return;

        blocker = document.createElement("div");
        blocker.className = "ai-wizard-blocker";
        // Приёмник кликов: ткнуть мимо поповера в туре ничего не делает,
        // закрывается тур только Скрыть/Готово/Escape. Mousedown тоже глушим:
        // страницы вешают на него свои реакции (напр. ai_processes.js закрывает
        // меню «Процессы»), которые тур не должен дёргать. Скролл намеренно НЕ
        // блокируем — страница продолжает листаться под туром, пятно следует.
        blocker.addEventListener("mousedown", function (event) {
            event.preventDefault();
            event.stopPropagation();
        });
        blocker.addEventListener("click", function (event) {
            event.preventDefault();
            event.stopPropagation();
        });

        spot = document.createElement("div");
        spot.className = "ai-wizard-spot";
        spot.setAttribute("aria-hidden", "true");
        spot.style.display = "none";

        popover = document.createElement("div");
        popover.className = "ai-wizard-popover";
        popover.setAttribute("role", "dialog");
        popover.setAttribute("aria-label", "Онбординг-подсказка");
        popover.setAttribute("tabindex", "-1");

        parts.title = document.createElement("h3");
        parts.title.className = "ai-wizard-step-title";
        parts.text = document.createElement("p");
        parts.text.className = "ai-wizard-step-text";
        parts.progress = document.createElement("div");
        parts.progress.className = "ai-wizard-progress";

        var footer = document.createElement("div");
        footer.className = "ai-wizard-footer";

        parts.btnSkip = document.createElement("button");
        parts.btnSkip.type = "button";
        parts.btnSkip.className = BTN_SKIP;
        parts.btnSkip.textContent = currentLabels().skip;
        // Кнопка "Скрыть"
        parts.btnSkip.addEventListener("click", function () {
          stop({ mark: true, disableWizard: !checkAiTour });
        });

        parts.btnPrev = document.createElement("button");
        parts.btnPrev.type = "button";
        parts.btnPrev.className = BTN_PREV;
        parts.btnPrev.textContent = currentLabels().prev;
        parts.btnPrev.addEventListener("click", function () {
            prev();
        });

        parts.btnNext = document.createElement("button");
        parts.btnNext.type = "button";
        parts.btnNext.className = BTN_NEXT;
        parts.btnNext.textContent = LABEL_NEXT;
        parts.btnNext.addEventListener("click", function () {
            next();
        });

        arrow = document.createElement("div");
        arrow.className = ARROW_BASE + " " + ARROW_OFF;

        footer.appendChild(parts.btnSkip);
        footer.appendChild(parts.btnPrev);
        footer.appendChild(parts.btnNext);
        popover.appendChild(parts.title);
        popover.appendChild(parts.text);
        popover.appendChild(parts.progress);
        popover.appendChild(footer);
        popover.appendChild(arrow);

        document.body.appendChild(blocker);
        document.body.appendChild(spot);
        document.body.appendChild(popover);
    }

    function removeLayers() {
        if (blocker && blocker.parentNode) blocker.parentNode.removeChild(blocker);
        if (spot && spot.parentNode) spot.parentNode.removeChild(spot);
        if (popover && popover.parentNode) popover.parentNode.removeChild(popover);
        blocker = null;
        spot = null;
        popover = null;
        arrow = null;
        parts = {};
    }

    // === Шаги ===

    // Порядок шагов: маршрут строится движком, «сверху вниз» — требование.
    // Явный rank сильнее (хром админки: цели скрыты на старте или их позиция
    // зависит от состояния левого меню). Остальные — по вертикальной позиции
    // цели (гранула 8 px: соседи одной строки идут слева направо). Немеряемые
    // цели (display:none без rank) — в конец, в порядке реестра; Array.sort
    // стабилен (ES2019), при равных ключах реестр и есть тай-брейкер.
    var ORDER_UNMEASURED = 1e9;

    function stepOrderKey(step) {
        if (typeof step.rank === "number") return { tier: 0, rank: step.rank };
        var el = querySel(step.sel);
        if (!el) return { tier: 1, y: ORDER_UNMEASURED, x: 0 };
        var r = el.getBoundingClientRect();
        if (!r.width && !r.height && !r.left && !r.top) {
            return { tier: 1, y: ORDER_UNMEASURED, x: 0 };
        }
        return { tier: 1, y: Math.round(r.top / 8), x: r.left };
    }

    function sortResolved(out) {
        return out.slice().sort(function (a, b) {
            var ka = stepOrderKey(a);
            var kb = stepOrderKey(b);
            if (ka.tier !== kb.tier) return ka.tier - kb.tier;
            if (ka.tier === 0) return ka.rank - kb.rank;
            if (ka.y !== kb.y) return ka.y - kb.y;
            return ka.x - kb.x;
        });
    }

    // Фильтр реестра: (а) роль — шаг с roles[] участвует, только если список
    // пуст или содержит cfg.role (на пользовательских страницах role="",
    // поэтому участвуют только шаги без roles); (б) «общие» шаги (common:
    // язык/модель/переключатель solve/find_error) отбрасываются, когда сервер
    // отдал basics_seen — общая часть уже показана на другой странице, тур
    // должен ДОПОЛНЯТЬ прошлые, а не повторяться (в чате common нет — тур
    // чата всегда полный); (в) наличие цели: элемент
    // есть и виден. Для шагов с onShow видимость пока не требуем — хук сам
    // покажет цель (напр. #aiProcessesMenu скрыт до openProcesses), а ожидание
    // появления берёт на себя waitAndShow в show().
    function resolveSteps(scope, role, basicsSeen) {
        var list = REGISTRY[scope];
        var out = [];
        if (!list || !list.length) return out;
        for (var i = 0; i < list.length; i++) {
            var s = list[i];
            if (basicsSeen && s.common) continue;
            if (s.roles && s.roles.length) {
                if (s.roles.indexOf(role) === -1) continue;
            }
            if (s.onShow) {
                if (!querySel(s.sel)) continue;
            } else {
                if (!isVisible(querySel(s.sel))) continue;
            }
            out.push(s);
        }
        return sortResolved(out);
    }

    function runHook(name) {
        var hook = HOOKS[name];
        if (!hook) return;
        try {
            hook();
        } catch (e) {
            // Хук упал (нет нужного админ-хрома) — шаг просто идёт дальше.
        }
    }

    function scrollToTarget(step) {
        // Скроллим ОБЕ оси: #selectPrompt и соседние селекты могут лежать в
        // горизонтально скроллируемой панели — с одной вертикалью цель
        // оставалась бы за обрезом и пятно не появилось бы.
        var el = querySel(step.sel);
        if (!el) return;
        try {
            el.scrollIntoView({ block: "center", inline: "center", behavior: "instant" });
        } catch (e) {
            try {
                el.scrollIntoView();
            } catch (e2) { /* без скролла — пятно всё равно рисуется */ }
        }
    }

    // Цель текущего шага реально во вьюпорте (пересечение непусто)?
    function targetInViewport(step) {
        var el = querySel(step.sel);
        if (!el || !isVisible(el)) return false;
        var root = document.documentElement;
        return Boolean(rectInViewport(
            el.getBoundingClientRect(),
            root ? root.clientWidth : window.innerWidth,
            root ? root.clientHeight : window.innerHeight,
        ));
    }

    // Хук (openNav/openProcesses) запускает CSS-переходы: «открыл и замерил»
    // нельзя — ширина левого меню в первый кадр ещё 0, и мгновенный пропуск
    // шага уронил ВСЕ шаги меню админки («в админке кучу всего» без зоны).
    // Ждём появления цели ограниченно: раскладка доедет — показываем.
    function waitAndShow(step, seqAtCall, n) {
        if (!active || runSeq !== seqAtCall) return;
        var el = querySel(step.sel);
        if (el && isVisible(el)) {
            pendingWait = false;
            scrollToTarget(step);
            requestAnimationFrame(function () {
                if (!active || runSeq !== seqAtCall) return;
                renderContent(step);
                place();
                // Серия повторов: переходы меню и media-запросы по zoom
                // доезжают асинхронно, первый кадр бывает со старой
                // геометрией. Повторы СНАЧАЛА проверяют, что цель во
                // вьюпорте, и скроллят только «за кадром» — без рывков.
                for (var i = 0; i < REMEASURE_LATER.length; i++) {
                    (function (ms) {
                        setTimeout(function () {
                            if (!active || runSeq !== seqAtCall) return;
                            if (!targetInViewport(step)) scrollToTarget(step);
                            place();
                        }, ms);
                    })(REMEASURE_LATER[i]);
                }
            });
            return;
        }
        if (n >= WAIT_MAX_TICKS) {
            pendingWait = false;
            skipForward();
            return;
        }
        setTimeout(function () {
            waitAndShow(step, seqAtCall, n + 1);
        }, WAIT_TICK_MS);
    }

    function show(i) {
        if (!active) return;
        if (i < 0 || i >= steps.length) {
            stop();
            return;
        }
        index = i;
        missedTicks = 0;
        var step = steps[i];
        // Шаг с skipIfHidden, чья цель ЕСТЬ, но скрыта сейчас (напр. кнопка
        // Think скрыта, пока не выбрана модель Ollama) — пропускаем мгновенно,
        // не съедая ограниченное ожидание: это не «цель ещё не доехала»
        // (тогда не помечали бы skipIfHidden), а контракт «скрыта сейчас =
        // шаг не для этого состояния». Отсутствие в DOM — обычный путь
        // waitAndShow → skipForward.
        if (step.skipIfHidden) {
            var el0 = querySel(step.sel);
            if (el0 && !isVisible(el0)) {
                show(i + 1);
                return;
            }
        }
        // Сначала хук (он может открыть навигацию/меню под целью — их
        // переходы анимированы), затем ограниченное ожидание появления,
        // скролл и замер в следующем кадре.
        if (step.onShow) runHook(step.onShow);
        var seqAtCall = runSeq;
        pendingWait = true;
        waitAndShow(step, seqAtCall, 0);
    }

    // Шаг сам исчез (перерисовка DOM): идём дальше, на последнем — финиш.
    // Автозакрытие без жеста отметку шлёт только когда пользователь в туре
    // уже участвовал (см. stop) — самопрогореть флаг не может.
    function skipForward() {
        if (index + 1 < steps.length) {
            show(index + 1);
        } else {
            stop();
        }
    }

    function next() {
        if (!active) return;
        interacted = true; // «Далее»/«Готово» — жест пользователя
        if (index + 1 < steps.length) {
            show(index + 1);
        } else if (!continueCheckAiTour()) {
            stop({ mark: true });
        }
    }

    function prev() {
        if (!active) return;
        interacted = true;
        if (index > 0) show(index - 1);
    }

    function renderContent(step) {
        parts.title.textContent = step.title || "";
        parts.text.textContent = step.text || "";
        var progress = (index + 1) + currentLabels().progress + steps.length;
        if (checkAiTour) {
            var section = checkAiTour.total - checkAiTour.remaining.length;
            progress = "Раздел " + section + " из " + checkAiTour.total + " · Шаг " + progress;
        }
        parts.progress.textContent = progress;
        parts.btnPrev.disabled = index === 0;
        var last = index === steps.length - 1;
        var nextTab = last ? nextCheckAiTab() : null;
        var done = last && !nextTab;
        parts.btnNext.textContent = nextTab
            ? currentLabels().next + ": " + nextTab.textContent.trim()
            : (done ? currentLabels().done : currentLabels().next);
        parts.btnNext.className = done ? BTN_DONE : BTN_NEXT;
        // Вхождение — заново на каждом шаге (subtle).
        popover.classList.remove(POP_ENTER);
        void popover.offsetWidth; // reflow, чтобы анимация переигралась
        popover.classList.add(POP_ENTER);
        popover.focus({ preventScroll: true });
    }

    // === Позиционирование ===

    // Подсветка — пересечение цели с вьюпортом. Раньше здесь были два
    // само-ограничения, гасившие пятно у реальных целей: MIN_SPOT=24
    // («мелкая цель не заслуживает пятна»: приветствие админки 14–21px,
    // селект промпта 19px) и SPOT_INSET=8, отъедавший цели, прижатые
    // к краям окна (стрелочка чата: right:0 → пересечение 16px). Для всех
    // таких шагов пятна не было, поповер уезжал «в центр» без якоря и
    // стрелки — в глазах пользователя «шаг не отображается». Теперь пятно
    // рисуется на любом непустом пересечении с вьюпортом; куда встанет
    // поповер, решает sideFits (VIEW_MARGIN), а не размер цели.
    function rectInViewport(rect, viewW, viewH) {
        var left = Math.max(0, rect.left);
        var top = Math.max(0, rect.top);
        var right = Math.min(viewW, rect.right);
        var bottom = Math.min(viewH, rect.bottom);
        if (right - left <= 0 || bottom - top <= 0) return null;
        return {
            left: left, top: top, right: right, bottom: bottom,
            width: right - left, height: bottom - top
        };
    }

    function sheetMode() {
        var viewW = document.documentElement ? document.documentElement.clientWidth : window.innerWidth;
        if (viewW <= SHEET_MAX) return true;
        try {
            if (window.matchMedia && window.matchMedia(SHEET_QUERY).matches) return true;
        } catch (e) { /* ниже порога уже поймали по ширине */ }
        return false;
    }

    // Порядок обхода сторон: запрошенная, противоположная, затем остальные.
    function sideOrder(pos) {
        var all = ["bottom", "top", "right", "left"];
        var i = all.indexOf(pos);
        if (i === -1) return [];
        var opp = all[i ^ 1]; // bottom<->top, right<->left
        var rest = [];
        for (var j = 0; j < all.length; j++) {
            if (all[j] !== pos && all[j] !== opp) rest.push(all[j]);
        }
        return [pos, opp].concat(rest);
    }

    function sideFits(side, r, pw, ph, viewW, viewH) {
        if (!r) return false;
        if (side === "bottom") return r.bottom + POPOVER_GAP + ph <= viewH - VIEW_MARGIN;
        if (side === "top") return r.top - POPOVER_GAP - ph >= VIEW_MARGIN;
        if (side === "right") return r.right + POPOVER_GAP + pw <= viewW - VIEW_MARGIN;
        if (side === "left") return r.left - POPOVER_GAP - pw >= VIEW_MARGIN;
        return false;
    }

    // Мобильный (или тесный) случай: нижний «лист» — позиционирует CSS,
    // инлайновые оффсеты сбрасываем; пятно рисуется как обычно.
    function showAsSheet() {
        arrow.className = ARROW_BASE + " " + ARROW_OFF;
        popover.classList.add(POP_SHEET);
        popover.style.left = "";
        popover.style.top = "";
    }

    function place() {
        if (!active || index < 0 || !steps[index]) return;
        var step = steps[index];

        var root = document.documentElement;
        var viewW = root ? root.clientWidth : window.innerWidth;
        var viewH = root ? root.clientHeight : window.innerHeight;

        var r = null;
        var el = querySel(step.sel);
        if (el && isVisible(el)) {
            // Пересечение цели с вьюпортом: крупные/подрезанные цели рисуем
            // только в видимой части, поповер якорится к ней же (r).
            r = rectInViewport(el.getBoundingClientRect(), viewW, viewH);
        }
        if (r) {
            spot.style.display = "";
            spot.style.left = Math.round(r.left - SPOT_PAD) + "px";
            spot.style.top = Math.round(r.top - SPOT_PAD) + "px";
            spot.style.width = Math.round(r.width + SPOT_PAD * 2) + "px";
            spot.style.height = Math.round(r.height + SPOT_PAD * 2) + "px";
        } else {
            spot.style.display = "none";
        }

        placePopover(step, r, viewW, viewH);
    }

    function placePopover(step, r, viewW, viewH) {
        // Меряем «натуральный» размер: без sheet-класса и с чистыми оффсетами
        // прошлого шага. Всё синхронно до конца тика — вспышки нет.
        popover.classList.remove(POP_SHEET);
        popover.style.left = "";
        popover.style.top = "";
        arrow.className = ARROW_BASE + " " + ARROW_OFF;
        var pw = popover.offsetWidth;
        var ph = popover.offsetHeight;

        if (sheetMode()) {
            showAsSheet();
            return;
        }

        var wanted = step.pos === "center" ? "center" : (step.pos || "bottom");
        var chosen = null;
        if (wanted === "center" || !r) {
            // Пятна нет (цель за кадром) — поповер по центру, без стрелки.
            chosen = "center";
        } else {
            var order = sideOrder(wanted);
            for (var i = 0; i < order.length; i++) {
                if (sideFits(order[i], r, pw, ph, viewW, viewH)) {
                    chosen = order[i];
                    break;
                }
            }
        }

        if (!chosen) {
            // Ни у одного борта нет места — нижний «лист».
            showAsSheet();
            return;
        }

        if (chosen === "center") {
            popover.style.left = Math.max(VIEW_MARGIN, Math.round((viewW - pw) / 2)) + "px";
            popover.style.top = Math.max(VIEW_MARGIN, Math.round((viewH - ph) / 2)) + "px";
            return;
        }

        var scx = r.left + r.width / 2;
        var scy = r.top + r.height / 2;
        var left, top;
        if (chosen === "bottom" || chosen === "top") {
            top = chosen === "bottom" ? r.bottom + POPOVER_GAP : r.top - POPOVER_GAP - ph;
            left = Math.max(VIEW_MARGIN, Math.min(scx - pw / 2, viewW - VIEW_MARGIN - pw));
        } else {
            left = chosen === "right" ? r.right + POPOVER_GAP : r.left - POPOVER_GAP - pw;
            top = Math.max(VIEW_MARGIN, Math.min(scy - ph / 2, viewH - VIEW_MARGIN - ph));
        }
        popover.style.left = Math.round(left) + "px";
        popover.style.top = Math.round(top) + "px";

        // Стрелка-ромб на кромке поповера к точке, вдоль кромки — на центр цели.
        var edge = ARROW_EDGE[chosen];
        arrow.className = ARROW_BASE + " ai-wizard-arrow--" + edge;
        if (edge === "top" || edge === "bottom") {
            var ax = clampNum(scx - left, ARROW_INSET, pw - ARROW_INSET);
            arrow.style.top = "";
            arrow.style.left = Math.round(ax - ARROW_SIZE / 2) + "px";
        } else {
            var ay = clampNum(scy - top, ARROW_INSET, ph - ARROW_INSET);
            arrow.style.left = "";
            arrow.style.top = Math.round(ay - ARROW_SIZE / 2) + "px";
        }
    }

    // === Пере-замер: скролл (в т.ч. внутренних скроллеров), resize, тик ===

    function onScroll() {
        if (!active) return;
        place();
    }

    function tick() {
        if (!active) return;
        var step = steps[index];
        if (!step) return;
        // Цель исчезла из DOM или скрылась: ждём (DOM может дорисоваться), а
        // после MISSED_TICKS тиков подряд — закрываем тур. Раньше здесь был
        // skipForward(): тур автопрогонялся до конца и stop({mark:true})
        // СЖИГАЛ флаг «seen» ещё до первого жеста — wizard потом не
        // показывался сам никогда. Автозакрытие отметку не шлёт.
        if (!isVisible(querySel(step.sel))) {
            // show() ещё ждёт появления цели (хук открыл меню, переход едет) —
            // сдачу тура не считаем, иначе ожидание не успеет отработать.
            if (pendingWait) {
                missedTicks = 0;
                return;
            }
            missedTicks++;
            if (missedTicks >= MISSED_TICKS) {
                stop({ mark: false });
            }
            return;
        }
        missedTicks = 0;
        place();
    }

    // === Клавиатура (пока тур активен) ===

    function onKeydown(event) {
        if (!active) return;
        var key = event.key;
        if (key === "Escape") {
            // Во время тура Escape принадлежит туру (страница его не получает).
            event.preventDefault();
            stop({ mark: true });
            return;
        }
        var t = event.target;
        var tag = t && t.tagName ? String(t.tagName).toUpperCase() : "";
        // Не мешаем печатать в полях под туром (если фокус там остался).
        if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
        // Enter по кнопке поповера обработает сам click — не дублируем.
        if (key === "Enter" && tag === "BUTTON" && popover && popover.contains(t)) return;
        if (key === "ArrowRight" || key === "Enter") {
            event.preventDefault();
            next();
        } else if (key === "ArrowLeft") {
            event.preventDefault();
            prev();
        }
    }

    // === Хуки шагов (знают админ-DOM) ===

    var HOOKS = {
        // Открыть левую навигацию админки (stock nav_sidebar.js: #main.shifted,
        // aria-expanded + localStorage — он читает ключ только при загрузке,
        // поэтому выставляем все три). Состояние до тура вернём в stop().
        openNav: function () {
            var main = document.getElementById("main");
            if (!main) return;
            if (!main.classList.contains("shifted")) navOpenedByTour = true;
            try {
                localStorage.setItem("django.admin.navSidebarIsOpen", "true");
            } catch (e) { /* приватный режим — не критично */ }
            main.classList.add("shifted");
            var nav = document.getElementById("nav-sidebar");
            if (nav) nav.setAttribute("aria-expanded", "true");
        },

        // Меню «Процессы» в шапке: click по штатному toggle (ai_processes.js).
        // Уже открыто — кликом НЕ трогаем (иначе закрыли бы) и не «своё».
        openProcesses: function () {
            var toggle = document.getElementById("aiProcessesToggle");
            var menu = document.getElementById("aiProcessesMenu");
            if (!toggle) return;
            if (menu && !menu.hidden) return;
            procOpenedByTour = true;
            try {
                toggle.click();
            } catch (e) { /* меню не откроется — шаг пропустится по тику */ }
        }
    };

    function restoreState() {
        if (navOpenedByTour) {
            var main = document.getElementById("main");
            var nav = document.getElementById("nav-sidebar");
            try {
                localStorage.setItem("django.admin.navSidebarIsOpen", "false");
            } catch (e) {}
            if (main) main.classList.remove("shifted");
            if (nav) nav.setAttribute("aria-expanded", "false");
            navOpenedByTour = false;
        }
        if (procOpenedByTour) {
            var toggle = document.getElementById("aiProcessesToggle");
            var menu = document.getElementById("aiProcessesMenu");
            if (toggle && menu && !menu.hidden) {
                try {
                    toggle.click();
                } catch (e) {}
            }
            procOpenedByTour = false;
        }
    }

    // === Отметка «просмотрено» ===
    function markSeen() {
      if (marked || !cfg || !cfg.mark_url) return;

      marked = true;
      var body;
      
      
      try {
        body = JSON.stringify({ scope: String(cfg.scope || "") });
      } catch (e) {
        return;
      }

      var options = {
        method: "POST",
        credentials: "same-origin",
        // keepalive: отметка по жесту пользователя — вкладка могла закрыться
        // сразу; fetch без keepalive браузер снимет при выгрузке страницы.
        keepalive: true,
        headers: {
          "X-CSRFToken": getCsrfToken(),
          "Content-Type": "application/json"
        },
        body: body
      };

      try {
        fetch(cfg.mark_url, options)
          .then(function (resp) {
            var type = resp && resp.headers
              ? String(resp.headers.get("content-type") || "")
              : "";

            // OK
            if (resp && resp.ok && type.indexOf("application/json") !== -1) {
              debug("ai_wizard", "seen-mark", "ok")
              return;
            }

            if (type.indexOf("application/json") !== -1) {
              return resp.json()
                .then(function (payload) {
                  debug("ai_wizard", "seen-mark", "error payload", payload);
                }).catch(function () {
                  debug("ai_wizard", "seen-mark", "error body unreadable");
                });
            }

            if (type.indexOf("text/html") !== -1) {
              return resp.text().then(function (html) {
                // только маркер, не весь HTML
                var isCsrf = html.indexOf("CSRF") !== -1;
                debug("ai_wizard", "seen-mark", "html error body", { csrf: isCsrf });
              }).catch(function () { /* ignore */ });
            }

            // NOTE: Протухшая админ-сессия даёт HTML-редирект, не OK, не JSON:
            //  тихо игнорируем, одной строкой debug.
            debug("ai_wizard", "seen-mark", "answer ignored (not ok / non-JSON)")
          })
          .catch(function () {
            debug("ai_wizard", "seen-mark", "request failed")
          });
      } catch (error) {
        debug("ai_wizard", "seen-mark", "request failed", {
          message: error && error.message,
          name: error && error.name
        });
      }
    }

  // Disables wizard
  function disable() {
    if (!cfg || !cfg.mark_url) return;

    var body;
    try {
      body = JSON.stringify({ scope: "disabled" });
    } catch (e) {
      return;
    }

    var options = {
      method: "POST",
      credentials: "same-origin",
      // keepalive: вкладка могла закрыться сразу после «Скрыть» —
      // браузер без keepalive снимет запрос при выгрузке страницы.
      keepalive: true,
      headers: {
        "X-CSRFToken": getCsrfToken(),
        "Content-Type": "application/json"
      },
      body: body
    };

    try {
      fetch(cfg.mark_url, options)
        .then(function (resp) {
          var type = resp && resp.headers
            ? String(resp.headers.get("content-type") || "")
            : "";

          if (resp && resp.ok && type.indexOf("application/json") !== -1) {
            debug("ai_wizard", "disable", "ok");
            return;
          }

          if (type.indexOf("application/json") !== -1) {
            return resp.json()
              .then(function (payload) {
                debug("ai_wizard", "disable", "error payload", payload);
              }).catch(function () {
                debug("ai_wizard", "disable", "error body unreadable");
              });
          }

          if (type.indexOf("text/html") !== -1) {
            return resp.text().then(function (html) {
              var isCsrf = html.indexOf("CSRF") !== -1;
              debug("ai_wizard", "disable", "html error body", { csrf: isCsrf });
            }).catch(function () { /* ignore */ });
          }

          debug("ai_wizard", "disable", "answer ignored (not ok / non-JSON)");
        })
        .catch(function () {
          debug("ai_wizard", "disable", "request failed");
        });
    } catch (error) {
      debug("ai_wizard", "disable", "request failed", {
        message: error && error.message,
        name: error && error.name
      });
    }
  }

    // === API ===

    function start(scope, cfgArg) {
        if (active) return; // повторный start активного тура — no-op

        var conf = cfgArg || {};
        var scopeName = String(scope || conf.scope || "");

        var resolved = resolveSteps(
            scopeName,
            conf.role ? String(conf.role) : "",
            conf.basics_seen === true
        );
        if (!resolved.length) return; // нечего показывать — тихо выходим

        try {
            // Юзер-туры локализуются на старте (правило триязычной
            // клиентской части): заменяем title/text без копирования
            // русской истины в таблицу.
            resolved = localizeUserSteps(scopeName, resolved);
        } catch (e) { /* ошибка локализации не валит тур */ }

        steps = resolved;
        checkAiTour = conf.checkAiTour || null;
        cfg = {
            lang: ["chat", "solve", "find_error"].indexOf(scopeName) !== -1
                ? uiSuffix(wizardUiLanguage()) : "ru",
            scope: scopeName,
            version: conf.version,
            role: conf.role ? String(conf.role) : "",
            mark_url: conf.mark_url ? String(conf.mark_url) : ""
        };
        marked = false;
        interacted = false;
        missedTicks = 0;
        pendingWait = false;
        navOpenedByTour = false;
        procOpenedByTour = false;
        active = true;
        runSeq++;

        ensureLayers();
        document.addEventListener("scroll", onScroll, true);
        window.addEventListener("resize", onScroll);
        document.addEventListener("keydown", onKeydown);
        pollTimer = setInterval(tick, RECHECK_MS);

        show(0);
    }

    /* NOTE:
    {
      mark: отметить, что user увидел определённый wizard
      disableWizard: отключить появление всех автоматических wizard
    }
    */ 
    function stop(opts) {
        if (!active) return; // нечего останавливать (отметку не шлём)

        active = false;
        runSeq++;
        pendingWait = false;
        clearInterval(pollTimer);
        pollTimer = null;
        
        document.removeEventListener("scroll", onScroll, true);
        window.removeEventListener("resize", onScroll);
        document.removeEventListener("keydown", onKeydown);
        
        removeLayers();
        restoreState();
        
        //  NOTE: Функционал скрытия окна
        // Отметка «seen» — только по жесту пользователя (Готово/Скрыть/Escape/
        // Далее) или если в туре он уже что-то нажимал. Автозакрытие без единого
        // жеста (цели исчезли до первого щелчка) флаг НЕ сжигает — иначе wizard
        // «показывался не сразу, а только по кнопке», прогорев до показа.
        // Перезапуск из кнопок (mark:false) отметку тоже не шлёт.
        var veto = opts && opts.mark === false;
        var force = opts && opts.mark === true;
        var disableWizard = opts && opts.disableWizard === true;

        if (!veto && (force || interacted)) {
          if (disableWizard) {
            disable();
          } else {
            markSeen();
          }
        }

        // Exit
        steps = [];
        index = -1;
        cfg = null;
        checkAiTour = null;
    }

    function isActive() {
        return active;
    }

    // === Конфиг и повторный показ ===

    function readConfig() {
        var node = document.getElementById(CONFIG_ID);
        if (!node) return null;
        try {
            var parsed = JSON.parse(node.textContent || "null");
            return parsed && typeof parsed === "object" ? parsed : null;
        } catch (e) {
            return null; // битый конфиг — живём без тура
        }
    }

    // Конфига нет вовсе, но кнопка повторного показа есть: scope на теге body.
    function fallbackConfig() {
        var scope = document.body && document.body.dataset
            ? String(document.body.dataset.aiWizardScope || "")
            : "";
        if (!scope) return null;
        return { scope: scope, version: 4, show: true, role: "", mark_url: "" };
    }

    function checkAiTabs() {
        return Array.from(document.querySelectorAll(".check-ai-tabs [data-check-ai-section]"));
    }

    function newCheckAiTour() {
        var tabs = checkAiTabs();
        var current = tabs.findIndex(function (tab) {
            return tab.getAttribute("aria-current") === "page";
        });
        if (current < 0) return null;

        var destinations = tabs.slice(current + 1).concat(tabs.slice(0, current));
        // Со страницы результатов сначала показываем форму новой пакетной проверки.
        if (document.getElementById("check-ai-batch-results")) destinations.unshift(tabs[current]);
        return {
            remaining: destinations.map(function (tab) { return tab.dataset.checkAiSection; }),
            total: destinations.length + 1
        };
    }

    function nextCheckAiTab() {
        if (!checkAiTour || !checkAiTour.remaining.length) return null;
        return checkAiTabs().find(function (tab) {
            return tab.dataset.checkAiSection === checkAiTour.remaining[0];
        });
    }

    function continueCheckAiTour() {
        var nextTab = nextCheckAiTab();
        if (!nextTab) return false;
        try {
            sessionStorage.setItem(CHECK_AI_TOUR_KEY, JSON.stringify({
                path: nextTab.pathname,
                remaining: checkAiTour.remaining.slice(1),
                total: checkAiTour.total,
                expires: Date.now() + 60000
            }));
        } catch (e) {
            return false;
        }
        stop({ mark: false });
        window.location.assign(nextTab.href);
        return true;
    }

    function takeCheckAiTour() {
        try {
            // Продолжение одноразовое и привязано к табу и целевой странице.
            var saved = sessionStorage.getItem(CHECK_AI_TOUR_KEY);
            if (!saved) return null;
            sessionStorage.removeItem(CHECK_AI_TOUR_KEY);
            var tour = JSON.parse(saved);
            return tour && tour.path === window.location.pathname &&
                tour.expires >= Date.now() && Array.isArray(tour.remaining) ? tour : null;
        } catch (e) {
            return null;
        }
    }

    function restartTour(conf, scopeOverride) {
        // Ручной запуск заменяет отложенный автостарт: иначе после закрытия
        // вручную запущенного тура автостарт запустил бы его снова.
        bootCancelled = true;
        if (bootTimer) {
            clearTimeout(bootTimer);
            bootTimer = null;
        }
        var scope = String(scopeOverride || conf.scope || "");
        if (!scope) return;
        if (active) stop({ mark: false }); // перезапуск отметку не шлёт
        start(scope, conf);
    }

    function startFromDocsBtn() {
        var conf = readConfig() || fallbackConfig();
        if (!conf || !conf.scope) return;
        // Тур поверх модалки документации не нужен: закрываем штатным крестиком.
        var closeBtn = document.getElementById("aiDocsClose");
        if (closeBtn) {
            try {
                closeBtn.click();
            } catch (e) {}
        }
        // Один кадр — скрытие модалки ложится в layout, затем показываем тур.
        requestAnimationFrame(function () {
            restartTour(conf, null);
        });
    }

    function startFromRestartBtn(btn) {
        var conf = readConfig() || fallbackConfig();
        var scope = btn.dataset && btn.dataset.scope
            ? String(btn.dataset.scope)
            : (conf ? String(conf.scope || "") : "");
        
        
        if (!conf || !scope) return;

        conf.checkAiTour = newCheckAiTour();
        restartTour(conf, scope);
    }

    // Один делегированный слушатель — всегда, даже при show:false / конфига
    // нет вовсе: кнопки повторного показа обязаны работать.
    function onDelegatedClick(event) {
        var target = event.target;
        if (!target || typeof target.closest !== "function") return;
        if (target.closest("#aiDocsTourBtn")) {
            startFromDocsBtn();
            return;
        }
        var restartBtn = target.closest("[data-ai-wizard-restart]");
        if (restartBtn) startFromRestartBtn(restartBtn);
    }

    // Кнопка запуска тура страницы, клик обрабатывает onDelegatedClick.
    function addViewWizardButton() {
      const content = document.getElementById("content");
      const title = content && content.firstElementChild;
      if (!title) return;
      title.style.display = 'flex';
      title.style.alignItems = 'center';
      title.style.gap = '8px';

      const help = document.createElement("button");
      help.type = "button";
      help.setAttribute('data-ai-wizard-restart', '');
      help.setAttribute("aria-label", "Открыть подсказки для страницы");
      help.textContent = "?";
      help.id = "ai-wizard-restart";
      title.appendChild(help);
    }

    // === Boot ===

    // Слушатель всегда вешается на DOMContentLoaded (НЕ window.onload: страницы
    // сами его выставляют и затёрли бы наш обработчик), а вот сам автостарт
    // ждёт window.load — к нему успевает отработать и их init, и media-запросы
    // по zoom, и восстановление персистенса: тур стартует по готовой геометрии.
    // Слепые 400 мс после DOMContentLoaded могли опережать раскладку; цели
    // не находились, тур автопрогонялся до конца и СЖИГАЛ флаг «seen» (потом
    // «wizard показался не сразу, а только по кнопке»).
    function boot() {
        // Искусственно создаём динамически кнопку визарда
        addViewWizardButton();

        document.addEventListener("click", onDelegatedClick);
        var conf = readConfig();
        var checkAiContinuation = takeCheckAiTour();
        if (conf && checkAiContinuation && checkAiTabs().length) {
            conf.checkAiTour = checkAiContinuation;
            start(conf.scope, conf);
            return;
        }
        if (!conf || conf.show !== true) return;


        var autoStarted = false; // автостарт — ровно один за загрузку страницы
        function autoStart() {
            bootTimer = null;
            if (autoStarted || active || bootCancelled) return;
            autoStarted = true;
            start(conf.scope, conf);
        }

        if (document.readyState === "complete") {
            bootTimer = setTimeout(autoStart, READY_DELAY_MS);
            return;
        }
        window.addEventListener("load", function onWinLoad() {
            window.removeEventListener("load", onWinLoad);
            // Страховочный таймер больше не нужен.
            if (bootTimer) {
                clearTimeout(bootTimer);
                bootTimer = null;
            }
            bootTimer = setTimeout(autoStart, READY_DELAY_MS);
        });
        // Страховка: зависший ресурс (load не пришёл) не отменяет тур вовсе —
        // стартуем без него; если load догонит, autoStart упадёт в no-op.
        bootTimer = setTimeout(autoStart, MAX_BOOT_WAIT_MS);
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", boot);
    } else {
        boot();
    }

    window.AIWizard = { start: start, stop: stop, isActive: isActive };
})();
