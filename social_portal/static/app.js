// Small enhancements; every page also works without JavaScript.
(function () {
  "use strict";

  // confirm before destructive buttons
  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-confirm]");
    if (button && !window.confirm(button.getAttribute("data-confirm"))) {
      event.preventDefault();
    }
  });

  // filters that apply as soon as they change
  document.querySelectorAll("[data-autosubmit]").forEach(function (el) {
    el.addEventListener("change", function () { el.form.submit(); });
  });

  // first-run page: send the browser's time zone
  document.querySelectorAll("[data-browser-timezone]").forEach(function (el) {
    try { el.value = Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch (e) { /* ignore */ }
  });

  // reply box: count UTF-8 bytes (Instagram allows 1000 per message; longer replies are split)
  document.querySelectorAll("[data-byte-limit]").forEach(function (area) {
    var limit = parseInt(area.getAttribute("data-byte-limit"), 10);
    var out = document.getElementById(area.getAttribute("data-counter"));
    var encoder = new TextEncoder();
    function update() {
      var bytes = encoder.encode(area.value).length;
      var parts = Math.max(1, Math.ceil(bytes / limit));
      out.textContent = bytes + " / " + limit + " bytes" + (parts > 1 ? " - will be sent as " + parts + " messages" : "");
    }
    area.addEventListener("input", update);
    update();
  });

  // caption: characters, hashtags, mentions
  document.querySelectorAll("[data-caption-counter]").forEach(function (area) {
    var out = document.getElementById(area.getAttribute("data-caption-counter"));
    function update() {
      var text = area.value;
      var tags = (text.match(/(^|[^\w&])#\w+/g) || []).length;
      var mentions = (text.match(/(^|[^\w.])@[A-Za-z0-9._]+/g) || []).length;
      out.textContent = text.length + " / 2200 characters · " + tags + " / 30 hashtags · " + mentions + " / 20 mentions";
      out.classList.toggle("bad", text.length > 2200 || tags > 30 || mentions > 20);
    }
    area.addEventListener("input", update);
    update();
  });

  // new post form
  var form = document.querySelector("[data-post-form]");
  if (form) {
    var kindInputs = form.querySelectorAll("input[name=kind]");
    function currentKind() {
      var checked = form.querySelector("input[name=kind]:checked");
      return checked ? checked.value : "image";
    }
    function applyKind() {
      var kind = currentKind();
      form.querySelectorAll("[data-kinds]").forEach(function (block) {
        var show = block.getAttribute("data-kinds").split(" ").indexOf(kind) >= 0;
        block.classList.toggle("hidden", !show);
      });
      var files = form.querySelector("[data-file-input]");
      files.multiple = kind === "carousel";
      renderFiles();
    }
    kindInputs.forEach(function (input) { input.addEventListener("change", applyKind); });

    var fileInput = form.querySelector("[data-file-input]");
    var list = form.querySelector("[data-file-list]");
    var altValues = [];
    function renderFiles() {
      list.querySelectorAll("input[name=alt_text]").forEach(function (input, i) { altValues[i] = input.value; });
      list.textContent = "";
      var kind = currentKind();
      Array.prototype.forEach.call(fileInput.files || [], function (file, i) {
        var row = document.createElement("div");
        row.className = "file-item";
        var preview;
        if (file.type.indexOf("image/") === 0 && file.type !== "image/heic" && file.type !== "image/heif") {
          preview = document.createElement("img");
          preview.alt = "";
          preview.src = URL.createObjectURL(file);
        } else {
          preview = document.createElement("span");
          preview.className = "ph";
          preview.textContent = file.type.indexOf("video/") === 0 ? "video" : "file";
        }
        row.appendChild(preview);
        var body = document.createElement("div");
        var name = document.createElement("div");
        name.className = "name";
        name.textContent = (i + 1) + ". " + file.name + " · " + (file.size / 1048576).toFixed(1) + " MB";
        body.appendChild(name);
        var alt = document.createElement("input");
        alt.name = "alt_text";
        alt.maxLength = 1000;
        alt.value = altValues[i] || "";
        var isImage = file.type.indexOf("image/") === 0;
        alt.placeholder = isImage ? "Alt text: describe the image for people using screen readers (optional)" : "";
        if (!isImage || kind === "reel" || kind === "story") { alt.type = "hidden"; }
        body.appendChild(alt);
        row.appendChild(body);
        list.appendChild(row);
      });
    }
    fileInput.addEventListener("change", function () { altValues = []; renderFiles(); });

    // keep the schedule radio in sync with the date field
    var when = form.querySelector("input[name=scheduled_local]");
    if (when) {
      when.addEventListener("focus", function () {
        var radio = form.querySelector("input[name=when][value=schedule]");
        if (radio) { radio.checked = true; }
      });
    }
    form.addEventListener("submit", function () {
      var button = form.querySelector("button[type=submit]");
      if (button) {
        setTimeout(function () { button.disabled = true; button.textContent = button.getAttribute("data-busy-label") || "Saving..."; }, 0);
      }
    });
    applyKind();
  }
})();
