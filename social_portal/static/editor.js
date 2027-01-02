// Photo editor for the new-post page: crop to Instagram's shapes, rotate / straighten / flip,
// adjustments and filters, and text. Everything happens in the browser; the result is a JPEG
// that replaces the chosen file before the form is sent.
//
//   PhotoEditor.open(file, {aspects: [...], aspect: "4:5", feed: true, state: previous,
//                           match: {ratio: 1.5, label: "3:2"}, notice: "why a crop is needed"})
//     -> Promise<{file, width, height, state} | null>
(function () {
  "use strict";

  const FEED_MIN = 0.8, FEED_MAX = 1.91;
  const ASPECTS = {
    "1:1": 1, "4:5": 0.8, "1.91:1": 1.91, "9:16": 9 / 16,
  };
  const ASPECT_LABELS = {original: "Original", "1:1": "Square", "4:5": "Portrait", "1.91:1": "Landscape", "9:16": "Story"};
  const ADJUST = [
    ["brightness", "Brightness", -100, 100], ["contrast", "Contrast", -100, 100],
    ["saturation", "Saturation", -100, 100], ["warmth", "Warmth", -100, 100],
    ["fade", "Fade", 0, 100], ["vignette", "Vignette", 0, 100],
  ];
  const FILTERS = [
    ["none", "Original", {}],
    ["vivid", "Vivid", {saturation: 35, contrast: 15}],
    ["warm", "Warm", {warmth: 35, saturation: 10, brightness: 5}],
    ["cool", "Cool", {warmth: -35, contrast: 5, brightness: 3}],
    ["soft", "Soft", {fade: 30, contrast: -12, brightness: 8, saturation: -5}],
    ["film", "Film", {fade: 22, warmth: 12, saturation: -18, contrast: 8, tint: [4, 6, -6]}],
    ["dramatic", "Dramatic", {contrast: 35, saturation: -12, vignette: 45, brightness: -6}],
    ["sepia", "Sepia", {saturation: -100, contrast: 5, tint: [38, 14, -26]}],
    ["mono", "Mono", {saturation: -100, contrast: 10}],
    ["noir", "Noir", {saturation: -100, contrast: 45, vignette: 50, brightness: -6}],
  ];
  const FONTS = [
    ["classic", "Classic", "600 {s}px -apple-system, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif"],
    ["modern", "Modern", "800 {s}px 'Helvetica Neue', Helvetica, Arial, sans-serif"],
    ["serif", "Serif", "600 {s}px Georgia, 'Times New Roman', serif"],
    ["typewriter", "Typewriter", "600 {s}px 'Courier New', Courier, monospace"],
    ["strong", "Strong", "400 {s}px Impact, 'Arial Black', 'Helvetica Neue', sans-serif"],
  ];
  const COLORS = ["#ffffff", "#000000", "#ff3b5c", "#ff9500", "#ffcc00", "#34c759", "#00c7be", "#0a84ff",
                  "#af52de", "#ff2d92"];
  const TEXT_STYLES = [["plain", "Plain"], ["shadow", "Shadow"], ["outline", "Outline"], ["box", "Box"],
                       ["soft", "Soft box"]];
  const MAX_WIDTH = {default: 1440, "9:16": 1080};
  const PREVIEW_SOURCE_MAX = 1800;

  // --- small DOM helpers ---------------------------------------------------------------
  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    Object.entries(attrs || {}).forEach(([key, value]) => {
      if (value === null || value === undefined || value === false) { return; }
      if (key === "text") { node.textContent = value; }
      else if (key === "class") { node.className = value; }
      else if (key.startsWith("on")) { node.addEventListener(key.slice(2), value); }
      else { node.setAttribute(key, value === true ? "" : value); }
    });
    (children || []).forEach((child) => { if (child) { node.appendChild(child); } });
    return node;
  }
  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
  function deg(d) { return d * Math.PI / 180; }

  function loadImage(file) {
    return new Promise((resolve, reject) => {
      const url = URL.createObjectURL(file);
      const img = new Image();
      img.decoding = "async";
      img.onload = () => resolve({img, url});
      img.onerror = () => { URL.revokeObjectURL(url); reject(new Error("can't open")); };
      img.src = url;
    });
  }

  // Can this browser open the file? (Chrome and Firefox can't open HEIC photos.)
  async function probe(file) {
    try {
      const {img, url} = await loadImage(file);
      URL.revokeObjectURL(url);
      return {ok: true, width: img.naturalWidth, height: img.naturalHeight};
    } catch (e) {
      return {ok: false};
    }
  }

  function defaultState() {
    return {
      aspectKey: null, zoom: 1, panX: 0, panY: 0, rotate: 0, flip: false, straighten: 0,
      adjust: {brightness: 0, contrast: 0, saturation: 0, warmth: 0, fade: 0, vignette: 0},
      filter: "none", strength: 100, texts: [],
    };
  }
  function clone(state) { return JSON.parse(JSON.stringify(state)); }

  // --- pixel work ------------------------------------------------------------------------
  function effectiveParams(state) {
    const preset = (FILTERS.find((f) => f[0] === state.filter) || FILTERS[0])[2];
    const k = state.strength / 100;
    const p = {};
    ADJUST.forEach(([key]) => { p[key] = (state.adjust[key] || 0) + (preset[key] || 0) * k; });
    p.tint = (preset.tint || [0, 0, 0]).map((v) => v * k);
    return p;
  }

  function isIdentity(p) {
    return ADJUST.every(([key]) => Math.abs(p[key]) < 0.01) && p.tint.every((v) => Math.abs(v) < 0.01);
  }

  function applyAdjustments(ctx, width, height, state) {
    const p = effectiveParams(state);
    if (isIdentity(p)) { return; }
    const image = ctx.getImageData(0, 0, width, height);
    const data = image.data;
    // per-channel curve: warmth shift, brightness, contrast
    const b = clamp(p.brightness, -100, 100) / 100;
    const c = clamp(p.contrast, -100, 100) / 100;
    const contrast = c >= 0 ? 1 + c * 1.2 : 1 + c * 0.85;
    const warm = clamp(p.warmth, -100, 100) * 0.35;
    const curve = (v) => {
      v = b >= 0 ? v + (255 - v) * b * 0.55 : v + v * b * 0.55;
      v = (v - 128) * contrast + 128;
      return clamp(v, 0, 255);
    };
    const lutR = new Float32Array(256), lutG = new Float32Array(256), lutB = new Float32Array(256);
    for (let i = 0; i < 256; i++) {
      lutR[i] = curve(clamp(i + warm, 0, 255));
      lutG[i] = curve(clamp(i + warm * 0.2, 0, 255));
      lutB[i] = curve(clamp(i - warm, 0, 255));
    }
    const sat = 1 + clamp(p.saturation, -100, 100) / 100 * (p.saturation > 0 ? 0.9 : 1);
    const fade = clamp(p.fade, 0, 100) / 100;
    const black = fade * 70, range = (255 - black - fade * 15) / 255;
    const [tr, tg, tb] = p.tint;
    const vig = clamp(p.vignette, 0, 100) / 100 * 0.75;
    const cx = width / 2, cy = height / 2;
    const norm = 1 / Math.sqrt(cx * cx + cy * cy);
    for (let y = 0; y < height; y++) {
      const dy = (y - cy);
      let row = y * width * 4;
      for (let x = 0; x < width; x++, row += 4) {
        let r = lutR[data[row]], g = lutG[data[row + 1]], bl = lutB[data[row + 2]];
        if (sat !== 1) {
          const lum = 0.2126 * r + 0.7152 * g + 0.0722 * bl;
          r = lum + (r - lum) * sat; g = lum + (g - lum) * sat; bl = lum + (bl - lum) * sat;
        }
        r += tr; g += tg; bl += tb;
        if (fade) { r = black + r * range; g = black + g * range; bl = black + bl * range; }
        if (vig) {
          const dx = x - cx;
          const d = Math.sqrt(dx * dx + dy * dy) * norm;           // 0 centre .. 1 corner
          const t = clamp((d - 0.45) / 0.55, 0, 1);
          const f = 1 - vig * t * t * (3 - 2 * t);
          r *= f; g *= f; bl *= f;
        }
        data[row] = r; data[row + 1] = g; data[row + 2] = bl;   // Uint8ClampedArray clamps
      }
    }
    ctx.putImageData(image, 0, 0);
  }

  // --- geometry --------------------------------------------------------------------------
  function sourceSize(img, state) {
    const w = img.naturalWidth || img.width, h = img.naturalHeight || img.height;
    return state.rotate % 180 ? [h, w] : [w, h];
  }

  function aspectOf(key, img, state) {
    if (key && ASPECTS[key]) { return ASPECTS[key]; }
    if (key === "match" && state.customRatio) { return state.customRatio; }
    const [w, h] = sourceSize(img, state);
    return w / h;
  }

  function outputSize(img, state) {
    const ratio = aspectOf(state.aspectKey, img, state);
    const [sw, sh] = sourceSize(img, state);
    // source pixels across the frame (for a frame 1 px wide the scale is output px per source px)
    const visible = 1 / (coverScale(sw, sh, ratio, 1, state.straighten).scale * state.zoom);
    const maxW = MAX_WIDTH[state.aspectKey] || MAX_WIDTH.default;
    const width = Math.max(320, Math.min(maxW, Math.round(visible)));
    return [width, Math.round(width / ratio)];
  }

  // scale (output px per source px) so the straightened source covers a W x H frame
  function coverScale(sw, sh, ratio, width, angle) {
    const W = width, H = width / ratio;
    const a = Math.abs(deg(angle)), cos = Math.cos(a), sin = Math.sin(a);
    const ex = (W * cos + H * sin), ey = (W * sin + H * cos);
    return {scale: Math.max(ex / sw, ey / sh), ex: ex / 2, ey: ey / 2};
  }

  function clampPan(img, state, W, H) {
    const [sw, sh] = sourceSize(img, state);
    const cover = coverScale(sw, sh, W / H, W, state.straighten);
    const s = cover.scale * state.zoom;
    const limX = Math.max(0, sw * s / 2 - cover.ex), limY = Math.max(0, sh * s / 2 - cover.ey);
    state.panX = clamp(state.panX, -limX / W, limX / W);
    state.panY = clamp(state.panY, -limY / H, limY / H);
  }

  // draw the framed photo into ctx, which is W x H output pixels (times `k` for previews)
  function drawPhoto(ctx, img, state, W, H, k) {
    const [sw, sh] = sourceSize(img.full || img, state);
    const cover = coverScale(sw, sh, W / H, W, state.straighten);
    const s = cover.scale * state.zoom;
    const source = img.preview || img;
    const sourceScale = (img.full ? (img.full.naturalWidth || img.full.width) : (source.naturalWidth || source.width)) /
      (source.naturalWidth || source.width);
    ctx.save();
    ctx.scale(k, k);
    ctx.fillStyle = "#000";
    ctx.fillRect(0, 0, W, H);
    ctx.imageSmoothingEnabled = true;
    ctx.imageSmoothingQuality = "high";
    ctx.translate(W / 2, H / 2);
    ctx.rotate(deg(state.straighten));
    ctx.translate(state.panX * W, state.panY * H);
    ctx.scale(s * sourceScale * (state.flip ? -1 : 1), s * sourceScale);
    ctx.rotate(deg(state.rotate));
    const w = source.naturalWidth || source.width, h = source.naturalHeight || source.height;
    ctx.drawImage(source, -w / 2, -h / 2, w, h);
    ctx.restore();
  }

  // --- text ----------------------------------------------------------------------------------
  function fontFor(layer, px) {
    const spec = (FONTS.find((f) => f[0] === layer.font) || FONTS[0])[2];
    return spec.replace("{s}", Math.max(4, Math.round(px)));
  }
  function contrastColor(hex) {
    const v = parseInt(hex.slice(1), 16);
    const r = (v >> 16) & 255, g = (v >> 8) & 255, b = v & 255;
    return 0.299 * r + 0.587 * g + 0.114 * b > 160 ? "#000000" : "#ffffff";
  }

  // returns the layer's box in output pixels
  function drawText(ctx, layer, W, H, k) {
    const lines = (layer.text || "").split("\n");
    const px = layer.size / 100 * W;
    ctx.save();
    ctx.scale(k, k);
    ctx.font = fontFor(layer, px);
    ctx.textBaseline = "middle";
    const lineH = px * 1.22;
    const widths = lines.map((line) => ctx.measureText(line || " ").width);
    const maxW = Math.max(...widths, px * 0.5);
    const totalH = lineH * lines.length;
    const cx = layer.x * W, cy = layer.y * H;
    const left = cx - maxW / 2, top = cy - totalH / 2;
    const pad = px * 0.28;
    lines.forEach((line, i) => {
      const w = widths[i];
      const x = layer.align === "left" ? left : layer.align === "right" ? left + maxW - w : cx - w / 2;
      const y = top + lineH * (i + 0.5);
      if ((layer.style === "box" || layer.style === "soft") && line.trim()) {
        ctx.fillStyle = layer.style === "box" ? layer.color : "rgba(0, 0, 0, 0.55)";
        roundRect(ctx, x - pad, y - lineH / 2, w + pad * 2, lineH, pad * 0.9);
        ctx.fill();
      }
      ctx.fillStyle = layer.style === "box" ? contrastColor(layer.color) : layer.color;
      if (layer.style === "shadow") {
        ctx.shadowColor = "rgba(0, 0, 0, 0.6)"; ctx.shadowBlur = px * 0.25; ctx.shadowOffsetY = px * 0.06;
      }
      if (layer.style === "outline") {
        ctx.lineJoin = "round"; ctx.lineWidth = Math.max(2, px * 0.12);
        ctx.strokeStyle = contrastColor(layer.color);
        ctx.strokeText(line, x, y);
      }
      ctx.fillText(line, x, y);
      ctx.shadowColor = "transparent";
    });
    ctx.restore();
    return {x: left - pad, y: top - pad * 0.5, w: maxW + pad * 2, h: totalH + pad};
  }

  function roundRect(ctx, x, y, w, h, r) {
    r = Math.min(r, h / 2, w / 2);
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.arcTo(x + w, y, x + w, y + h, r);
    ctx.arcTo(x + w, y + h, x, y + h, r);
    ctx.arcTo(x, y + h, x, y, r);
    ctx.arcTo(x, y, x + w, y, r);
    ctx.closePath();
  }

  // --- rendering the final file --------------------------------------------------------------
  function render(img, state, W, H, k, canvas) {
    canvas.width = Math.max(1, Math.round(W * k));
    canvas.height = Math.max(1, Math.round(H * k));
    const ctx = canvas.getContext("2d", {willReadFrequently: true});
    drawPhoto(ctx, img, state, W, H, k);
    applyAdjustments(ctx, canvas.width, canvas.height, state);
    return state.texts.map((layer) => drawText(ctx, layer, W, H, k));
  }

  function toBlob(canvas, quality) {
    return new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", quality));
  }

  async function exportFile(img, state, name) {
    const [W, H] = outputSize(img, state);
    const canvas = document.createElement("canvas");
    render({full: img, preview: img}, state, W, H, 1, canvas);
    let blob = await toBlob(canvas, 0.92);
    if (blob && blob.size > 7.5 * 1024 * 1024) { blob = await toBlob(canvas, 0.82); }
    if (!blob) { throw new Error("this browser couldn't save the picture"); }
    const base = (name || "photo").replace(/\.[^.]+$/, "").replace(/-edited$/, "");
    return {file: new File([blob], base + "-edited.jpg", {type: "image/jpeg", lastModified: Date.now()}),
            width: W, height: H};
  }

  function downscaled(img) {
    const w = img.naturalWidth, h = img.naturalHeight;
    const f = Math.min(1, PREVIEW_SOURCE_MAX / Math.max(w, h));
    if (f >= 1) { return img; }
    const canvas = document.createElement("canvas");
    canvas.width = Math.round(w * f); canvas.height = Math.round(h * f);
    const ctx = canvas.getContext("2d");
    ctx.imageSmoothingQuality = "high";
    ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
    return canvas;
  }

  // --- the dialog -------------------------------------------------------------------------------
  function open(file, options) {
    options = options || {};
    return loadImage(file).then(({img, url}) => new Promise((resolve) => {
      const editor = new Editor(img, file, options, (result) => {
        URL.revokeObjectURL(url);
        resolve(result);
      });
      editor.show();
    }));
  }

  class Editor {
    constructor(img, file, options, done) {
      this.img = img;
      this.preview = downscaled(img);
      this.file = file;
      this.done = done;
      this.aspects = options.aspects || ["original", "1:1", "4:5", "1.91:1"];
      this.state = options.state ? clone(options.state) : defaultState();
      this.matchLabel = options.match ? options.match.label : "";
      if (options.match) { this.state.customRatio = options.match.ratio; }
      this.notice = options.notice || "";
      const [sw, sh] = sourceSize(img, this.state);
      const natural = sw / sh;
      this.feed = !!options.feed;
      this.originalAllowed = !this.feed || (natural >= FEED_MIN - 0.01 && natural <= FEED_MAX + 0.01);
      if (!this.state.aspectKey || !this.aspects.includes(this.state.aspectKey) ||
          (this.state.aspectKey === "original" && !this.originalAllowed)) {
        this.state.aspectKey = this.pickAspect(options.aspect, natural);
      }
      this.tab = "crop";
      this.selected = this.state.texts.length ? this.state.texts[0].id : null;
      this.boxes = [];
      this.pending = false;
      this.build();
    }

    pickAspect(preferred, natural) {
      if (preferred && this.aspects.includes(preferred) && (preferred !== "original" || this.originalAllowed)) {
        return preferred;
      }
      if (!this.feed) { return this.aspects[0]; }            // stories and covers: 9:16 first
      if (this.aspects.includes("original") && this.originalAllowed) { return "original"; }
      if (this.aspects.length === 1) { return this.aspects[0]; }
      if (natural < 0.95 && this.aspects.includes("4:5")) { return "4:5"; }
      if (natural > 1.3 && this.aspects.includes("1.91:1")) { return "1.91:1"; }
      return this.aspects.includes("1:1") ? "1:1" : this.aspects[0];
    }

    build() {
      this.canvas = el("canvas", {class: "ed-canvas", "aria-label": "Preview"});
      this.stage = el("div", {class: "ed-stage"}, [this.canvas]);
      this.panel = el("div", {class: "ed-panel"});
      this.tabs = el("div", {class: "ed-tabs", role: "tablist"});
      [["crop", "Crop"], ["adjust", "Adjust"], ["filters", "Filters"], ["text", "Text"]].forEach(([key, label]) => {
        this.tabs.appendChild(el("button", {type: "button", role: "tab", "data-tab": key, text: label,
                                            onclick: () => this.setTab(key)}));
      });
      this.body = el("div", {class: "ed-body"});
      if (this.notice) { this.panel.appendChild(el("div", {class: "ed-notice", role: "status", text: this.notice})); }
      this.panel.appendChild(this.tabs);
      this.panel.appendChild(this.body);
      this.info = el("span", {class: "ed-info muted small"});
      const head = el("div", {class: "ed-head"}, [
        el("strong", {text: "Edit photo"}), this.info,
        el("span", {class: "ed-actions"}, [
          el("button", {type: "button", class: "secondary small", text: "Cancel", onclick: () => this.close(null)}),
          el("button", {type: "button", class: "small", text: "Done", onclick: () => this.finish()}),
        ]),
      ]);
      this.dialog = el("dialog", {class: "editor", "aria-label": "Edit photo"}, [
        head, el("div", {class: "ed-main"}, [this.stage, this.panel]),
      ]);
      this.dialog.addEventListener("cancel", (event) => { event.preventDefault(); this.close(null); });
      this.bindPointer();
      window.addEventListener("resize", this.onResize = () => this.draw());
    }

    show() {
      document.body.appendChild(this.dialog);
      if (this.dialog.showModal) { this.dialog.showModal(); } else { this.dialog.setAttribute("open", ""); }
      this.setTab(this.tab);
    }

    close(result) {
      window.removeEventListener("resize", this.onResize);
      if (this.dialog.close) { this.dialog.close(); }
      this.dialog.remove();
      this.done(result);
    }

    async finish() {
      const button = this.dialog.querySelector(".ed-actions button:last-child");
      button.disabled = true;
      button.textContent = "Saving...";
      try {
        const out = await exportFile(this.img, this.state, this.file.name);
        this.close({file: out.file, width: out.width, height: out.height, state: clone(this.state)});
      } catch (e) {
        button.disabled = false;
        button.textContent = "Done";
        window.alert(e.message);
      }
    }

    setTab(tab) {
      this.tab = tab;
      this.tabs.querySelectorAll("button").forEach((b) => b.classList.toggle("on", b.getAttribute("data-tab") === tab));
      this.body.textContent = "";
      ({crop: () => this.cropPanel(), adjust: () => this.adjustPanel(), filters: () => this.filterPanel(),
        text: () => this.textPanel()})[tab]();
      this.stage.classList.toggle("ed-pan", tab === "crop");
      this.draw();
    }

    // panels ---------------------------------------------------------------------------------
    slider(label, min, max, value, step, oninput, format, reset) {
      const out = el("output", {text: format ? format(value) : String(Math.round(value))});
      const input = el("input", {type: "range", min: String(min), max: String(max), step: String(step || 1),
                                 value: String(value)});
      input.addEventListener("input", () => {
        const v = parseFloat(input.value);
        out.textContent = format ? format(v) : String(Math.round(v));
        oninput(v);
        this.draw();
      });
      input.addEventListener("dblclick", () => {
        const v = reset !== undefined ? reset : (min < 0 ? 0 : min);
        input.value = String(v); input.dispatchEvent(new Event("input"));
      });
      return el("label", {class: "ed-slider"}, [el("span", {text: label}), input, out]);
    }

    cropPanel() {
      const shapes = el("div", {class: "ed-chips"});
      this.aspects.forEach((key) => {
        const disabled = key === "original" && !this.originalAllowed;
        const label = key === "match" ? "Same as first photo (" + this.matchLabel + ")" :
          ASPECT_LABELS[key] + (key !== "original" ? " " + key : "");
        const chip = el("button", {type: "button", class: "chip" + (this.state.aspectKey === key ? " on" : ""),
                                   disabled, text: label,
                                   title: disabled ? "This photo's shape isn't allowed in the feed" : null,
                                   onclick: () => { this.state.aspectKey = key; this.state.panX = this.state.panY = 0;
                                                    this.setTab("crop"); }});
        shapes.appendChild(chip);
      });
      const tools = el("div", {class: "ed-row"}, [
        el("button", {type: "button", class: "secondary small", text: "Rotate left",
                      onclick: () => { this.state.rotate = (this.state.rotate + 270) % 360; this.resetFrame(); }}),
        el("button", {type: "button", class: "secondary small", text: "Rotate right",
                      onclick: () => { this.state.rotate = (this.state.rotate + 90) % 360; this.resetFrame(); }}),
        el("button", {type: "button", class: "secondary small", text: "Flip",
                      onclick: () => { this.state.flip = !this.state.flip; this.draw(); }}),
      ]);
      this.body.append(
        el("p", {class: "ed-label", text: "Shape"}), shapes,
        this.slider("Zoom", 1, 4, this.state.zoom, 0.01, (v) => { this.state.zoom = v; }, (v) => v.toFixed(2) + "x"),
        this.slider("Straighten", -20, 20, this.state.straighten, 0.5, (v) => { this.state.straighten = v; },
                    (v) => v.toFixed(1) + "°"),
        tools,
        el("p", {class: "muted small", text: "Drag the photo to move it in the frame. Double-click a slider to reset it."}),
      );
    }

    resetFrame() { this.state.panX = this.state.panY = 0; this.setTab("crop"); }

    adjustPanel() {
      ADJUST.forEach(([key, label, min, max]) => {
        this.body.appendChild(this.slider(label, min, max, this.state.adjust[key], 1,
                                          (v) => { this.state.adjust[key] = v; }));
      });
      this.body.appendChild(el("button", {type: "button", class: "secondary small", text: "Reset adjustments",
        onclick: () => { ADJUST.forEach(([key]) => { this.state.adjust[key] = 0; }); this.setTab("adjust"); }}));
    }

    filterPanel() {
      const grid = el("div", {class: "ed-filters"});
      const small = document.createElement("canvas");
      const [W, H] = this.frameSize();
      const k = 96 / Math.max(W, H);
      FILTERS.forEach(([key, label]) => {
        const trial = Object.assign(clone(this.state), {filter: key, strength: 100, texts: []});
        render({full: this.img, preview: this.preview}, trial, W, H, k, small);
        const picture = el("img", {alt: "", src: small.toDataURL("image/jpeg", 0.8)});
        grid.appendChild(el("button", {type: "button", class: "ed-filter" + (this.state.filter === key ? " on" : ""),
                                       onclick: () => { this.state.filter = key; this.setTab("filters"); }},
                                      [picture, el("span", {text: label})]));
      });
      this.body.append(grid, this.slider("Strength", 0, 100, this.state.strength, 1,
                                         (v) => { this.state.strength = v; }, null, 100));
    }

    textPanel() {
      const add = el("button", {type: "button", class: "small", text: "Add text", onclick: () => {
        const layer = {id: Date.now().toString(36), text: "Your text", font: "classic", size: 7, color: "#ffffff",
                       align: "center", style: "shadow", x: 0.5, y: 0.5 + 0.08 * (this.state.texts.length % 4)};
        this.state.texts.push(layer);
        this.selected = layer.id;
        this.setTab("text");
        const area = this.body.querySelector("textarea");
        if (area) { area.focus(); area.select(); }
      }});
      this.body.appendChild(el("div", {class: "ed-row"}, [add]));
      const layer = this.state.texts.find((t) => t.id === this.selected);
      if (!layer) {
        this.body.appendChild(el("p", {class: "muted small", text: this.state.texts.length ?
          "Tap a text on the photo to change it." : "Add text, then drag it where you want it. Emoji work too."}));
        return;
      }
      const area = el("textarea", {rows: "3", "aria-label": "Text"});
      area.value = layer.text;
      area.addEventListener("input", () => { layer.text = area.value; this.draw(); });
      const fonts = el("div", {class: "ed-chips"});
      FONTS.forEach(([key, label]) => fonts.appendChild(el("button", {type: "button",
        class: "chip font-" + key + (layer.font === key ? " on" : ""), text: label,
        onclick: () => { layer.font = key; this.setTab("text"); }})));
      const colors = el("div", {class: "ed-swatches"});
      COLORS.forEach((c) => {
        const swatch = el("button", {type: "button", class: "swatch" + (layer.color === c ? " on" : ""),
                                     "aria-label": "Colour " + c, onclick: () => { layer.color = c; this.setTab("text"); }});
        swatch.style.background = c;
        colors.appendChild(swatch);
      });
      const custom = el("input", {type: "color", value: layer.color, "aria-label": "Any colour"});
      custom.addEventListener("input", () => { layer.color = custom.value; this.draw(); });
      colors.appendChild(custom);
      const styles = el("div", {class: "ed-chips"});
      TEXT_STYLES.forEach(([key, label]) => styles.appendChild(el("button", {type: "button",
        class: "chip" + (layer.style === key ? " on" : ""), text: label,
        onclick: () => { layer.style = key; this.setTab("text"); }})));
      const align = el("div", {class: "ed-chips"});
      [["left", "Left"], ["center", "Centre"], ["right", "Right"]].forEach(([key, label]) => align.appendChild(
        el("button", {type: "button", class: "chip" + (layer.align === key ? " on" : ""), text: label,
                      onclick: () => { layer.align = key; this.setTab("text"); }})));
      this.body.append(
        area,
        el("p", {class: "ed-label", text: "Font"}), fonts,
        this.slider("Size", 2, 20, layer.size, 0.5, (v) => { layer.size = v; }, (v) => v.toFixed(1), 7),
        el("p", {class: "ed-label", text: "Colour"}), colors,
        el("p", {class: "ed-label", text: "Style"}), styles,
        el("p", {class: "ed-label", text: "Lines"}), align,
        el("div", {class: "ed-row"}, [
          el("button", {type: "button", class: "secondary small", text: "Centre it",
                        onclick: () => { layer.x = 0.5; layer.y = 0.5; this.draw(); }}),
          el("button", {type: "button", class: "danger small", text: "Delete text", onclick: () => {
            this.state.texts = this.state.texts.filter((t) => t !== layer);
            this.selected = this.state.texts.length ? this.state.texts[this.state.texts.length - 1].id : null;
            this.setTab("text");
          }}),
        ]),
      );
    }

    // drawing ---------------------------------------------------------------------------------
    frameSize() {
      const ratio = aspectOf(this.state.aspectKey, this.img, this.state);
      return [1000, 1000 / ratio];
    }

    draw() {
      if (this.pending) { return; }
      this.pending = true;
      window.requestAnimationFrame(() => {
        this.pending = false;
        this.drawNow();
      });
    }

    drawNow() {
      const [W, H] = this.frameSize();
      clampPan(this.img, this.state, W, H);
      const room = this.stage.getBoundingClientRect();
      const maxW = Math.max(160, room.width - 16);
      const maxH = Math.max(160, room.height > 40 ? room.height - 16 : window.innerHeight * 0.6);
      const cssW = Math.min(maxW, maxH * W / H), cssH = cssW * H / W;
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const k = cssW * dpr / W;
      this.canvas.style.width = Math.round(cssW) + "px";
      this.canvas.style.height = Math.round(cssH) + "px";
      this.boxes = render({full: this.img, preview: this.preview}, this.state, W, H, k, this.canvas);
      this.scale = {W, H, k, cssW, cssH};
      const ctx = this.canvas.getContext("2d");
      ctx.save();
      ctx.scale(k, k);
      if (this.tab === "crop") {                           // rule of thirds
        ctx.strokeStyle = "rgba(255, 255, 255, 0.45)";
        ctx.lineWidth = 1 / k;
        for (let i = 1; i < 3; i++) {
          ctx.beginPath(); ctx.moveTo(W * i / 3, 0); ctx.lineTo(W * i / 3, H); ctx.stroke();
          ctx.beginPath(); ctx.moveTo(0, H * i / 3); ctx.lineTo(W, H * i / 3); ctx.stroke();
        }
      }
      if (this.tab === "text") {
        this.state.texts.forEach((layer, i) => {
          if (layer.id !== this.selected) { return; }
          const b = this.boxes[i];
          ctx.setLineDash([6 / k, 4 / k]);
          ctx.strokeStyle = "rgba(255, 255, 255, 0.9)";
          ctx.lineWidth = 1.5 / k;
          ctx.strokeRect(b.x, b.y, b.w, b.h);
        });
      }
      ctx.restore();
      const [outW, outH] = outputSize(this.img, this.state);
      const key = this.state.aspectKey === "original" ? "original shape" :
        this.state.aspectKey === "match" ? this.matchLabel : this.state.aspectKey;
      this.info.textContent = key + " · " + outW + " × " + outH + " px";
    }

    // pointer: drag the photo (crop tab) or a text (text tab); pinch or wheel to zoom ----------
    bindPointer() {
      const points = new Map();
      let drag = null, pinch = null;
      const toFrame = (event) => {
        const rect = this.canvas.getBoundingClientRect();
        const {W, H} = this.scale || {W: 1, H: 1};
        return [(event.clientX - rect.left) / rect.width * W, (event.clientY - rect.top) / rect.height * H];
      };
      this.canvas.addEventListener("pointerdown", (event) => {
        this.canvas.setPointerCapture(event.pointerId);
        points.set(event.pointerId, [event.clientX, event.clientY]);
        if (points.size === 2 && this.tab === "crop") {
          const [a, b] = [...points.values()];
          pinch = {dist: Math.hypot(a[0] - b[0], a[1] - b[1]), zoom: this.state.zoom};
          drag = null;
          return;
        }
        const [x, y] = toFrame(event);
        if (this.tab === "text" || this.tab !== "crop") {
          const index = this.boxes.map((b, i) => [b, i]).reverse()
            .find(([b]) => x >= b.x && x <= b.x + b.w && y >= b.y && y <= b.y + b.h);
          if (index) {
            const layer = this.state.texts[index[1]];
            if (this.tab !== "text" || this.selected !== layer.id) { this.selected = layer.id; this.setTab("text"); }
            drag = {mode: "text", layer, x, y, lx: layer.x, ly: layer.y};
          }
          return;
        }
        drag = {mode: "pan", x, y, px: this.state.panX, py: this.state.panY};
      });
      this.canvas.addEventListener("pointermove", (event) => {
        if (!points.has(event.pointerId)) { return; }
        points.set(event.pointerId, [event.clientX, event.clientY]);
        if (pinch && points.size === 2) {
          const [a, b] = [...points.values()];
          this.state.zoom = clamp(pinch.zoom * Math.hypot(a[0] - b[0], a[1] - b[1]) / pinch.dist, 1, 4);
          this.syncZoom();
          this.draw();
          return;
        }
        if (!drag) { return; }
        const [x, y] = toFrame(event);
        const {W, H} = this.scale;
        if (drag.mode === "text") {
          drag.layer.x = clamp(drag.lx + (x - drag.x) / W, 0, 1);
          drag.layer.y = clamp(drag.ly + (y - drag.y) / H, 0, 1);
        } else {
          const a = deg(this.state.straighten), dx = x - drag.x, dy = y - drag.y;
          this.state.panX = drag.px + (dx * Math.cos(a) + dy * Math.sin(a)) / W;
          this.state.panY = drag.py + (-dx * Math.sin(a) + dy * Math.cos(a)) / H;
        }
        this.draw();
      });
      const end = (event) => {
        points.delete(event.pointerId);
        if (points.size < 2) { pinch = null; }
        if (!points.size) { drag = null; }
      };
      this.canvas.addEventListener("pointerup", end);
      this.canvas.addEventListener("pointercancel", end);
      this.canvas.addEventListener("wheel", (event) => {
        if (this.tab !== "crop") { return; }
        event.preventDefault();
        this.state.zoom = clamp(this.state.zoom * Math.exp(-event.deltaY * 0.0015), 1, 4);
        this.syncZoom();
        this.draw();
      }, {passive: false});
    }

    syncZoom() {
      const input = this.body.querySelector("input[type=range]");
      if (this.tab === "crop" && input) {
        input.value = String(this.state.zoom);
        input.parentNode.querySelector("output").textContent = this.state.zoom.toFixed(2) + "x";
      }
    }
  }

  window.PhotoEditor = {open, probe, FEED_MIN, FEED_MAX, ASPECTS};
})();
