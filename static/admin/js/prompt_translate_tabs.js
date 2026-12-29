/* Языковые табы RU/EN/FR в формах админки (PromptAdmin / SharedPromptAdmin /
 * TopicAdmin).
 *
 * Реальные input'ы формы не трогаем (никаких скрытых клонов) — табы только
 * показывают/прячут строки .form-row, поэтому сохранение работает как раньше.
 * Остальные два языка автоматически переводятся в фоне после сохранения
 * (LLM, PromptTranslationTask).
 *
 * Конфиг полей определяется по наличию id_*_ru в форме (prompt_name_ru →
 * Prompt/SharedPrompt, topic_name_ru → Topic).
 */
(function () {
    'use strict';

    var VARIANTS = [
        { namePrefix: "prompt_name", textPrefix: "prompt_text" },
        { namePrefix: "topic_name", textPrefix: null }
    ];

    var LANGS = [
        { key: "ru", label: "Русский" },
        { key: "en", label: "English" },
        { key: "fr", label: "Français" }
    ];

    var byId = function (id) { return document.getElementById(id); };
    var tabs, variant = null;

    function fieldId(lang, kind) {
        var prefix = kind === "name" ? variant.namePrefix : variant.textPrefix;
        if (!prefix) return null;
        return "id_" + prefix + "_" + lang.key;
    }

    function inputOf(lang, kind) {
        var id = fieldId(lang, kind);
        return id ? byId(id) : null;
    }

    function rowOf(input) {
        return input ? input.closest(".form-row") : null;
    }

    function selectLang(key) {
        LANGS.forEach(function (item) {
            var show = item.key === key;
            ["name", "text"].forEach(function (kind) {
                var row = rowOf(inputOf(item, kind));
                if (row) row.hidden = !show;
            });
        });
        tabs.forEach(function (btn) {
            var active = btn.getAttribute("data-lang") === key;
            btn.classList.toggle("ai-lang-tab-active", active);
            btn.setAttribute("aria-selected", active ? "true" : "false");
        });
    }

    function init() {
        for (var i = 0; i < VARIANTS.length; i++) {
            if (byId("id_" + VARIANTS[i].namePrefix + "_ru")) {
                variant = VARIANTS[i];
                break;
            }
        }
        if (!variant) return;

        var firstInput = byId("id_" + variant.namePrefix + "_ru");
        var firstRow = rowOf(firstInput);
        if (!firstRow) return;
        var missing = LANGS.some(function (lang) {
            if (!inputOf(lang, "name")) return true;
            return variant.textPrefix && !inputOf(lang, "text");
        });
        if (missing) return;

        var bar = document.createElement("div");
        bar.className = "ai-lang-tabs";

        tabs = LANGS.map(function (lang) {
            var btn = document.createElement("button");
            btn.type = "button";
            btn.className = "ai-lang-tab";
            btn.setAttribute("data-lang", lang.key);
            btn.textContent = lang.label;
            btn.addEventListener("click", function () { selectLang(lang.key); });
            bar.appendChild(btn);
            return btn;
        });

        var hint = document.createElement("span");
        hint.className = "ai-lang-msg";
        hint.textContent = "Остальные языки переведутся автоматически после сохранения.";
        bar.appendChild(hint);

        firstRow.parentNode.insertBefore(bar, firstRow);

        selectLang("ru");
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
