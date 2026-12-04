/**
 * snow.js — зимний снег во всех трёх режимах: чат (/ai/chat/),
 * «Реши задачу» и «В чём ошибка».
 *
 * Вариант «CSS-анимация на сгенерированных элементах»: JS один раз строит
 * слой #snowLayer и ~60 <span class="snowflake"> с рандомными параметрами
 * (позиция, размер, скорость, снос, вращение). Дальше всё рисует CSS
 * (snow.css) на transform/opacity — без таймеров и requestAnimationFrame,
 * поэтому на слабых машинах страница не тормозит.
 *
 * Кнопка-переключатель (квадрат со снежинкой) фиксирована в правом верхнем
 * углу. Выбор живёт в localStorage('ai-snow') и переживает перезагрузку.
 * Пока пользователь не выбрал режим вручную, снег следует настройке
 * prefers-reduced-motion. В скрытой вкладке анимация ставится на паузу.
 *
 * Подключается из chat.html и problem_workspace.html: на остальных страницах
 * (например «Мои AI-модели») снега нет.
 */
(function () {
    if (document.getElementById('snowToggleBtn')) return;

    var STORAGE_KEY = 'ai-snow';
    var FLAKES_DESKTOP = 60;
    var FLAKES_MOBILE = 24;

    // Подписи кнопки на трёх языках интерфейса. Словарь локальный: снег есть
    // только в трёх режимах, а общий localization в ai-common.js трогать незачем.
    var TEXT = {
        Russian: 'Снег',
        English: 'Snow',
        French: 'Neige'
    };

    function currentLanguage() {
        var sel = document.getElementById('selectLang');
        if (!sel || sel.selectedIndex < 0) return 'Russian';
        return sel.options[sel.selectedIndex].getAttribute('language') || 'Russian';
    }

    function readChoice() {
        try {
            return localStorage.getItem(STORAGE_KEY);
        } catch (e) {
            return null;
        }
    }

    function writeChoice(value) {
        try {
            localStorage.setItem(STORAGE_KEY, value);
        } catch (e) {}
    }

    var layer = document.createElement('div');
    layer.className = 'snow-layer';
    layer.id = 'snowLayer';
    layer.setAttribute('aria-hidden', 'true');

    var btn = document.createElement('button');
    btn.type = 'button';
    btn.id = 'snowToggleBtn';
    btn.className = 'snow-toggle';
    btn.textContent = '\u2744'; /* ❄ */

    document.body.appendChild(layer);
    document.body.appendChild(btn);

    var choice = readChoice();
    var motionQuery = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)');

    function isSnowEnabled() {
        if (choice === 'on' || choice === 'off') return choice === 'on';
        return !(motionQuery && motionQuery.matches);
    }

    function buildFlakes() {
        if (layer.childNodes.length) return;
        var count = (window.innerWidth <= 720) ? FLAKES_MOBILE : FLAKES_DESKTOP;
        var fragment = document.createDocumentFragment();
        for (var i = 0; i < count; i++) {
            var flake = document.createElement('span');
            flake.className = 'snowflake';
            flake.textContent = '\u2744'; /* ❄ */
            // Снежинка падает с самого верха страницы в самый низ; отрицательная
            // задержка нужна, чтобы снег шёл сразу, а не начинался с пустого неба.
            var duration = 9 + Math.random() * 9;
            flake.style.setProperty('--left', (Math.random() * 100).toFixed(2) + '%');
            flake.style.setProperty('--size', (8 + Math.random() * 12).toFixed(1) + 'px');
            flake.style.setProperty('--opacity', (0.45 + Math.random() * 0.45).toFixed(2));
            flake.style.setProperty('--drift', (Math.random() * 140 - 70).toFixed(0) + 'px');
            flake.style.setProperty('--spin',
                ((Math.random() < 0.5 ? -1 : 1) * (90 + Math.random() * 270)).toFixed(0) + 'deg');
            flake.style.setProperty('--duration', duration.toFixed(2) + 's');
            flake.style.setProperty('--delay', (-Math.random() * duration).toFixed(2) + 's');
            fragment.appendChild(flake);
        }
        layer.appendChild(fragment);
    }

    function render() {
        var on = isSnowEnabled();
        btn.setAttribute('aria-pressed', on ? 'true' : 'false');
        var label = TEXT[currentLanguage()] || TEXT.Russian;
        btn.title = label;
        btn.setAttribute('aria-label', label);
        layer.classList.toggle('is-off', !on);
        if (on) buildFlakes();
    }

    btn.addEventListener('click', function () {
        choice = isSnowEnabled() ? 'off' : 'on';
        writeChoice(choice);
        render();
    });

    if (motionQuery && motionQuery.addEventListener) {
        motionQuery.addEventListener('change', render);
    } else if (motionQuery && motionQuery.addListener) {
        motionQuery.addListener(render);
    }

    // Переключение языка интерфейса — кнопка говорит на нём же.
    var langSelect = document.getElementById('selectLang');
    if (langSelect) langSelect.addEventListener('change', render);

    // Скрытая вкладка: анимацию ставим на паузу (класс — в snow.css).
    document.addEventListener('visibilitychange', function () {
        layer.classList.toggle('is-paused', document.hidden);
    });

    render();
})();
