// Логика страницы «Обновления»: фильтры применяются AJAX'ом без перезагрузки.
// Хелпер initAiAjaxFilters (static/admin/js/ai_ajax_filters.js) подключается
// отдельным <script> в шаблоне — он должен загрузиться ДО этого файла.
// Заменяется только область результатов; форма (с фокусом в поле поиска)
// остаётся на месте.
initAiAjaxFilters(document.querySelector('.ai-updates-filter'), {
    targets: ['#ai-updates-results'],
    textTargets: ['#ai-updates-count'],
});

/* ---- Update modal ---- */
(function () {
  "use strict";

  var MODAL_ID = "ai-update-modal";
  var lastFocused = null;

  function getModal() { return document.getElementById(MODAL_ID); }

  function setField(modal, name, value) {
    var el = modal.querySelector('[data-field="' + name + '"]');
    if (!el) return;
    if (name === "hash" && value) {
      el.innerHTML = "";
      var code = document.createElement("code");
      code.textContent = value;
      el.appendChild(code);
    } else {
      el.textContent = value || "—";
    }
  }

  function openModal(row) {
    var modal = getModal();
    if (!modal) return;

    var descEl = row.querySelector(".ai-update-desc-full");
    var description = descEl ? descEl.textContent : "";

    setField(modal, "date",    row.dataset.date);
    setField(modal, "author",  row.dataset.author);
    setField(modal, "hash",    row.dataset.hash);
    setField(modal, "created", row.dataset.created);
    setField(modal, "description", description);

    lastFocused = document.activeElement;
    modal.hidden = false;
    document.body.classList.add("ai-update-modal-open");

    var closeBtn = modal.querySelector(".ai-update-modal-close");
    if (closeBtn) closeBtn.focus();
  }

  function closeModal() {
    var modal = getModal();
    if (!modal || modal.hidden) return;
    modal.hidden = true;
    document.body.classList.remove("ai-update-modal-open");
    if (lastFocused && typeof lastFocused.focus === "function") lastFocused.focus();
  }

  // Делегирование на document: переживает AJAX-замену #ai-updates-results.
  document.addEventListener("click", function (event) {
    if (event.target.closest("[data-modal-close]")) {
      event.preventDefault();
      closeModal();
      return;
    }
    var row = event.target.closest(".ai-update-row");
    if (!row) return;
    if (event.target.closest("a, button, input, select, textarea")) return;
    openModal(row);
  });

  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape") { closeModal(); return; }
    if (event.key !== "Enter" && event.key !== " ") return;
    if (event.target.closest("input, textarea, select, button, a")) return;
    var row = event.target.closest(".ai-update-row");
    if (row) { event.preventDefault(); openModal(row); }
  });
})();