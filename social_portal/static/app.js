// Small enhancements; every page also works without JavaScript.
(function () {
  "use strict";

  // a link to one comment opens its reply box
  if (location.hash && /^#c[\w-]+$/.test(location.hash)) {
    var target = document.getElementById(location.hash.slice(1));
    var box = target && target.querySelector("details.reply-box");
    if (box) { box.open = true; }
  }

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

  // new post form: file list with previews, the photo editor, order and alt text.
  // The portal never crops by itself: a photo Instagram would reject (or crop) has to be cropped
  // in the editor, where you see exactly what will be posted, before the form is sent.
  var form = document.querySelector("[data-post-form]");
  if (form) {
    var editor = window.PhotoEditor;
    var canEdit = !!editor && (function () { try { return !!new DataTransfer(); } catch (e) { return false; } })();
    var fileInput = form.querySelector("[data-file-input]");
    var list = form.querySelector("[data-file-list]");
    var gate = form.querySelector("[data-crop-gate]");
    var csrf = (form.querySelector("input[name=csrf]") || {}).value || "";
    var entries = [];   // {original, source, file, state, info, originalInfo, alt, url}
    var PRESETS = [["1:1", 1], ["4:5", 0.8], ["1.91:1", 1.91], ["9:16", 9 / 16]];

    function currentKind() {
      var checked = form.querySelector("input[name=kind]:checked");
      return checked ? checked.value : "image";
    }
    function isImage(file) { return file.type.indexOf("image/") === 0 || /\.(heic|heif)$/i.test(file.name); }
    function isHeic(file) { return /hei[cf]/i.test(file.type) || /\.(heic|heif)$/i.test(file.name); }
    function ratioLabel(w, h) {
      var r = w / h, known = [["9:16", 9 / 16], ["4:5", 0.8], ["1:1", 1], ["4:3", 4 / 3], ["16:9", 16 / 9],
                              ["1.91:1", 1.91], ["3:4", 0.75], ["2:3", 2 / 3], ["3:2", 1.5]];
      for (var i = 0; i < known.length; i++) { if (Math.abs(r - known[i][1]) < 0.012) { return known[i][0]; } }
      return r.toFixed(2) + ":1";
    }
    function ratioOf(entry) { return entry.info.width / entry.info.height; }
    function usable(entry) { return isImage(entry.file) && entry.info && entry.info.ok; }

    // the shape the other carousel photos must have: the first item's (Instagram crops to it)
    function carouselShape() {
      var first = entries[0];
      if (!first || !usable(first)) { return null; }
      var r = ratioOf(first);
      if (r < editor.FEED_MIN - 0.01 || r > editor.FEED_MAX + 0.01) { return null; }
      for (var i = 0; i < PRESETS.length; i++) {
        if (Math.abs(r - PRESETS[i][1]) < 0.012) { return {key: PRESETS[i][0], ratio: PRESETS[i][1], label: PRESETS[i][0]}; }
      }
      return {key: "match", ratio: r, label: ratioLabel(first.info.width, first.info.height)};
    }

    // what Instagram needs from this photo before it can be posted; null when it's fine
    function requirement(entry, kind, index) {
      if (!usable(entry) || kind === "reel") { return null; }
      var r = ratioOf(entry), label = ratioLabel(entry.info.width, entry.info.height);
      if (kind === "story") {
        return Math.abs(r - 9 / 16) > 0.02 ? {aspects: ["9:16"], aspect: "9:16",
          text: "Stories are shown at 9:16, so the rest of this " + label + " photo would be cut off. Choose what's shown."} : null;
      }
      if (r < editor.FEED_MIN - 0.01 || r > editor.FEED_MAX + 0.01) {
        return {aspects: feedAspects(kind, index), aspect: r < 1 ? "4:5" : "1.91:1",
                text: "Instagram doesn't take " + label + " photos in the feed (only 4:5 to 1.91:1). Choose the crop."};
      }
      if (kind === "carousel" && index > 0) {
        var shape = carouselShape();
        if (shape && Math.abs(shape.ratio - r) > 0.02) {
          return {aspects: feedAspects(kind, index), aspect: shape.key, match: shape,
                  text: "Instagram crops every carousel photo to the first one's shape (" + shape.label + "). Choose the crop."};
        }
      }
      return null;
    }
    function feedAspects(kind, index) {
      var shape = kind === "carousel" && index > 0 ? carouselShape() : null;
      if (shape) { return shape.key === "match" ? ["match"] : [shape.key]; }
      return ["original", "1:1", "4:5", "1.91:1"];
    }
    function editOptions(entry, kind, index) {
      var need = requirement(entry, kind, index);
      if (kind === "story") { return {aspects: ["9:16"], aspect: "9:16", notice: need && need.text}; }
      var shape = kind === "carousel" && index > 0 ? carouselShape() : null;
      return {aspects: feedAspects(kind, index), aspect: shape ? shape.key : null, feed: true,
              match: shape && shape.key === "match" ? shape : null, notice: need && need.text};
    }

    function syncInput() {
      var dt = new DataTransfer();
      entries.forEach(function (e) { dt.items.add(e.file); });
      fileInput.files = dt.files;
    }

    function button(label, cls, onclick) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "small " + (cls === undefined ? "secondary" : cls);
      b.textContent = label;
      b.addEventListener("click", onclick);
      return b;
    }

    function renderFiles() {
      list.textContent = "";
      var kind = currentKind();
      entries.forEach(function (entry, i) {
        var need = requirement(entry, kind, i);
        var row = document.createElement("div");
        row.className = "file-item" + (need ? " needs-crop" : "");
        var preview;
        if (isImage(entry.file) && entry.info && entry.info.ok) {
          if (!entry.url) { entry.url = URL.createObjectURL(entry.state ? entry.file : entry.source); }
          preview = document.createElement("img");
          preview.alt = "";
          preview.src = entry.url;
        } else {
          preview = document.createElement("span");
          preview.className = "ph";
          preview.textContent = entry.file.type.indexOf("video/") === 0 ? "video" : (isImage(entry.file) ? "photo" : "file");
        }
        row.appendChild(preview);
        var body = document.createElement("div");
        body.className = "file-body";
        var name = document.createElement("div");
        name.className = "name";
        var shape = usable(entry) ? " · " + ratioLabel(entry.info.width, entry.info.height) + " · " +
          entry.info.width + "×" + entry.info.height : "";
        name.textContent = (i + 1) + ". " + entry.file.name + " · " + (entry.file.size / 1048576).toFixed(1) + " MB" + shape;
        if (entry.state) {
          var tag = document.createElement("span");
          tag.className = "tag";
          tag.textContent = "edited";
          name.appendChild(document.createTextNode(" "));
          name.appendChild(tag);
        }
        body.appendChild(name);
        var noteText = need ? need.text : null;
        if (isImage(entry.file) && !entry.info) { noteText = "Opening the photo..."; }
        if (entry.info && !entry.info.ok) { noteText = entry.info.error || "This photo couldn't be opened for editing."; }
        if (noteText) {
          var note = document.createElement("div");
          note.className = "small " + (need ? "warn-text" : "muted");
          note.textContent = noteText;
          body.appendChild(note);
        }
        var actions = document.createElement("div");
        actions.className = "file-actions";
        if (canEdit && usable(entry) && kind !== "reel") {
          actions.appendChild(button(need ? "Choose crop" : (entry.state ? "Edit again" : "Edit"), need ? "" : "secondary",
                                     function () { edit(i); }));
          if (entry.state) {
            actions.appendChild(button("Undo edits", "secondary", function () {
              if (entry.url) { URL.revokeObjectURL(entry.url); entry.url = null; }
              entry.file = entry.original; entry.state = null; entry.info = entry.originalInfo;
              syncInput(); renderFiles();
            }));
          }
        }
        if (canEdit && kind === "carousel" && entries.length > 1) {
          if (i > 0) { actions.appendChild(button("Move up", "secondary", function () { move(i, -1); })); }
          if (i < entries.length - 1) { actions.appendChild(button("Move down", "secondary", function () { move(i, 1); })); }
        }
        if (canEdit) {
          actions.appendChild(button("Remove", "secondary", function () {
            if (entry.url) { URL.revokeObjectURL(entry.url); }
            entries.splice(i, 1); syncInput(); renderFiles();
          }));
        }
        if (actions.childNodes.length) { body.appendChild(actions); }
        var alt = document.createElement("input");
        alt.name = "alt_text";
        alt.maxLength = 1000;
        alt.value = entry.alt || "";
        alt.addEventListener("input", function () { entry.alt = alt.value; });
        alt.placeholder = isImage(entry.file) ? "Alt text: describe the image for people using screen readers (optional)" : "";
        if (!isImage(entry.file) || kind === "reel" || kind === "story") { alt.type = "hidden"; }
        body.appendChild(alt);
        row.appendChild(body);
        list.appendChild(row);
      });
      renderCover();
      updateGate();
    }

    function move(i, step) {
      var entry = entries.splice(i, 1)[0];
      entries.splice(i + step, 0, entry);
      syncInput(); renderFiles();
    }

    function edit(i) {
      var entry = entries[i];
      var options = editOptions(entry, currentKind(), i);
      options.state = entry.state;
      return editor.open(entry.source, options)
        .then(function (result) {
          if (!result) { return false; }
          if (entry.url) { URL.revokeObjectURL(entry.url); entry.url = null; }
          entry.file = result.file;
          entry.state = result.state;
          entry.info = {ok: true, width: result.width, height: result.height};
          syncInput(); renderFiles();
          return true;
        })
        .catch(function () { window.alert("This photo couldn't be opened for editing."); return false; });
    }

    // a photo this browser can't open (HEIC outside Safari): ask the portal for a JPEG copy to edit
    function editableCopy(file) {
      var data = new FormData();
      data.append("csrf", csrf);
      data.append("file", file);
      return fetch("/posts/editable", {method: "POST", body: data, credentials: "same-origin"}).then(function (r) {
        if (!r.ok) { throw new Error("convert"); }
        return r.blob();
      }).then(function (blob) {
        return new File([blob], file.name.replace(/\.[^.]+$/, "") + ".jpg", {type: "image/jpeg"});
      });
    }

    function probe(entry) {
      if (!editor || !isImage(entry.file)) { return Promise.resolve(); }
      return editor.probe(entry.source).then(function (info) {
        if (info.ok || !canEdit) { return info; }
        if (!isHeic(entry.file)) { return {ok: false, error: "This browser can't open this photo."}; }
        return editableCopy(entry.file).then(function (copy) {
          entry.source = copy;
          return editor.probe(copy);
        }).catch(function () { return {ok: false, error: "This photo couldn't be opened for editing."}; });
      }).then(function (info) {
        if (entries.indexOf(entry) < 0) { return; }
        entry.info = info; entry.originalInfo = info; renderFiles();
      });
    }

    fileInput.addEventListener("change", function () {
      entries.forEach(function (e) { if (e.url) { URL.revokeObjectURL(e.url); } });
      entries = Array.prototype.map.call(fileInput.files || [], function (f) {
        return {original: f, source: f, file: f, state: null, info: null, originalInfo: null, alt: "", url: null};
      });
      renderFiles();
      entries.forEach(probe);
    });

    // reel cover: optional image, shown at 9:16
    var coverInput = form.querySelector("[data-cover-input]");
    var coverBox = form.querySelector("[data-cover-edit]");
    var cover = null;
    function coverNeed() {
      if (!cover || !cover.info || !cover.info.ok || currentKind() !== "reel") { return null; }
      return Math.abs(cover.info.width / cover.info.height - 9 / 16) > 0.02 ?
        "Reel covers are shown at 9:16, so the rest would be cut off. Choose what's shown." : null;
    }
    function editCover() {
      return editor.open(cover.source, {aspects: ["9:16"], aspect: "9:16", state: cover.state, notice: coverNeed()})
        .then(function (result) {
          if (!result) { return false; }
          cover.file = result.file; cover.state = result.state;
          cover.info = {ok: true, width: result.width, height: result.height};
          var dt = new DataTransfer(); dt.items.add(cover.file); coverInput.files = dt.files;
          renderCover(); updateGate();
          return true;
        });
    }
    function renderCover() {
      if (!coverBox) { return; }
      coverBox.textContent = "";
      if (!cover || !cover.info || !canEdit) { return; }
      var span = document.createElement("span");
      if (!cover.info.ok) {
        span.className = "small muted";
        span.textContent = cover.info.error || "This cover couldn't be opened for editing.";
        coverBox.appendChild(span);
        return;
      }
      var need = coverNeed();
      span.className = "small " + (need ? "warn-text" : "muted");
      span.textContent = (need ? need + " " : "") + ratioLabel(cover.info.width, cover.info.height) + " · " +
        cover.info.width + "×" + cover.info.height + (cover.state ? " · edited" : "");
      coverBox.appendChild(span);
      coverBox.appendChild(button(need ? "Choose crop" : (cover.state ? "Edit again" : "Edit cover"), need ? "" : "secondary", editCover));
    }
    if (coverInput && coverBox && editor) {
      coverInput.addEventListener("change", function () {
        var f = coverInput.files && coverInput.files[0];
        cover = f ? {original: f, source: f, file: f, state: null, info: null} : null;
        renderCover();
        if (!cover) { updateGate(); return; }
        var mine = cover;
        editor.probe(f).then(function (info) {
          if (info.ok || !isHeic(f) || !canEdit) { return info; }
          return editableCopy(f).then(function (copy) { mine.source = copy; return editor.probe(copy); })
            .catch(function () { return {ok: false}; });
        }).then(function (info) { if (cover === mine) { cover.info = info; renderCover(); updateGate(); } });
      });
    }

    // Save is held back until every photo has the shape Instagram will show
    function pendingCrops() {
      var kind = currentKind(), todo = [];
      entries.forEach(function (entry, i) { if (requirement(entry, kind, i)) { todo.push(i); } });
      return {photos: todo, cover: !!coverNeed()};
    }
    function updateGate(message) {
      if (!gate) { return; }
      var todo = pendingCrops(), n = todo.photos.length + (todo.cover ? 1 : 0);
      var text = n ? (n === 1 ? "One photo needs a crop before posting - Instagram would reject or cut it. " +
        "Use Choose crop, or press Save to do it now." : n + " photos need a crop before posting - Instagram would " +
        "reject or cut them. Use Choose crop, or press Save to go through them.") : (message || "");
      gate.textContent = text;
      gate.className = "crop-gate" + (text ? (n ? " flash warn" : " flash") : " hidden");
    }
    function cropNext() {
      var todo = pendingCrops();
      if (todo.photos.length) {
        return edit(todo.photos[0]).then(function (done) { return done ? cropNext() : false; });
      }
      if (todo.cover) { return editCover().then(function (done) { return done ? cropNext() : false; }); }
      updateGate("All photos fit now - press Save again to upload.");
      return Promise.resolve(true);
    }

    var kindInputs = form.querySelectorAll("input[name=kind]");
    function applyKind() {
      var kind = currentKind();
      form.querySelectorAll("[data-kinds]").forEach(function (block) {
        var show = block.getAttribute("data-kinds").split(" ").indexOf(kind) >= 0;
        block.classList.toggle("hidden", !show);
      });
      fileInput.multiple = kind === "carousel";
      renderFiles();
    }
    kindInputs.forEach(function (input) { input.addEventListener("change", applyKind); });

    // keep the schedule radio in sync with the date field
    var when = form.querySelector("input[name=scheduled_local]");
    if (when) {
      when.addEventListener("focus", function () {
        var radio = form.querySelector("input[name=when][value=schedule]");
        if (radio) { radio.checked = true; }
      });
    }
    form.addEventListener("submit", function (event) {
      if (canEdit) {
        var opening = entries.some(function (e) { return isImage(e.file) && !e.info; }) || (cover && !cover.info);
        if (opening) {
          event.preventDefault();
          updateGate("Still opening the photos - press Save again in a moment.");
          return;
        }
        var todo = pendingCrops();
        if (todo.photos.length || todo.cover) {
          event.preventDefault();
          cropNext();
          return;
        }
      }
      var submit = form.querySelector("button[type=submit]");
      if (submit) {
        setTimeout(function () { submit.disabled = true; submit.textContent = submit.getAttribute("data-busy-label") || "Saving..."; }, 0);
      }
    });
    if (fileInput.files && fileInput.files.length) { fileInput.dispatchEvent(new Event("change")); }
    if (coverInput && coverInput.files && coverInput.files.length) { coverInput.dispatchEvent(new Event("change")); }
    applyKind();
  }
})();
