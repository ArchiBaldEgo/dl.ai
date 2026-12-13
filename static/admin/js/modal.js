(function (global) {
  "use strict";

  var DEFAULTS = {
    modalId: "ai-row-modal",
    rowSelector: "[data-modal-row]",
    titleAttr: "data-modal-title",
    textSelector: "[data-modal-text]",
    fieldPrefix: "data-modal-field-",
    skipSelector: "a, button, input, select, textarea, label, [data-modal-skip]",
    closeSelector: "[data-modal-close]",
    hideEmpty: true,
  };

  var lastFocused = null;
  var initialized = {};

  function mergeOpts(o) {
    var m = {};
    for (var k in DEFAULTS) m[k] = DEFAULTS[k];
    for (var k2 in (o || {})) m[k2] = o[k2];
    return m;
  }

  function collectFields(row, opts) {
    var fields = {};
    for (var i = 0; i < row.attributes.length; i++) {
      var a = row.attributes[i];
      if (a.name.indexOf(opts.fieldPrefix) !== 0) continue;
      fields[a.name.slice(opts.fieldPrefix.length)] = a.value;
    }
    // Несколько текстовых полей на строку (например, краткое описание и
    // подробное описание PR): каждое несёт свой data-modal-text.
    var textEls = row.querySelectorAll(opts.textSelector);
    for (var j = 0; j < textEls.length; j++) {
      var textEl = textEls[j];
      var key = textEl.getAttribute("data-modal-text") || "description";
      fields[key] = textEl.textContent;
    }
    return fields;
  }

  function applyFields(modal, fields, opts) {
    var targets = modal.querySelectorAll("[data-field]");
    for (var i = 0; i < targets.length; i++) {
      var dd = targets[i];
      var name = dd.getAttribute("data-field");
      var value = fields.hasOwnProperty(name) ? fields[name] : "";
      var prev = dd.previousElementSibling;
      var isDt = prev && prev.tagName === "DT";

      if (opts.hideEmpty && !value) {
        dd.hidden = true;
        dd.textContent = "";
        if (isDt) prev.hidden = true;
        continue;
      }
      dd.hidden = false;
      if (isDt) prev.hidden = false;

      if (dd.hasAttribute("data-code") && value) {
        dd.innerHTML = "";
        var code = document.createElement("code");
        code.textContent = value;
        dd.appendChild(code);
      } else {
        dd.textContent = value || "—";
      }
    }
  }

  function open(row, opts) {
    var modal = document.getElementById(opts.modalId);
    if (!modal) return;

    var titleEl = modal.querySelector("[data-modal-title]");
    var rowTitle = row.getAttribute(opts.titleAttr);
    if (titleEl && rowTitle) titleEl.textContent = rowTitle;

    applyFields(modal, collectFields(row, opts), opts);

    lastFocused = document.activeElement;
    modal.hidden = false;
    document.body.classList.add("ai-row-modal-open");
    var closeBtn = modal.querySelector(".ai-row-modal-close");
    if (closeBtn) closeBtn.focus();
  }

  function close(opts) {
    var modal = document.getElementById(opts.modalId);
    if (!modal || modal.hidden) return;
    modal.hidden = true;
    document.body.classList.remove("ai-row-modal-open");
    if (lastFocused && typeof lastFocused.focus === "function") lastFocused.focus();
  }

  function init(options) {
    var opts = mergeOpts(options);
    if (initialized[opts.modalId]) return;
    initialized[opts.modalId] = true;

    // Защита от drag&drop: HTML5 drag не должен провоцировать модалку.
    var dragging = false;
    document.addEventListener("dragstart", function () { dragging = true; }, true);
    document.addEventListener("dragend", function () {
      setTimeout(function () { dragging = false; }, 100);
    }, true);

    document.addEventListener("click", function (event) {
      if (event.target.closest(opts.closeSelector)) {
        event.preventDefault();
        close(opts);
        return;
      }
      if (dragging) return;
      var row = event.target.closest(opts.rowSelector);
      if (!row) return;
      if (event.target.closest(opts.skipSelector)) return;
      var sel = global.getSelection && global.getSelection();
      if (sel && sel.toString().length > 0) return;  // не мешаем выделению текста
      open(row, opts);
    });

    document.addEventListener("keydown", function (event) {
      var modal = document.getElementById(opts.modalId);
      if (!modal || modal.hidden) return;
      if (event.key === "Escape") { close(opts); return; }
      if (event.key === "Tab") {
        var focusable = modal.querySelectorAll(
          "button, [href], input, select, textarea, [tabindex]:not([tabindex='-1'])"
        );
        if (!focusable.length) return;
        var first = focusable[0], last = focusable[focusable.length - 1];
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault(); last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault(); first.focus();
        }
      }
    });

    // Enter/Space на строке с tabindex — открыть (доступность).
    document.addEventListener("keydown", function (event) {
      if (event.key !== "Enter" && event.key !== " ") return;
      if (event.target.closest("input, textarea, select, button, a")) return;
      var row = event.target.closest(opts.rowSelector);
      if (!row || !row.hasAttribute("tabindex")) return;
      event.preventDefault();
      open(row, opts);
    });
  }

  global.Modal = { init: init, open: open, close: close };
})(window);