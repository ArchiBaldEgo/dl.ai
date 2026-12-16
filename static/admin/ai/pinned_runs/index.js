// Логика страницы «Закреплённые пакетные решения».
//
// Развёртка результатов прогона по клику и кнопка ★ (своё закрепление) живут
// в ОБЩЕМ модуле static/admin/ai/batch_results/rows.js (подключается глобально
// в admin/base_site.html): разметка строки одна, поведение одно на всех
// поверхностях.
//
// Здесь — только действие суперюзера «снять чужое закрепление» (кнопка
// «× автор» рядом с ★). Эндпоинт тот же (/request_logs/<log>/pin/), но с
// параметром pin_id; после успеха перезагружаем страницу — чужих закрепов
// обычно единицы, а DOM-обновление агрегированной строки того не стоит.
(function () {
  'use strict';

  function csrfToken() {
    var input = document.querySelector('input[name="csrfmiddlewaretoken"]');
    if (input && input.value) return input.value;
    var m = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return m ? decodeURIComponent(m[1]) : '';
  }

  function parseJsonResponse(response) {
    return response.text().then(function (text) {
      try { return JSON.parse(text); }
      catch (e) { throw new Error('Сессия истекла — обновите страницу и войдите заново.'); }
    });
  }

  document.addEventListener('click', function (event) {
    var btn = event.target.closest('.ai-pin-foreign-unpin');
    if (!btn) return;
    // Кнопка внутри кликабельной строки: не даём раскрыть результаты.
    event.preventDefault();
    event.stopPropagation();
    if (btn.disabled) return;
    btn.disabled = true;

    var body = new URLSearchParams();
    body.set('pin_id', btn.getAttribute('data-unpin-pin-id'));

    fetch('/ai/admin/ai/request_logs/' + btn.getAttribute('data-log-id') + '/pin/', {
      method: 'POST',
      headers: {
        'X-CSRFToken': csrfToken(),
        'X-Requested-With': 'XMLHttpRequest',
        'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8'
      },
      credentials: 'same-origin',
      body: body.toString()
    })
      .then(parseJsonResponse)
      .then(function (data) {
        if (!data || !data.ok) {
          throw new Error((data && data.message) || 'Не удалось снять закрепление');
        }
        window.location.reload();
      })
      .catch(function (err) {
        btn.disabled = false;
        window.alert('Открепление: ' + (err.message || 'не удалось'));
      });
  });
})();
