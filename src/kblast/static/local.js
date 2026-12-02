"use strict";
// Controller of the Local BLAST Search workspace. One IIFE; every element it owns has an id
// starting with "lb-". Names, headers, qualifiers, paths and error details are untrusted text:
// they are placed with textContent and attribute setters only, never parsed as markup. The page
// holds the current page of each list, never a whole result, and keeps nothing in web storage.
(() => {
  const M = KblastLocalModel;
  const $ = (id) => document.getElementById(id);
  const token = document.querySelector('meta[name="kblast-token"]').content;
  const SVG_NS = "http://www.w3.org/2000/svg";
  const PROPERTIES = new Set(["id", "value", "checked", "disabled", "hidden", "type", "title", "name",
    "placeholder", "tabIndex", "htmlFor", "open"]);
  const VIEWS = ["search", "results", "library"];
  const S = { defs: null, prefs: null, status: null, unavailable: "", library: null, draft: null, view: "search",
    opened: false, loading: false, sending: false, result: null, resultId: null, rv: null, expired: new Set(),
    outcomeKey: undefined, dismissedMessages: null, operationId: null, preview: null, create: null, exp: null, renaming: null,
    lib: { selected: null, offset: 0, filter: "", page: null, sequence: null, gen: 0, sequenceGen: 0 },
    libraryGen: 0, libraryKey: "", closeFloor: 0, closeBusy: false, signatures: {} };
  const cards = {};
  const editors = {};

  // ------------------------------------------------------------------ DOM helpers
  // Redundant FASTA headers keep the original separator on the wire and clipboard.
  const visible = (value) => typeof value === "string" ? value.replaceAll("\u0001", "␁") : value;
  const visibleJson = (data) => JSON.stringify(data, (_, value) => visible(value), 2);
  function el(tag, props, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(props || {})) {
      if (value == null) continue;
      if (key === "class") node.className = value;
      else if (key === "text") node.textContent = visible(value);
      else if (key === "title") node.title = visible(value);
      else if (key === "aria-label") node.setAttribute(key, visible(value));
      else if (key === "data") Object.assign(node.dataset, value);
      else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else if (PROPERTIES.has(key)) node[key] = value;
      else node.setAttribute(key, String(value));
    }
    node.append(...children.flat().filter((child) => child != null && child !== false).map(visible));
    return node;
  }
  function svg(tag, attributes, text) {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, visible(String(value)));
    if (text != null) node.textContent = visible(text);
    return node;
  }
  // Unchanged text is not written again, so a live region is announced once per change.
  const setText = (node, text) => { const value = visible(text); if (node.textContent !== value) node.textContent = value; };
  function note(node, message) { setText(node, message || ""); node.hidden = !message; }
  // True once per change of `value` under `name`: lets poll-driven rendering leave nodes (and
  // the focus inside them) alone when nothing they show has changed.
  function changed(name, value) {
    const signature = JSON.stringify(value);
    if (S.signatures[name] === signature) return false;
    S.signatures[name] = signature;
    return true;
  }
  const debounce = (fn, ms = 250) => { let timer; return (...args) => { clearTimeout(timer); timer = setTimeout(() => fn(...args), ms); }; };
  const active = () => window.kblastWorkspace.active() === "local";
  const facts = (list, rows) => list.replaceChildren(...rows.filter((row) => row && row[1] != null && row[1] !== "")
    .flatMap(([term, value, mono]) => [el("dt", { text: term }), el("dd", { class: mono ? "mono" : null, text: String(value) })]));
  const announce = (message) => { setText($("lb-announce"), message); };
  function notify(message) {
    if (active()) window.toast(visible(message));
  }
  async function copy(text, done) {
    try { await navigator.clipboard.writeText(text); notify(done); }
    catch (_) {
      if (!active()) return;
      const buffer = $("lb-copy-text");
      buffer.value = text;
      openDialog($("lb-copy-dialog"), buffer);
      buffer.select();
    }
  }
  $("lb-copy-dialog").addEventListener("close", () => { $("lb-copy-text").value = ""; });

  // ------------------------------------------------------------------ loopback API
  class ApiError extends Error {
    constructor(status, body) {
      super(body?.error || `Local BLAST request failed (${status}).`);
      this.status = status; this.body = body || {};
    }
  }
  async function request(path, options, query) {
    options.headers = { ...options.headers, "X-Kblast-Token": token };
    const text = query ? "?" + new URLSearchParams(query).toString() : "";
    let response, body = null;
    try { response = await fetch("/api/local/" + path + text, options); }
    catch (_) { throw new ApiError(0, { error: "Kblast did not answer. Check that the app is still running." }); }
    try { body = await response.json(); } catch (_) { /* Non-JSON error page */ }
    if (!response.ok) throw new ApiError(response.status, body);
    return body;
  }
  const get = (path, query) => request(path, {}, query);
  // Routes documented with "(no body)" get none; the rest get a JSON object.
  const post = (path, body) => request(path, body === undefined ? { method: "POST" }
    : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const failure = (error) => error.body?.busy ? M.busyMessage(error.body.busy) : error.message;

  // ------------------------------------------------------------------ dialogs
  const invokers = new Map();
  function openDialog(dialog, focus) {
    if (dialog.open) return;
    invokers.set(dialog, document.activeElement);
    dialog.showModal();
    focus?.focus();
  }
  for (const dialog of document.querySelectorAll("dialog.lb-dialog")) {
    const committing = () => S.sending && ["lb-create-dialog", "lb-export-dialog", "lb-rename-dialog"].includes(dialog.id);
    dialog.addEventListener("cancel", (event) => { if (committing()) event.preventDefault(); });
    dialog.addEventListener("close", () => {
      if (dialog.open) return;
      const invoker = invokers.get(dialog);
      invokers.delete(dialog);
      if ((dialog.contains(document.activeElement) || document.activeElement === document.body) && invoker?.isConnected && !invoker.disabled) invoker.focus();
    });
    for (const button of dialog.querySelectorAll("[data-lb-close]")) button.addEventListener("click", () => { if (!committing()) dialog.close(); });
  }
  let confirmSettle = null;
  function settleConfirm(answer) {
    const settle = confirmSettle;
    confirmSettle = null;
    if ($("lb-confirm-dialog").open) $("lb-confirm-dialog").close();
    settle?.(answer);
  }
  // Resolves true only for the explicit action; the safe button, Esc and a second confirmation
  // all resolve false. Focus starts on the safe choice.
  function confirm({ title, text, detail, safe, go, danger }) {
    settleConfirm(false);
    setText($("lb-confirm-title"), title); setText($("lb-confirm-text"), text); note($("lb-confirm-note"), detail);
    setText($("lb-confirm-safe"), safe);
    $("lb-confirm-go").hidden = !go; setText($("lb-confirm-go"), go || "");
    $("lb-confirm-go").classList.toggle("lb-danger-fill", !!danger);
    openDialog($("lb-confirm-dialog"), $("lb-confirm-safe"));
    return new Promise((resolve) => { confirmSettle = resolve; });
  }
  $("lb-confirm-safe").addEventListener("click", () => settleConfirm(false));
  $("lb-confirm-go").addEventListener("click", () => settleConfirm(true));
  $("lb-confirm-dialog").addEventListener("cancel", (event) => { event.preventDefault(); settleConfirm(false); });
  // A taken name: Replace (resend naming the item) or choose another name. An item the current
  // result uses cannot be replaced until that result is dismissed.
  function askCollision(conflict) {
    const name = `“${conflict.name}”`;
    if (conflict.in_use) return confirm({ title: `${name} is in use`, safe: "Choose another name",
      text: `A saved item named ${name} already exists and the current result uses it, so it cannot be replaced now. Choose another name, or dismiss the result first.` });
    return confirm({ title: `Replace ${name}?`, safe: "Choose another name", go: "Replace", danger: true,
      text: "The complete new item will replace this saved item. There is no version history.", detail: "Choose another name to keep both." });
  }
  const LOSS = "The current result and its unsaved inputs will be discarded. Export anything you want to keep first.";

  // ------------------------------------------------------------------ ordered-list editors
  // Buttons, not drag handles, so every reordering works from the keyboard.
  function orderEditor(host, config) {
    const list = el("ol", { id: config.id, class: "lb-order-list" });
    const add = el("select", { id: config.id + "-add", "aria-label": config.addLabel, onchange: () => {
      if (!add.value) return;
      config.set(M.addItem(config.items(), add.value)); render(); add.focus();
    } });
    host.replaceChildren(list, add);
    function render(focusIndex, focusAction) {
      const items = config.items();
      const button = (action, symbol, label, disabled, apply) => el("button", { type: "button", class: "lb-icon-button",
        "aria-label": label, title: label, disabled, data: { action }, onclick: apply }, symbol);
      list.replaceChildren(...items.map((value, i) => {
        const name = config.label(value);
        return el("li", { class: "lb-order-item" },
          el("span", { class: "lb-order-label" }, `${i + 1}. ${name}`, config.detail ? el("span", { class: "mono subtle", text: " " + config.detail(value) }) : null),
          button("up", "↑", `Move ${name} up`, i === 0, () => { config.set(M.moveItem(items, i, -1)); render(i - 1, "up"); }),
          button("down", "↓", `Move ${name} down`, i === items.length - 1, () => { config.set(M.moveItem(items, i, 1)); render(i + 1, "down"); }),
          button("remove", "×", `Remove ${name}`, false, () => { config.set(M.removeItem(items, i)); render(Math.min(i, items.length - 2), "remove"); }));
      }));
      if (!items.length) list.append(el("li", { class: "lb-order-empty", text: config.emptyText }));
      const choices = config.choices();
      add.replaceChildren(el("option", { value: "", text: config.addLabel }), ...choices.map((c) => el("option", { value: c.value, text: c.label })));
      add.value = ""; add.disabled = !choices.length;
      if (!focusAction) return;
      const row = list.children[focusIndex];
      const wanted = [focusAction, focusAction === "up" ? "down" : "up"].map((action) => row?.querySelector(`[data-action=${action}]`));
      (wanted.find((node) => node && !node.disabled) || add).focus();
    }
    render();
    return { render };
  }
  function templateEditor(host, id, molecule, template, edited) {
    const delimiter = el("input", { id: id + "-delimiter", autocomplete: "off", spellcheck: "false",
      oninput: () => { template().delimiter = delimiter.value; edited(); } });
    const order = el("div");
    host.classList.add("lb-template-editor");
    host.replaceChildren(order, el("label", { htmlFor: id + "-delimiter", text: "Delimiter" }), delimiter,
      el("p", { class: "field-help", text: "Missing fields are omitted. Duplicate names stay distinct sequences." }));
    const editor = orderEditor(order, { id: id + "-fields", addLabel: "Add name field…", items: () => template().fields,
      set: (fields) => { template().fields = fields; edited(); }, label: (value) => value, emptyText: "No fields: each sequence gets its fallback name.",
      choices: () => M.remaining(S.defs.name_fields[molecule()] || [], template().fields).map((value) => ({ value, label: value })) });
    return { render() { editor.render(); if (delimiter.value !== template().delimiter) delimiter.value = template().delimiter; } };
  }
  function fieldEditor(host, id, options, set) {
    const radios = S.defs.row_semantics.map((s) => el("input", { type: "radio", name: id + "-semantics", id: `${id}-semantics-${s.id}`, value: s.id,
      onchange: () => { set(M.withSemantics(S.defs, s.id)); sync(); } }));
    const summary = el("summary"), order = el("div");
    host.replaceChildren(el("fieldset", { class: "lb-fieldset" }, el("legend", { text: "Rows" }),
      el("div", { class: "lb-radio-list" }, S.defs.row_semantics.map((s, i) => el("label", { class: "lb-check" }, radios[i], el("span", { text: s.label }))))),
      el("details", { class: "lb-details", id: id + "-details" }, summary, order));
    const count = () => setText(summary, `Fields and column order (${options().fields.length})`);
    const editor = orderEditor(order, { id: id + "-fields", addLabel: "Add field…", items: () => options().fields,
      set: (fields) => { set({ ...options(), fields }); count(); }, label: (value) => M.exportFieldLabel(S.defs, value), detail: (value) => value,
      emptyText: "No fields. Add at least one.",
      choices: () => M.availableExportFields(S.defs, options().semantics, options().fields).map((f) => ({ value: f.id, label: `${f.label} · ${f.id}` })) });
    function sync() { for (const radio of radios) radio.checked = radio.value === options().semantics; editor.render(); count(); }
    sync();
    return { sync };
  }

  // ------------------------------------------------------------------ input cards
  // One builder for the Query card, the Subject database card and the Create item dialog.
  function inputCard(key, host, config) {
    const id = (part) => `lb-${key}-${part}`;
    const side = config.side, noun = config.title.toLowerCase();
    const error = el("div", { id: id("input-error"), class: "notice error", role: "alert", hidden: true });
    const fail = (message) => note(error, message);
    const chip = el("span", { class: "lb-molecule-chip" });
    const kinds = ["files", "paste", ...(config.allowSaved ? ["saved"] : [])];
    const kindLabels = { files: "Files", paste: "Paste", saved: "Saved" };
    const kindRadios = kinds.map((kind) => el("input", { type: "radio", name: id("kind"), id: id("kind-" + kind), value: kind,
      onchange: () => { side().kind = kind; side().preview = null; fail(""); update(); config.changed(); } }));

    const choose = el("button", { type: "button", class: "secondary", id: id("choose"), text: "Choose files…", onclick: chooseFiles });
    const picker = el("div", { class: "lb-file-picker" }, choose,
      el("span", { class: "field-help", text: "FASTA or GenBank. Several files form one input." }));
    const fileList = el("ul", { class: "lb-file-list", id: id("files"), "aria-label": `${config.title} files` });
    const clear = el("button", { type: "button", class: "text-button secondary-text", id: id("clear"), text: "Clear files",
      onclick: () => { side().files = []; side().preview = null; update(); config.changed(); } });
    const paths = el("textarea", { id: id("paths"), class: "lb-paths", spellcheck: "false", placeholder: "/Volumes/Lab/inputs/sequences.fa" });
    const typed = el("div", { class: "lb-typed" }, el("label", { htmlFor: id("paths"), text: "FASTA or GenBank file paths, one per line" }), paths,
      el("button", { type: "button", class: "secondary", id: id("paths-add"), text: "Add these paths", onclick: addTyped }));
    const filesPane = el("div", { class: "lb-pane" }, picker, fileList, clear, typed);

    const pasteHint = el("p", { class: "field-help", id: id("paste-hint"), role: "status" });
    const hint = debounce(() => {
      const summary = M.pasteSummary(side().paste, S.defs.limits.paste_request_bytes);
      setText(pasteHint, summary.text); pasteHint.classList.toggle("lb-problem", summary.tooLarge);
    }, 200);
    const paste = el("textarea", { id: id("paste"), class: "lb-paste", spellcheck: "false", autocomplete: "off", placeholder: ">my_sequence",
      oninput: () => {
        side().paste = paste.value;
        if (side().preview) { side().preview = null; renderPreview(); }
        hint(); config.changed();
      } });
    const pastePane = el("div", { class: "lb-pane" }, el("label", { class: "sr-only", htmlFor: id("paste"), text: `${config.title} sequences` }), paste, pasteHint);

    const saved = el("select", { id: id("saved"), onchange: () => { side().savedId = saved.value || null; refreshSaved(); config.changed(); } });
    const savedSummary = el("p", { class: "field-help", id: id("saved-summary") });
    const savedHidden = el("p", { class: "field-help", id: id("saved-hidden") });
    const savedPane = el("div", { class: "lb-pane" }, el("label", { class: "sr-only", htmlFor: id("saved"), text: `Saved ${noun}` }), saved, savedSummary, savedHidden);

    const genbank = el("p", { class: "field-help" });
    const previewList = el("ul", { class: "lb-name-preview", id: id("preview-names"), "aria-label": "First resolved names" });
    const previewMessage = el("p", { class: "field-help", id: id("preview-message"), role: "status", hidden: true });
    const templateHost = el("div");
    const names = el("details", { class: "lb-details", id: id("names") }, el("summary", { text: "GenBank sequence names" }), genbank, templateHost,
      el("button", { type: "button", class: "secondary", id: id("preview"), text: "Preview names", onclick: preview }), previewList, previewMessage);
    const template = templateEditor(templateHost, id("template"), config.molecule, () => side().template, () => { side().templateEdited = true; side().preview = null; renderPreview(); });
    const name = el("input", { id: id("save-name"), autocomplete: "off", spellcheck: "false", placeholder: "Library item name", "aria-label": "Library item name",
      oninput: () => { side().name = name.value; config.changed(); } });
    const save = el("input", { type: "checkbox", id: id("save"), onchange: () => { side().save = save.checked; update(); config.changed(); if (save.checked) name.focus(); } });
    const saveLabel = el("span");
    const saveRow = config.allowSaved ? el("div", { class: "lb-save-row" }, el("label", { class: "lb-check" }, save, saveLabel), name) : null;
    const importOptions = el("div", { class: "lb-pane" }, names, saveRow);

    host.replaceChildren(el("div", { class: "card-heading" }, el(config.heading, { text: config.title }), chip),
      el("div", { class: "lb-segmented", role: "radiogroup", "aria-label": `${config.title} input method` },
        kinds.map((kind, i) => el("label", { class: "lb-segment" }, kindRadios[i], el("span", { text: kindLabels[kind] })))),
      filesPane, pastePane, savedPane, importOptions, error);

    function addFiles(files) {
      const s = side(), known = new Set(s.files.map((f) => f.path));
      for (const file of files || []) {
        if (typeof file?.path !== "string" || known.has(file.path)) continue;
        known.add(file.path);
        s.files.push({ path: file.path, name: String(file.name ?? M.baseName(file.path)), bytes: file.bytes });
      }
      s.kind = "files"; s.preview = null; fail(""); update(); config.changed();
    }
    async function chooseFiles() {
      fail("");
      try { const picked = await post("pick-files", { role: config.role() }); if (!picked.cancelled) addFiles(picked.files); }
      catch (error) { fail(error.message); }
    }
    async function addTyped() {
      const list = paths.value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
      if (!list.length) return fail("Enter at least one absolute path.");
      fail("");
      try { addFiles((await post("pick-files", { role: config.role(), paths: list })).files); paths.value = ""; }
      catch (error) { fail(error.message); }
    }
    async function preview() {
      const s = side(), missing = M.inputProblem(s, noun);
      if (missing) return fail(missing);
      fail("");
      const pending = { loading: true };
      s.preview = pending; renderPreview();
      try {
        const started = await post("preview-names", M.previewRequest(s, config.molecule()));
        S.preview = { operation: started.operation_id, key, pending }; poll();
      } catch (error) {
        if (side().preview === pending) { side().preview = null; renderPreview(); fail(failure(error)); }
      }
    }
    function renderPreview() {
      const p = side().preview;
      const rows = (p?.names || []).map((text) => el("li", { title: text, text }));
      if (p?.loading) rows.push(el("li", { class: "subtle", text: "Reading names…" }));
      else if (p && !rows.length && !p.message) rows.push(el("li", { class: "subtle", text: "No sequences were found in this input." }));
      previewList.replaceChildren(...rows);
      previewList.hidden = !rows.length;
      note(previewMessage, p?.message);
    }
    function refreshSaved() {
      if (!config.allowSaved || !S.library) return;
      const s = side(), role = config.role(), molecule = config.molecule();
      const items = M.compatibleItems(S.library.items, role, molecule);
      const what = role === "query" ? "queries" : "databases";
      if (changed(id("saved"), [items.map((i) => [i.id, i.name]), what])) {
        saved.replaceChildren(el("option", { value: "", text: items.length ? `Choose saved ${what}…` : `No compatible saved ${what} yet` }),
          ...items.map((item) => el("option", { value: item.id, text: item.name })));
      }
      if (s.savedId && !items.some((i) => i.id === s.savedId)) s.savedId = null;
      saved.value = s.savedId || ""; saved.disabled = !items.length;
      const item = items.find((i) => i.id === s.savedId);
      setText(savedSummary, item ? `${M.itemLine(S.defs, item)}. Uses the saved item directly. Original files are not needed.`
        : items.length ? "" : `Save a ${role === "query" ? "query" : "database"} while searching, or create one in Library.`);
      setText(savedHidden, M.hiddenItemsNote(S.library.items, role, molecule, S.draft.program));
    }
    // Things only the status snapshot decides. Safe to call on every poll.
    function refreshMode() {
      const desktop = S.status ? S.status.desktop : true;
      picker.hidden = !desktop; typed.hidden = desktop;
    }
    function update() {
      const s = side(), molecule = config.molecule();
      setText(chip, molecule ? molecule.toUpperCase() : "");
      for (const radio of kindRadios) radio.checked = radio.value === s.kind;
      filesPane.hidden = s.kind !== "files"; pastePane.hidden = s.kind !== "paste"; savedPane.hidden = s.kind !== "saved";
      importOptions.hidden = s.kind === "saved" || !molecule;
      fileList.replaceChildren(...s.files.map((file, i) => el("li", { class: "lb-file-chip", title: file.path },
        el("span", { class: "lb-file-name", text: file.name }), el("span", { class: "subtle", text: file.bytes == null ? "" : M.bytes(file.bytes) }),
        el("button", { type: "button", class: "lb-icon-button", "aria-label": `Remove ${file.name}`, title: `Remove ${file.name}`,
          onclick: () => { s.files = M.removeItem(s.files, i); s.preview = null; update(); config.changed(); (fileList.querySelector("button") || input()).focus(); } }, "×"))));
      fileList.hidden = clear.hidden = !s.files.length;
      if (paste.value !== s.paste) paste.value = s.paste;
      hint();
      if (molecule) { setText(genbank, M.genbankNote(molecule)); template.render(); }
      if (saveRow) {
        setText(saveLabel, `Save in ${M.roleFolder(S.defs, config.role())}`);
        save.checked = s.save; name.hidden = !s.save;
        if (name.value !== s.name) name.value = s.name;
      }
      renderPreview(); refreshSaved(); refreshMode();
    }
    const input = () => side().kind === "paste" ? paste : side().kind === "saved" ? saved : S.status?.desktop === false ? paths : choose;
    return { update, refreshSaved, refreshMode, renderPreview, fail, focus(field) { (field === "name" ? name : input()).focus(); } };
  }

  // ------------------------------------------------------------------ status polling
  let pollTimer = null, pollSent = 0, pollApplied = 0;
  // Replies are applied in the order they were asked for; a late reply to an earlier request is
  // dropped. Only the newest request schedules the next one.
  async function poll() {
    clearTimeout(pollTimer);
    const sequence = ++pollSent;
    let status = null, problem = "";
    try { status = await get("status"); } catch (error) { problem = error.message || "Kblast did not answer."; }
    if (sequence > pollApplied) {
      pollApplied = sequence;
      if (status) applyStatus(status, sequence);
      else { S.status = null; S.unavailable = problem; renderStatus(); }
    }
    if (sequence === pollSent) pollTimer = setTimeout(poll, M.pollDelay(S.status));
  }
  function applyStatus(status, sequence) {
    S.status = status; S.unavailable = "";
    const result = status.result && !S.expired.has(status.result.id) ? status.result : null;
    const operation = status.operation?.id || null;
    S.operationId = operation;
    if ((result?.id || null) !== S.resultId) setResult(result); else S.result = result;
    const key = M.outcomeKey(status.outcome), first = S.outcomeKey === undefined, fresh = key !== S.outcomeKey && status.outcome && !first;
    S.outcomeKey = key;
    if (S.opened && S.defs && S.libraryKey !== libraryKey()) loadLibrary();
    window.kblastWorkspace.setActivity("local", !!status.operation);
    syncClose(sequence > S.closeFloor ? status.close_request : null);
    renderStatus();
    // After the render, so the Results tab and Run are enabled before focus moves to them.
    if (fresh) finished(status.outcome);
    checkTools();
  }
  // The first time the Local tab is seen with an unchecked toolchain, probe it. Launch itself
  // never probes; a refusal (busy, or a result that pins the toolchain) is not an error here.
  function checkTools() {
    const st = S.status;
    if (!S.opened || S.checked || !st || st.operation || st.result || !st.supervisor.available || st.toolchain.state !== "unchecked") return;
    S.checked = true;
    post("toolchain/check").then(poll, () => {});
  }
  function finished(outcome) {
    const mine = S.preview && S.preview.operation === outcome.operation_id ? S.preview : null;
    if (mine) {
      S.preview = null;
      const side = mine.key === "create" ? S.create?.input : S.draft?.[mine.key];
      if (side?.preview === mine.pending) {
        side.preview = outcome.status === "completed" ? { names: outcome.preview.names,
          message: outcome.message === "Name preview ready." ? "" : outcome.message } : null;
        cards[mine.key].renderPreview();
        if (outcome.status === "failed") cards[mine.key].fail(outcome.message);
      }
    }
    if (outcome.kind === "search") settleSaves(outcome.saved);
    const lost = active() && !document.querySelector("dialog[open]") && focusLost();
    if (outcome.status === "failed") {
      showAlert(outcome.message, outcome.details);
      if (outcome.kind === "search" && active() && S.view === "search" && !document.querySelector("dialog[open]")) {
        $("lb-alert").scrollIntoView?.({ block: "start" });
      }
      if (lost && outcome.kind === "search" && S.view === "search") $("lb-run").focus();
      return;
    }
    if (outcome.status !== "completed") { if (lost && S.view === "search") $("lb-run").focus(); return; }
    if (outcome.kind === "search" && S.result && S.view === "search" && S.opened) {
      const focusResults = active() && (focusLost() || $("lb-panel-search").contains(document.activeElement));
      switchView("results", focusResults);
    }
    else if (outcome.kind === "create" && outcome.item) selectItem(outcome.item.id);
  }

  // A save that completed is in the Library; asking for it again would only offer to replace
  // it. The name stays, so ticking the box again saves a new version under it.
  function settleSaves(saved) {
    if (!S.draft || !saved?.length) return;
    let changedSide = false;
    for (const item of saved) {
      const side = S.draft[item.role === "query" ? "query" : "subject"];
      if (side.save && side.kind !== "saved" && side.name.trim() === item.name) { side.save = false; changedSide = true; }
    }
    if (changedSide) { cards.query.update(); cards.subject.update(); renderRun(); }
  }

  // Focus is lost when it rests on the page itself, on a disabled control (Run during a search)
  // or inside a dialog that has closed.
  function focusLost() {
    const node = document.activeElement;
    return !node || node === document.body || !!node.disabled || node.closest?.("dialog")?.open === false;
  }

  // ------------------------------------------------------------------ shell, status bar
  function switchView(view, focus) {
    if (view === "results" && !S.result) view = "search";
    S.view = view;
    for (const name of VIEWS) {
      const selected = name === view;
      $("lb-tab-" + name).setAttribute("aria-selected", String(selected));
      $("lb-tab-" + name).tabIndex = selected ? 0 : -1;
      $("lb-panel-" + name).hidden = !selected;
    }
    if (view === "results") $("lb-tab-results").disabled = false;
    if (focus) $("lb-tab-" + view).focus();
    if (active()) window.scrollTo?.(0, 0);
    if (view === "library" && S.defs) renderLibrary();
  }
  document.querySelector(".lb-subnav").addEventListener("click", (event) => {
    const button = event.target.closest("[data-view]");
    if (button && !button.disabled) switchView(button.dataset.view);
  });
  document.querySelector(".lb-subnav").addEventListener("keydown", (event) => {
    const open = VIEWS.filter((name) => !$("lb-tab-" + name).disabled), index = open.indexOf(S.view);
    const next = { ArrowRight: (index + 1) % open.length, ArrowLeft: (index + open.length - 1) % open.length, Home: 0, End: open.length - 1 }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    switchView(open[next], true);
  });
  function showAlert(message, details) {
    setText($("lb-alert-message"), message);
    const extra = details && details.trim() !== String(message).trim() ? details : "";
    setText($("lb-alert-details-text"), extra); $("lb-alert-details").hidden = !extra;
    $("lb-alert").hidden = false;
  }
  function hideAlert() { $("lb-alert").hidden = true; }
  $("lb-alert-close").addEventListener("click", hideAlert);
  $("lb-alert-copy").addEventListener("click", () => copy([$("lb-alert-message").textContent, $("lb-alert-details-text").textContent].filter(Boolean).join("\n\n"), "Details copied."));
  $("lb-notice-close").addEventListener("click", () => { $("lb-notice").hidden = true; });
  for (const kind of ["csv", "item"]) {
    $("lb-" + kind + "-messages-close").addEventListener("click", () => {
      S.dismissedMessages = S.outcomeKey;
      renderStatus();
      $("lb-tab-" + S.view).focus();
    });
  }
  function renderStatus() {
    const st = S.status, op = st?.operation, outcome = st?.outcome;
    const chip = M.chip(st);
    setText($("lb-tool-chip-text"), chip.text);
    $("lb-tool-chip").className = "connection lb-chip lb-tone-" + chip.tone;
    $("lb-progress").hidden = !op;
    $("lb-cancel").hidden = !op;
    $("lb-cancel").disabled = !!op?.cancelling;
    setText($("lb-cancel"), op?.cancelling ? "Cancelling…" : "Cancel");
    setText($("lb-status-text"), op ? op.stage : st ? M.idleLine(st) : S.unavailable ? "Local BLAST Search is not available." : "Local BLAST Search");
    $("lb-status-text").title = $("lb-status-text").textContent;
    $("lb-status").className = "lb-status" + (op ? " lb-busy" : outcome ? " lb-" + outcome.status : "");
    note($("lb-status-elapsed"), op ? M.elapsed(op.elapsed) : "");
    const saved = S.defs && (op ? op.kind : outcome?.kind) === "search" ? M.savedLine(op ? op.saved : outcome.saved, S.defs) : "";
    note($("lb-status-saved"), saved); $("lb-status-saved").title = visible(saved);
    for (const kind of ["csv", "item"]) {
      const warnings = outcome?.[kind]?.backend_warnings, id = "lb-" + kind + "-messages";
      const show = warnings?.length && S.dismissedMessages !== S.outcomeKey;
      setText($(id + "-text"), show ? "BLAST+ messages\n" + warnings.join("\n") : "");
      $(id).hidden = !show;
    }
    note($("lb-library-recovery"), st?.library.recovery_diagnostics?.join("\n"));
    const file = !op && outcome?.status === "completed" ? outcome.export || outcome.csv : null;
    $("lb-reveal").hidden = !(file && st.desktop);
    $("lb-reveal").dataset.path = file?.path || "";
    $("lb-tab-results").disabled = !S.result || !S.defs;
    $("lb-tab-library").disabled = !S.defs;
    note($("lb-tab-results-count"), S.result ? M.count(S.result.hit_count) : "");
    renderSetup(); renderRun(); renderLocks();
    for (const card of Object.values(cards)) card.refreshMode();
    if ($("lb-settings-dialog").open) renderSettings();
    if ($("lb-create-dialog").open && changed("create-lock", [op?.id, st?.can_run])) renderCreate();
    if ($("lb-export-dialog").open) renderExport();
    $("lb-settings-button").disabled = $("lb-tool-chip").disabled = !S.defs;
  }
  $("lb-cancel").addEventListener("click", cancelOperation);
  $("lb-setup-check").addEventListener("click", async () => {
    if (!S.defs) { poll(); return open(); }
    try { await post("toolchain/check"); } catch (error) { showAlert(failure(error)); }
    poll();
  });
  async function cancelOperation() {
    const op = S.status?.operation;
    if (!op || op.cancelling) return;
    try { await post("cancel", { operation_id: op.id }); } catch (error) { showAlert(error.message); }
    poll();
  }
  $("lb-reveal").addEventListener("click", () => reveal($("lb-reveal").dataset.path));
  async function reveal(path) {
    try { await post("reveal", { path }); }
    catch (error) {
      if ($("lb-settings-dialog").open) note($("lb-tools-error"), error.message);
      else showAlert(error.message, error.body?.details);
    }
  }
  function renderSetup() {
    const st = S.status, t = st?.toolchain;
    const broken = !st || (S.opened && !S.loading && !S.defs);
    $("lb-setup").hidden = !broken && st.can_run;
    $("lb-form").hidden = !S.defs;
    if ($("lb-setup").hidden) return;
    const helper = st && !st.supervisor.available, pending = t && (t.state === "unchecked" || t.state === "checking");
    setText($("lb-setup-title"), broken ? "Local BLAST Search is not available" : helper ? "Local BLAST operations are disabled"
      : pending ? "Checking BLAST+" : t.state === "missing" ? "BLAST+ is needed for Local BLAST Search" : t.state === "ready" ? "Local BLAST Search is not ready" : "BLAST+ needs attention");
    // The title already says BLAST+ was not found; the generic sentence would only repeat it.
    note($("lb-setup-text"), broken ? S.unavailable || "Kblast has not answered yet." : pending && !helper
      ? "Kblast is checking the BLAST+ programs on this Mac. Nothing is downloaded or installed." : t.state === "missing" && !helper ? "" : st.blocked || t.message || "");
    note($("lb-setup-help"), !broken && !helper && !pending && t.state !== "ready"
      ? "Install BLAST+ 2.15 or later (Kblast is qualified with 2.17.0+), for example with Homebrew: brew install blast. Then click Check again, or choose the bin folder that holds blastp and the other BLAST+ programs." : "");
    setText($("lb-setup-check"), broken ? "Try again" : "Check again");
    $("lb-setup-check").hidden = !broken && helper;
    $("lb-setup-folder").hidden = $("lb-setup-settings").hidden = broken || helper;
    $("lb-setup-check").disabled = !broken && !!st.operation;
    $("lb-setup-folder").disabled = !!st?.operation;
  }
  function renderRun() {
    const st = S.status, op = st?.operation;
    $("lb-form").disabled = op?.kind === "search" || !!S.searchPending;
    const d = S.draft;
    const incomplete = d && (M.inputProblem(d.query, "query") || M.inputProblem(d.subject, "subject database")
      || (d.mode === "csv" && !d.csvDestination && "Choose a CSV destination before running."));
    $("lb-run").disabled = !st?.can_run || !!op || S.sending || !d || !!incomplete;
    // While something is missing, the hint takes the place of the offline sentence.
    note($("lb-run-hint"), st?.can_run && !op ? incomplete : "");
    $("lb-offline-note").hidden = !$("lb-run-hint").hidden;
    $("lb-dismiss").disabled = $("lb-export").disabled = !st || !!op;
    if (S.draft) setText($("lb-run-label"), M.runLabel(S.draft, st));
    setText($("lb-offline-note"), st && !st.can_run ? st.blocked || "Local BLAST Search is not ready." : M.offlineNote(st));
    if (!S.draft) return;
    setText($("lb-cores"), st ? `of ${st.cores}` : "");
    const supported = st?.toolchain.supported;
    $("lb-threads-field").hidden = !M.threadsVisible(S.defs, S.draft.program, supported);
    setText($("lb-program-caption"), M.programCaption(S.defs, S.draft.program, st?.toolchain.state === "ready" ? st.toolchain.tasks : null));
    renderAdvanced();
    $("lb-csv-typed").hidden = st ? st.desktop : true;
    $("lb-csv-destination-button").hidden = st ? !st.desktop : false;
  }

  // ------------------------------------------------------------------ search setup
  function fieldError(message, details) {
    note($("lb-run-error"), details ? `${message}\n${details}` : message);
  }
  function draftChanged() { fieldError(""); renderRun(); }
  function renderAdvanced() {
    const supported = S.status?.toolchain.supported, program = S.draft.program;
    const controls = M.settingControls(S.defs, program, supported);
    if (changed("advanced", [program, controls.map((c) => c.name)])) {
      $("lb-advanced-fields").replaceChildren(...controls.map((control) => {
        const id = "lb-setting-" + control.name;
        const input = control.kind === "choice"
          ? el("select", { id, onchange: () => { S.draft.settings[control.name] = input.value; draftChanged(); } },
            control.choices.map((c) => el("option", { value: c.value, text: c.label })))
          : el("input", { id, inputmode: "decimal", autocomplete: "off", spellcheck: "false", placeholder: "default",
            oninput: () => { S.draft.settings[control.name] = input.value; draftChanged(); } });
        return el("div", null, el("label", { htmlFor: id, text: control.label }), input);
      }));
      $("lb-advanced-empty").hidden = controls.length > 0;
    }
    for (const control of controls) {
      const input = $("lb-setting-" + control.name), value = S.draft.settings[control.name];
      if (input.value !== value) input.value = value;
    }
  }
  function renderDraft() {
    const d = S.draft;
    for (const p of S.defs.programs) $("lb-program-" + p.id).checked = p.id === d.program;
    for (const m of S.defs.modes) $("lb-mode-" + m.id).checked = m.id === d.mode;
    $("lb-evalue").value = d.settings.evalue; $("lb-max-targets").value = d.settings.max_targets; $("lb-threads").value = d.settings.threads;
    $("lb-csv-options").hidden = d.mode !== "csv"; $("lb-mode-note").hidden = d.mode === "csv";
    setText($("lb-csv-destination-path"), d.csvDestination ? M.middle(d.csvDestination.path, 72) : "Choose a file before running.");
    $("lb-csv-destination-path").title = visible(d.csvDestination?.path || "");
    note($("lb-csv-warning"), d.csvDestination?.exists ? `${d.csvDestination.name} already exists and will be replaced when the search completes.` : "");
    editors.csv.sync();
    cards.query.update(); cards.subject.update();
    renderRun();
  }
  function setProgram(program) {
    const change = M.changeProgram(S.draft, program, S.defs, S.prefs, S.library?.items || []);
    S.draft = change.draft;
    announce(change.announcement);
    fieldError(""); renderDraft();
  }
  function buildSearch() {
    $("lb-programs").replaceChildren(...S.defs.programs.map((p) => el("label", { class: "lb-segment" },
      el("input", { type: "radio", name: "lb-program", id: "lb-program-" + p.id, value: p.id, onchange: () => setProgram(p.id) }), el("span", { text: p.id }))));
    $("lb-modes").replaceChildren(...S.defs.modes.map((m) => el("label", { class: "lb-mode-option" },
      el("input", { type: "radio", name: "lb-mode", id: "lb-mode-" + m.id, value: m.id, onchange: () => { S.draft.mode = m.id; fieldError(""); renderDraft(); } }),
      el("span", null, el("strong", null, m.label, m.default ? el("span", { class: "lb-default-badge", text: "Default" }) : null), el("small", { text: M.MODE_NOTES[m.id] || "" })))));
    cards.query = inputCard("query", $("lb-query-card"), { title: "Query", heading: "h2", allowSaved: true, changed: draftChanged,
      side: () => S.draft.query, role: () => "query", molecule: () => M.sideMolecule(S.defs, S.draft.program, "query") });
    cards.subject = inputCard("subject", $("lb-subject-card"), { title: "Subject database", heading: "h2", allowSaved: true, changed: draftChanged,
      side: () => S.draft.subject, role: () => "database", molecule: () => M.sideMolecule(S.defs, S.draft.program, "subject") });
    editors.csv = fieldEditor($("lb-csv-editor"), "lb-csv", () => S.draft.csv, (csv) => { S.draft.csv = csv; draftChanged(); });
    $("lb-evalue").addEventListener("input", () => { S.draft.settings.evalue = $("lb-evalue").value; draftChanged(); });
    $("lb-max-targets").addEventListener("input", () => { S.draft.settings.max_targets = $("lb-max-targets").value; draftChanged(); });
    $("lb-threads").addEventListener("input", () => { S.draft.settings.threads = $("lb-threads").value; S.draft.threadsEdited = true; draftChanged(); });
    $("lb-reset-settings").addEventListener("click", () => { S.draft = M.resetSettings(S.draft, S.defs, S.prefs); announce("Search settings reset to defaults."); fieldError(""); renderDraft(); });
    $("lb-csv-destination-button").addEventListener("click", () => chooseCsv());
    $("lb-csv-typed-apply").addEventListener("click", () => chooseCsv($("lb-csv-typed-path").value.trim()));
    $("lb-csv-typed-path").addEventListener("input", () => {
      if (S.draft.csvDestination) { S.draft.csvDestination = null; renderDraft(); }
      fieldError("");
    });
    $("lb-run").addEventListener("click", () => runSearch());
  }
  async function chooseCsv(path) {
    if (path === "") return fieldError("Enter an absolute path for the CSV file.");
    try {
      const picked = await post("pick-destination", { format: "csv", program: S.draft.program, path });
      if (picked.cancelled || (path !== undefined && path !== $("lb-csv-typed-path").value.trim())) return;
      S.draft.csvDestination = picked; fieldError(""); renderDraft();
    } catch (error) { fieldError(error.message); }
  }
  function focusProblem(field) {
    const [side, part] = field.split("-");
    if (cards[side]) return cards[side].focus(part === "name" ? "name" : "input");
    const advanced = $("lb-setting-" + field);
    if (advanced) $("lb-advanced").open = true;
    if (field === "csv-fields") $("lb-csv-details").open = true;
    (advanced || { evalue: $("lb-evalue"), max_targets: $("lb-max-targets"), threads: $("lb-threads"), "csv-fields": $("lb-csv-fields-add"),
      "csv-destination": S.status?.desktop === false ? $("lb-csv-typed-path") : $("lb-csv-destination-button") }[field])?.focus();
  }
  // The server decides, in this order: a taken save name (Replace or rename), then a result that
  // would be lost (Keep or Replace). Each answer resends the same draft with one more consent.
  async function runSearch() {
    const st = S.status;
    if (!S.draft || !st?.can_run || st.operation || S.sending) return;
    const supported = st.toolchain.supported;
    const problems = M.searchProblems(S.draft, S.defs, supported);
    if (problems.length) { fieldError(problems[0].message); focusProblem(problems[0].field); return; }

    const body = M.searchRequest(S.draft, S.defs, supported);
    let editName = null;
    fieldError("");
    S.searchPending = S.sending = true; renderRun();
    try {
      for (;;) {
        try {
          await post("search", body);
          if (active()) $("toast").hidden = true;
          hideAlert(); $("lb-notice").hidden = true;
          break;
        } catch (error) {
          const { conflict, holds_result, details } = error.body;
          if (conflict) {
            const side = conflict.role === "query" ? "query" : "subject";
            if (!await askCollision(conflict)) { editName = side; break; }
            body[side].save.replacing = conflict.id;
          } else if (holds_result?.discardable) {
            if (!await confirm({ title: "Replace result?", text: "Kblast keeps the current result while preparing your inputs. When the new search is ready to run, it discards the current result and its unsaved inputs.",
              detail: "Export anything you want to keep first. Saved Library items remain.",
              safe: "Keep result", go: "Replace result", danger: true })) break;
            if (S.resultId !== holds_result.id) { fieldError("The result changed. Review it before starting another search."); break; }
            body.discard_current = true;
            body.expected_result = holds_result.id;
          } else {
            fieldError(failure(error), details);
            if (error.status === 404) loadLibrary();
            break;
          }
        }
      }
    } finally {
      await poll();
      S.searchPending = S.sending = false; renderRun();
      if (editName) cards[editName].focus("name");
    }
  }

  // ------------------------------------------------------------------ results
  function setResult(result) {
    S.result = result; S.resultId = result?.id || null;
    S.rv = result ? { queries: null, queryOffset: 0, queryFilter: "", queryId: result.first_query, query: null, hits: null, offset: 0,
      sort: S.defs?.sorts[0].id || "score", typed: "", filter: "", selected: new Set(), alignment: null, queryGen: 0, hitGen: 0, alignGen: 0 } : null;
    for (const id of ["lb-export-dialog", "lb-inspect-dialog", "lb-details-dialog"]) if ($(id).open) $(id).close();
    if (!result && S.view === "results") switchView("search");
    for (const field of ["lb-queries", "lb-query-compact", "lb-hits-content", "lb-overview-plot", "lb-alignment-text",
      "lb-inspect-body", "lb-inspect-json", "lb-details-facts", "lb-details-json"]) $(field).replaceChildren();
    S.exp = null; S.inspectText = "";
    if (!S.defs) return;
    $("lb-query-filter").value = ""; $("lb-hit-filter").value = "";
    renderResult();
    if (result) loadQueries();
  }
  // 410: the result this page was showing is gone. Drop the view at once; the next status
  // snapshot says what, if anything, replaced it.
  function resultGone(id) {
    if (id !== S.resultId) return;
    S.expired.add(id);
    setResult(null);
    note($("lb-notice-text"), "The result you were viewing is no longer available: it was dismissed or replaced. Run the search again to see it.");
    $("lb-notice").hidden = false;
    renderStatus(); poll();
  }
  function resultFailed(error, id, node) {
    if (error.status === 410) return resultGone(id);
    if (id === S.resultId) note(node || $("lb-results-error"), failure(error));
  }
  function renderResult() {
    const r = S.result;
    if (!r) return;
    const summary = M.resultSummary(r);
    setText($("lb-result-summary"), summary); $("lb-result-summary").title = visible(summary);
    setText($("lb-count-queries"), M.count(r.query_count)); setText($("lb-count-hits"), M.count(r.hit_count)); setText($("lb-count-hsps"), M.count(r.hsp_count));
    setText($("lb-metric-note"), S.defs.metric_note + " " + M.programOf(S.defs, r.program).orientation_note + " The subject filter changes what is shown and exported, never the search.");
    note($("lb-results-error"), "");
    $("lb-overview").hidden = true; $("lb-alignment").hidden = true;
    $("lb-queries-previous").disabled = $("lb-queries-next").disabled = true;
    $("lb-queries").replaceChildren(); $("lb-hits-content").replaceChildren(el("div", { class: "loading", text: "Loading hits…" }));
    renderSelection();
  }
  async function loadQueries() {
    const rv = S.rv, id = S.resultId, generation = ++rv.queryGen;
    try {
      const page = await get("result/queries", { result: id, offset: rv.queryOffset, limit: S.defs.limits.queries, filter: rv.queryFilter });
      if (id !== S.resultId || generation !== rv.queryGen) return;
      rv.queries = page;
      const keep = page.rows.some((q) => q.id === rv.queryId);
      if (!keep) rv.queryId = page.rows[0]?.id || null;
      renderQueries();
      if (!keep || !rv.hits) { rv.offset = 0; loadHits(); }
    } catch (error) { if (generation === rv.queryGen) resultFailed(error, id); }
  }
  function renderQueries() {
    const rv = S.rv, page = rv.queries, range = M.pageRange(page.offset, page.limit, page.total);
    $("lb-queries").replaceChildren(...page.rows.map((q) => el("button", { type: "button", id: "lb-result-query-" + q.id, class: "lb-query-item", role: "option",
      tabIndex: -1, title: q.name, data: { query: q.id }, onclick: () => { selectQuery(q.id); $("lb-queries").focus(); } },
      el("span", { class: "lb-query-name", text: `${M.count(q.ordinal)}. ${q.name}` }),
      el("span", { class: "tab-count", text: M.count(q.hit_count), "aria-label": M.plural(q.hit_count, "hit") }))));
    if (!page.rows.length) $("lb-queries").append(el("p", { class: "field-help", text: page.filter ? `No queries match “${page.filter}”.` : "This result has no queries." }));
    $("lb-query-compact").replaceChildren(...page.rows.map((q) => el("option", { value: q.id, title: q.name,
      text: `${M.count(q.ordinal)}. ${q.name} · ${M.plural(q.hit_count, "hit")}` })));
    $("lb-query-compact").disabled = !page.rows.length;
    markQuery();
    setText($("lb-queries-range"), page.total > page.limit || page.filter ? `${range.text} queries` : "");
    $("lb-queries-previous").disabled = !range.hasPrevious; $("lb-queries-next").disabled = !range.hasNext;
    $("lb-queries-previous").hidden = $("lb-queries-next").hidden = page.total <= page.limit;
  }
  function markQuery() {
    $("lb-query-compact").value = S.rv.queryId || "";
    for (const node of $("lb-queries").children) {
      const on = !!S.rv.queryId && node.dataset.query === S.rv.queryId;
      node.classList.toggle("active", on);
      if (node.dataset.query) node.setAttribute("aria-selected", String(on));
    }
    if (S.rv.queryId) $("lb-queries").setAttribute("aria-activedescendant", "lb-result-query-" + S.rv.queryId); else $("lb-queries").removeAttribute("aria-activedescendant");
  }
  $("lb-query-compact").addEventListener("change", () => selectQuery($("lb-query-compact").value));
  function selectQuery(id, focus) {
    const rv = S.rv;
    if (!rv || !id) return;
    if (id !== rv.queryId) { rv.queryId = id; rv.offset = 0; markQuery(); loadHits(); }
    if (focus) $("lb-queries").querySelector(".active")?.scrollIntoView?.({ block: "nearest" });
  }
  $("lb-queries").addEventListener("keydown", (event) => {
    const rows = S.rv?.queries?.rows || [], index = rows.findIndex((q) => q.id === S.rv.queryId);
    const next = { ArrowDown: Math.min(rows.length - 1, index + 1), ArrowUp: Math.max(0, index - 1), Home: 0, End: rows.length - 1 }[event.key];
    if (next === undefined || !rows.length) return;
    event.preventDefault();
    selectQuery(rows[next].id, true);
  });
  $("lb-query-filter").addEventListener("input", debounce(() => { if (!S.rv) return; S.rv.queryFilter = $("lb-query-filter").value.trim(); S.rv.queryOffset = 0; loadQueries(); }));
  $("lb-queries-previous").addEventListener("click", () => { S.rv.queryOffset = Math.max(0, S.rv.queries.offset - S.defs.limits.queries); loadQueries(); });
  $("lb-queries-next").addEventListener("click", () => { S.rv.queryOffset = S.rv.queries.offset + S.defs.limits.queries; loadQueries(); });

  async function loadHits() {
    const rv = S.rv, id = S.resultId, generation = ++rv.hitGen;
    rv.alignGen++; rv.alignment = null; $("lb-alignment").hidden = true;
    rv.hits = null; rv.query = null;
    $("lb-overview").hidden = true;
    $("lb-hits-content").replaceChildren(el("div", { class: "loading", text: "Loading hits…" }));
    $("lb-hits-next").disabled = $("lb-hits-previous").disabled = true;
    if (!rv.queryId) return renderHits();
    try {
      const page = await get("result/hits", { result: id, query: rv.queryId, offset: rv.offset, limit: S.defs.limits.hits, sort: rv.sort, filter: rv.filter });
      if (id !== S.resultId || generation !== rv.hitGen) return;
      rv.hits = page; rv.query = page.query;
      note($("lb-results-error"), "");
      renderHits();
    } catch (error) { if (generation === rv.hitGen) resultFailed(error, id); }
  }
  const COLUMNS = [["name", "Subject / local ID"], ["score", "Max bits"], ["evalue", "Min E-value"], ["coverage", "Query cover %"],
    ["identity", "Best-HSP identity %"], [null, "Best-HSP length"], [null, "Best-HSP gaps"], [null, "HSPs"]];
  function renderHits() {
    const rv = S.rv, r = S.result, page = rv.hits, query = rv.query;
    setText($("lb-result-query-name"), query && rv.queryId ? `${M.count(query.ordinal)}. ${query.name}` : "Choose a query");
    $("lb-result-query-name").title = visible(query?.name || "");
    setText($("lb-result-query-length"), query && rv.queryId ? `${query.id} · ${M.count(query.length)} ${r.query_unit}` : "");
    $("lb-copy-query").disabled = !rv.queryId;
    note($("lb-filter-chip-text"), rv.filter ? `Filter: ${rv.filter}` : ""); $("lb-filter-chip-text").title = visible(rv.filter); $("lb-filter-chip").hidden = !rv.filter;
    const range = M.pageRange(page?.offset || 0, page?.limit || S.defs.limits.hits, page?.total || 0);
    setText($("lb-hits-range"), page ? `${range.text} matching ${page.total === 1 ? "hit" : "hits"}` : "");
    $("lb-hits-previous").disabled = !range.hasPrevious; $("lb-hits-next").disabled = !range.hasNext;
    renderSelection();
    if (!page || !page.rows.length) {
      $("lb-overview").hidden = true;
      const body = !rv.queryId ? ["No query selected.", "Choose a query or change the query filter."]
        : rv.filter ? [`No hits match “${rv.filter}”.`, "The filter looks in subject names and local IDs of this query."]
        : page?.total ? ["No hits on this page.", "Go back to the previous page."]
        : ["No reported subject hits for this query.", "BLAST+ returned no hits with these search settings."];
      $("lb-hits-content").replaceChildren(el("div", { class: "empty-state lb-empty" }, el("h3", { text: body[0] }), el("p", { text: body[1] }),
        rv.filter ? el("button", { type: "button", class: "secondary", text: "Clear filter", onclick: () => applyFilter("") }) : null));
      return;
    }
    const state = M.pageSelection(page.rows, rv.selected);
    const all = el("input", { type: "checkbox", id: "lb-select-page", "aria-label": "Select all hits on this page", checked: state === "all",
      onchange: () => { rv.selected = M.setPageSelection(page.rows, rv.selected, all.checked); renderHits(); $("lb-select-page")?.focus(); } });
    all.indeterminate = state === "some";
    const head = el("tr", null, el("th", { scope: "col", class: "lb-check-cell" }, all), COLUMNS.map(([sort, label], i) => {
      const cell = el("th", { scope: "col", class: i ? "lb-number" : null });
      if (!sort) { cell.textContent = label; return cell; }
      const order = M.sortState(S.defs, rv.sort, sort);
      cell.setAttribute("aria-sort", order);
      cell.append(el("button", { type: "button", class: "lb-sort", title: `Sort by ${S.defs.sorts.find((s) => s.id === sort).label}`, data: { sort },
        onclick: () => { if (rv.sort !== sort) { rv.sort = sort; rv.offset = 0; rv.focusSort = sort; loadHits(); } } }, label));
      return cell;
    }));
    // One row of the table is a Tab stop (the open alignment's, else the first); arrows move it.
    const stop = page.rows.some((hit) => hit.id === rv.alignment?.hit) ? rv.alignment.hit : page.rows[0].id;
    const rows = page.rows.map((hit) => {
      const b = hit.best, name = r.has_alignments
        ? el("button", { type: "button", class: "text-button lb-hit-name", title: hit.subject_name, text: hit.subject_name, onclick: () => openAlignment(hit.id) })
        : el("span", { class: "lb-hit-name", title: hit.subject_name, text: hit.subject_name });
      const check = el("input", { type: "checkbox", "aria-label": `Select ${hit.subject_name} (${hit.subject_id})`, checked: rv.selected.has(hit.id), tabIndex: -1,
        onchange: () => { rv.selected = M.toggleSelection(rv.selected, hit.id, check.checked); row.classList.toggle("lb-selected", check.checked); renderSelection(); syncPageBox(); } });
      const row = el("tr", { tabIndex: hit.id === stop ? 0 : -1, data: { hit: String(hit.id) }, class: (rv.selected.has(hit.id) ? "lb-selected " : "") + (rv.alignment?.hit === hit.id ? "lb-current" : "") },
        el("td", { class: "lb-check-cell" }, check), el("td", { class: "lb-name-cell" }, name, el("small", { class: "subtle mono", text: hit.subject_id })),
        [M.fixed(hit.max_bit_score), M.evalue(hit.min_evalue), M.decimal(hit.coverage), M.decimal(b.identity), M.count(b.length), M.count(b.gaps), M.count(hit.hsp_count)]
          .map((text) => el("td", { class: "lb-number", text })));
      return row;
    });
    $("lb-hits-content").replaceChildren(el("div", { class: "table-scroll" },
      el("table", { class: "data-table lb-hit-table", "aria-label": "Subject hits of the selected query" }, el("thead", null, head), el("tbody", { id: "lb-hit-rows" }, rows))));
    if (rv.focusSort) { $("lb-hits-content").querySelector(`[data-sort=${rv.focusSort}]`)?.focus(); rv.focusSort = null; }
    renderOverview();
  }
  function syncPageBox() {
    const box = $("lb-select-page"), state = M.pageSelection(S.rv.hits.rows, S.rv.selected);
    if (box) { box.checked = state === "all"; box.indeterminate = state === "some"; }
  }
  function renderSelection() {
    const n = S.rv?.selected.size || 0;
    setText($("lb-selection-count"), `${M.count(n)} selected`);
    $("lb-inspect").disabled = n !== 1; $("lb-clear-selection").disabled = !n;
    $("lb-inspect").title = n === 1 ? "" : "Select exactly one hit to inspect its source.";
  }
  // Rows are focusable: Enter opens the alignment, Space toggles selection, arrows move.
  $("lb-hits-content").addEventListener("keydown", (event) => {
    const row = event.target.closest?.("tr[data-hit]");
    if (!row || event.target !== row) return;
    const hit = Number(row.dataset.hit), rows = Array.from($("lb-hit-rows").children), index = rows.indexOf(row);
    if (event.key === "Enter") { if (S.result.has_alignments) openAlignment(hit); }
    else if (event.key === " ") {
      S.rv.selected = M.toggleSelection(S.rv.selected, hit);
      row.querySelector("input").checked = S.rv.selected.has(hit); row.classList.toggle("lb-selected", S.rv.selected.has(hit));
      renderSelection(); syncPageBox();
    } else if (["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
      const next = rows[{ ArrowDown: index + 1, ArrowUp: index - 1, Home: 0, End: rows.length - 1 }[event.key]];
      if (next) { row.tabIndex = -1; next.tabIndex = 0; next.focus(); }
    } else return;
    event.preventDefault();
  });
  function applyFilter(text) {
    if (!S.rv) return;
    $("lb-hit-filter").value = text; S.rv.filter = text.trim(); S.rv.offset = 0; loadHits();
  }
  $("lb-hit-filter-apply").addEventListener("click", () => applyFilter($("lb-hit-filter").value));
  $("lb-hit-filter").addEventListener("keydown", (event) => { if (event.key === "Enter") { event.preventDefault(); applyFilter($("lb-hit-filter").value); } });
  $("lb-filter-clear").addEventListener("click", () => { applyFilter(""); $("lb-hit-filter").focus(); });
  $("lb-hits-previous").addEventListener("click", () => { S.rv.offset = Math.max(0, S.rv.offset - S.defs.limits.hits); loadHits(); });
  $("lb-hits-next").addEventListener("click", () => { S.rv.offset += S.defs.limits.hits; loadHits(); });
  $("lb-clear-selection").addEventListener("click", () => { S.rv.selected = new Set(); renderHits(); });
  $("lb-copy-query").addEventListener("click", async () => {
    const id = S.resultId, query = S.rv.queryId;
    try {
      const sequence = await get("result/sequence", { result: id, role: "query", id: query, full: 1 });
      if (id !== S.resultId || query !== S.rv.queryId) return;
      copy(`>${sequence.name}\n${sequence.residues}\n`, "Query FASTA copied.");
    } catch (error) { resultFailed(error, id); }
  });

  function renderOverview() {
    const rv = S.rv, r = S.result, page = rv.hits;
    $("lb-overview").hidden = !(r.has_overview && page?.rows.length);
    if ($("lb-overview").hidden) return;
    const bands = S.defs.score_band_bits, layout = M.overviewLayout(rv.query, page.rows, bands);
    setText($("lb-overview-note"), `Best HSP of each hit on this page, in query coordinates (${r.query_unit}). Select a bar to read its alignment. SVG and HTML exports draw every HSP in scope.`);
    $("lb-score-legend").replaceChildren(...M.scoreLegend(bands).map((entry) => el("span", null, el("i", { class: "lb-score-" + entry.band }), entry.label)));
    const drawing = svg("svg", { viewBox: `0 0 ${layout.width} ${layout.height}`, role: "group", "aria-label": "Best HSP of each hit along the query" });
    drawing.append(svg("line", { x1: layout.axis.x1, x2: layout.axis.x2, y1: layout.axis.y, y2: layout.axis.y, class: "lb-axis" }));
    for (const tick of layout.ticks) drawing.append(svg("text", { x: tick.x, y: 10, class: "lb-axis-text", "text-anchor": tick.anchor }, tick.label));
    for (const row of layout.rows) {
      const label = svg("text", { x: 0, y: row.y + 5, class: "lb-overview-label" }, row.label);
      label.append(svg("title", {}, row.name));
      const bar = svg("rect", { x: row.x, y: row.y - 3, width: row.width, height: 8, rx: 2, class: "lb-score-" + row.band, tabindex: 0, role: "button", "aria-label": row.title });
      bar.append(svg("title", {}, row.title));
      bar.addEventListener("click", () => openAlignment(row.id));
      bar.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); openAlignment(row.id); } });
      drawing.append(label, bar, svg("text", { x: row.valueX, y: row.y + 5, class: "lb-axis-text" }, row.bits));
    }
    $("lb-overview-plot").replaceChildren(drawing);
  }

  async function openAlignment(hit, hsp = 0, column = 0) {
    const rv = S.rv, id = S.resultId;
    if (!S.result.has_alignments) return;
    const generation = ++rv.alignGen;
    try {
      const page = await get("result/alignment", { result: id, hit, hsp, column });
      if (id !== S.resultId || generation !== rv.alignGen) return;
      rv.alignment = page;
      renderAlignment();
      const focus = document.activeElement;
      if (active() && S.view === "results" && !document.querySelector("dialog[open]") && (!$("lb-alignment").contains(focus) || focus.disabled)) {
        $("lb-alignment-title").focus({ preventScroll: true });
        $("lb-alignment").scrollIntoView?.({ block: "start" });
      }
    } catch (error) {
      if (id !== S.resultId || generation !== rv.alignGen) return;
      if (error.status === 410) return resultGone(id);
      note($("lb-results-error"), failure(error));
    }
  }
  function renderAlignment() {
    const page = S.rv.alignment, columns = M.columnRange(page, S.defs.limits.alignment_columns);
    $("lb-alignment").hidden = false; note($("lb-alignment-error"), "");
    setText($("lb-alignment-title"), `Alignment: ${page.hit_name}`);
    $("lb-alignment-title").title = visible(page.hit_name);
    setText($("lb-alignment-stats"), M.alignmentStats(page, M.programOf(S.defs, S.result.program)));
    $("lb-hsp-previous").disabled = page.hsp_index === 0; $("lb-hsp-next").disabled = page.hsp_index + 1 >= page.hsp_count;
    $("lb-hsp-previous").hidden = $("lb-hsp-next").hidden = page.hsp_count < 2;
    setText($("lb-alignment-columns"), columns.text);
    setText($("lb-copy-alignment"), columns.hasNext || columns.hasPrevious ? "Copy visible segment" : "Copy alignment");
    $("lb-columns-previous").disabled = !columns.hasPrevious; $("lb-columns-next").disabled = !columns.hasNext;
    $("lb-columns-previous").hidden = $("lb-columns-next").hidden = !columns.hasPrevious && !columns.hasNext;
    setText($("lb-alignment-text"), M.alignmentText(page));
    for (const row of $("lb-hit-rows")?.children || []) {
      const current = Number(row.dataset.hit) === page.hit;
      row.classList.toggle("lb-current", current); row.tabIndex = current ? 0 : -1;
    }
  }
  const alignmentStep = (hsp, column) => () => { const a = S.rv.alignment; openAlignment(a.hit, a.hsp_index + hsp, hsp ? 0 : Math.max(0, a.offset + column * S.defs.limits.alignment_columns)); };
  $("lb-hsp-previous").addEventListener("click", alignmentStep(-1, 0)); $("lb-hsp-next").addEventListener("click", alignmentStep(1, 0));
  $("lb-columns-previous").addEventListener("click", alignmentStep(0, -1)); $("lb-columns-next").addEventListener("click", alignmentStep(0, 1));
  $("lb-copy-alignment").addEventListener("click", () => {
    const a = S.rv.alignment, columns = M.columnRange(a, S.defs.limits.alignment_columns);
    copy(`${a.hit_name}\n${M.alignmentStats(a, M.programOf(S.defs, S.result.program))}\n${columns.text}\n\n${M.alignmentText(a)}`, "Alignment copied.");
  });

  // Source inspector and run details: literal text in definition lists, raw JSON on demand.
  function sourceFacts(title, sequence, molecule, template) {
    const p = sequence.provenance || {}, list = el("dl", { class: "lb-facts" });
    facts(list, [["Local ID", sequence.id, true], ["Length", `${M.count(sequence.length)} ${M.unitOf(S.defs, molecule)}`], ["Molecule", molecule],
      ["Source file", p.source], ["Record", p.record], ["Original header", p.originalHeader], ["Location", p.location, true],
      // Only GenBank records were named by the template; FASTA keeps its header.
      ["GenBank name template", p.location || p.recordFields ? template.fields.join(template.delimiter) || "Fallback identifier" : null],
      ["Supplied translation", p.location && p.suppliedTranslation != null ? p.suppliedTranslation ? "Yes" : "No" : null],
      ...Object.entries(p.recordFields || {}).map(([key, value]) => [key, value]),
      ...Object.entries(p.qualifiers || {}).map(([key, values]) => ["/" + key, values.join("\n"), key === "translation"]),
      ["Processing notes", (p.processingNotes || []).join("\n")]]);
    return el("section", { class: "lb-source" }, el("h3", { text: title }), el("p", { class: "lb-selectable lb-source-name", text: sequence.name }), list);
  }
  $("lb-inspect").addEventListener("click", async () => {
    const id = S.resultId, hit = [...S.rv.selected][0];
    try {
      const source = await get("result/subject", { result: id, hit });
      if (id !== S.resultId || !active() || S.view !== "results" || S.rv.selected.size !== 1 || !S.rv.selected.has(hit)) return;
      $("lb-inspect-body").replaceChildren(sourceFacts("Query", source.query, source.query_molecule, S.result.query.template),
        sourceFacts("Subject", source.subject, source.subject_molecule, S.result.subject.template));
      const provenance = { query: source.query.provenance, subject: source.subject.provenance };
      setText($("lb-inspect-json"), visibleJson(provenance));
      S.inspectText = ["query", "subject"].map((side) => `${side === "query" ? "Query" : "Subject"}: ${source[side].name}\n${source[side].id} · ${source[side].length} ${M.unitOf(S.defs, source[side + "_molecule"])}`).join("\n") + "\n\n" + JSON.stringify(provenance, null, 2);
      openDialog($("lb-inspect-dialog"));
    } catch (error) { resultFailed(error, id); }
  });
  $("lb-inspect-copy").addEventListener("click", () => copy(S.inspectText, "Source details copied."));
  $("lb-run-details").addEventListener("click", () => {
    const d = S.result.details, threads = d.arguments[d.arguments.indexOf("-num_threads") + 1];
    facts($("lb-details-facts"), [["Program", `${d.program} · task ${d.task}`], ["BLAST+ version", M.versionOnly(d.version)], ["Threads", d.arguments.includes("-num_threads") ? threads : null],
      ["Query", `${d.query.name} · ${M.itemLine(S.defs, d.query)}`], ["Subject", `${d.subject.name} · ${M.itemLine(S.defs, d.subject)}`],
      ["Counts", `${M.plural(S.result.query_count, "query", "queries")} · ${M.plural(S.result.hit_count, "subject hit")} · ${M.plural(S.result.hsp_count, "HSP")}`],
      ["Started", M.when(d.started)],
      ["Timings", `preparation ${M.seconds(d.preparation_seconds)} · engine ${M.seconds(d.engine_seconds)} · formatting ${M.seconds(d.formatting_seconds)} · indexing ${M.seconds(d.indexing_seconds)} · first table ${M.seconds(d.first_table_seconds)}`],
      ["Search parameters (file paths omitted)", M.commandLine(d.arguments), true], ["Formatter parameters (file paths omitted)", M.commandLine(d.formatter_arguments), true], ["Working directory", d.working_directory, true],
      ["BLAST+ messages", d.backend_warnings.join("\n")]]);
    setText($("lb-details-json"), visibleJson(d));
    openDialog($("lb-details-dialog"));
  });
  $("lb-details-copy").addEventListener("click", () => copy(JSON.stringify(S.result.details, null, 2), "Run details copied."));
  $("lb-dismiss").addEventListener("click", async () => {
    const id = S.resultId;
    if (!await confirm({ title: "Dismiss result?", text: LOSS, detail: "Saved Library items remain.", safe: "Keep result", go: "Dismiss result", danger: true })) return;
    try { await post("result/dismiss", { result: id }); poll(); } catch (error) { resultFailed(error, id); }
  });

  // ------------------------------------------------------------------ export dialog
  const exportFormat = () => M.exportFormats(S.defs, S.result).find((f) => f.id === S.exp.format);
  const exportView = () => ({ queryId: S.rv.queryId, appliedFilter: S.rv.filter, selected: S.rv.selected });
  $("lb-export").addEventListener("click", () => {
    const rv = S.rv;
    S.exp = { format: "csv", allQueries: !rv.queryId, selectedOnly: false, useFilter: !!rv.filter, options: M.withSemantics(S.defs, "hits"), confirmed: null, error: "" };
    $("lb-export-formats").replaceChildren(...M.exportFormats(S.defs, S.result).map((f) => el("label", { class: "lb-check" },
      el("input", { type: "radio", name: "lb-export-format", id: "lb-export-format-" + f.id, value: f.id, onchange: () => { S.exp.format = f.id; S.exp.confirmed = null; renderExport(); } }),
      el("span", null, el("strong", { text: f.label }), el("small", { text: f.note })))));
    editors.exp = fieldEditor($("lb-export-fields"), "lb-export-options", () => S.exp.options, (options) => { S.exp.options = options; renderExport(); });
    $("lb-export-typed-path").value = "";
    renderExport();
    openDialog($("lb-export-dialog"), $("lb-export-format-csv"));
  });
  function renderExport() {
    const x = S.exp, rv = S.rv, format = exportFormat(), view = exportView(), desktop = S.status?.desktop !== false;
    for (const f of M.exportFormats(S.defs, S.result)) $("lb-export-format-" + f.id).checked = f.id === x.format;
    note($("lb-export-note"), M.exportNote(format, S.result, S.defs));
    $("lb-export-scope").hidden = format.whole_run;
    $("lb-export-current").checked = !x.allQueries; $("lb-export-all").checked = x.allQueries;
    $("lb-export-current").disabled = !rv.queryId;
    setText($("lb-export-current-label"), rv.query && rv.queryId ? `Current query: ${M.middle(rv.query.name, 48)}` : "Current query (none selected)");
    $("lb-export-current-label").title = visible(rv.query?.name || "");
    $("lb-export-selected").disabled = !rv.selected.size;
    if (!rv.selected.size) x.selectedOnly = false;
    $("lb-export-selected").checked = x.selectedOnly;
    setText($("lb-export-selected-label"), `Only selected hits (${M.count(rv.selected.size)})`);
    $("lb-export-filter").disabled = !rv.filter; $("lb-export-filter").checked = x.useFilter && !!rv.filter;
    setText($("lb-export-filter-label"), rv.filter ? `Apply subject filter “${rv.filter}”` : "Apply subject filter (none applied)");
    $("lb-export-fields").hidden = !format.delimited;
    $("lb-export-typed").hidden = desktop;
    setText($("lb-export-go"), desktop ? "Choose destination…" : x.confirmed ? "Replace and export" : "Export");
    const problem = M.exportProblem(format, x, view, x.options);
    $("lb-export-go").disabled = !!problem || !!S.status?.operation || S.sending;
    note($("lb-export-error"), x.error || problem || (S.status?.operation ? "Wait for the running operation to finish before exporting." : ""));
    if (!x.confirmed) note($("lb-export-warning"), "");
  }
  $("lb-export-current").addEventListener("change", () => { S.exp.allQueries = false; renderExport(); });
  $("lb-export-all").addEventListener("change", () => { S.exp.allQueries = true; renderExport(); });
  $("lb-export-selected").addEventListener("change", () => { S.exp.selectedOnly = $("lb-export-selected").checked; renderExport(); });
  $("lb-export-filter").addEventListener("change", () => { S.exp.useFilter = $("lb-export-filter").checked; renderExport(); });
  $("lb-export-typed-path").addEventListener("input", () => { S.exp.confirmed = null; renderExport(); });
  $("lb-export-go").addEventListener("click", async () => {
    const x = S.exp, id = S.resultId, format = exportFormat(), desktop = S.status?.desktop !== false;
    const typed = $("lb-export-typed-path").value.trim();
    x.error = "";
    if (!desktop && !typed) { x.error = "Enter an absolute path for the exported file."; renderExport(); return; }
    S.sending = true; renderExport();
    try {
      const body = M.exportRequest(id, format, x, exportView(), x.options, "");
      const picked = await post("pick-destination", { format: format.id, program: S.result.program, path: desktop ? undefined : typed });
      if (picked.cancelled || id !== S.resultId || x !== S.exp || !$("lb-export-dialog").open) return;
      if (!desktop && typed !== $("lb-export-typed-path").value.trim()) return;
      // A typed path gets one explicit confirmation before it replaces a file; the native
      // save panel has already asked.
      if (!desktop && picked.exists && x.confirmed !== picked.path) {
        x.confirmed = picked.path;
        return note($("lb-export-warning"), `${picked.name} already exists there. Click “Replace and export” to overwrite it.`);
      }
      await post("result/export", { ...body, destination: picked.path });
      $("lb-export-dialog").close(); poll();
    } catch (error) {
      if (error.status === 410) return resultGone(id);
      x.error = failure(error);
    } finally { S.sending = false; if ($("lb-export-dialog").open) renderExport(); }
  });

  // ------------------------------------------------------------------ library
  // Pinning changes on operation/result transitions even if the saved files do not.
  const libraryKey = () => JSON.stringify([S.status?.library.revision, S.operationId, S.resultId]);
  async function loadLibrary() {
    const generation = ++S.libraryGen;
    S.libraryKey = libraryKey();
    try {
      const library = await get("library");
      if (generation !== S.libraryGen) return;
      const revisionChanged = S.library && S.library.revision !== library.revision;
      S.library = library;
      note($("lb-library-error"), "");
      if (S.lib.selected && !library.items.some((i) => i.id === S.lib.selected)) selectItem(null);
      else if (S.lib.selected && revisionChanged) {
        const selected = S.lib.selected;
        selectItem(null); selectItem(selected);
      }
      for (const card of Object.values(cards)) card.refreshSaved();
      renderLibrary();
    } catch (error) { if (generation === S.libraryGen) { S.libraryKey = ""; note($("lb-library-error"), error.message); } }
  }
  const selectedItem = () => S.library?.items.find((i) => i.id === S.lib.selected) || null;
  function selectItem(id) {
    if (S.lib.selected === id) return;
    S.lib = { ...S.lib, selected: id, offset: 0, filter: "", page: null, sequence: null, gen: S.lib.gen + 1, sequenceGen: S.lib.sequenceGen + 1 };
    $("lb-seq-filter").value = "";
    note($("lb-seq-error"), "");
    $("lb-seq-range").textContent = "";
    $("lb-seq-previous").disabled = $("lb-seq-next").disabled = true;
    $("lb-sequences").replaceChildren();
    renderSequence();
    renderLibrary();
    if (id) loadSequences();
  }
  function renderLibrary() {
    const library = S.library;
    if (!library) return;
    $("lb-library-totals").replaceChildren(...S.defs.roles.map((role) => {
      const t = library.totals[role.id];
      return el("div", { class: "lb-total" }, el("strong", { text: role.folder }),
        el("span", { text: `${M.plural(t.count, "item")} · ${t.count && !t.accounted ? "size not fully measured" : M.bytes(t.bytes)}` }));
    }));
    $("lb-library-layout").hidden = !library.items.length;
    $("lb-library-empty").replaceChildren(...(library.items.length ? [] : [el("div", { class: "empty-state lb-empty" }, el("h3", { text: "Reusable local inputs." }),
      el("p", { text: "Save a query or database while searching, or create one here. Nothing is saved unless you ask." }),
      el("button", { type: "button", class: "secondary", text: "Create item…", onclick: openCreate }))]));
    if (changed("library-list", [library.items.map((i) => [i.id, i.name, i.sequence_count, i.in_use]), S.lib.selected])) {
      $("lb-library-list").replaceChildren(...S.defs.roles.flatMap((role) => {
        const items = library.items.filter((i) => i.role === role.id);
        return [el("h3", { class: "lb-library-group", text: role.folder }), ...(items.length ? items.map((item) => el("button", { type: "button",
          class: "lb-library-item" + (item.id === S.lib.selected ? " selected-preview" : ""), "aria-pressed": String(item.id === S.lib.selected), data: { item: item.id },
          onclick: () => { selectItem(item.id); $("lb-library-list").querySelector(".selected-preview")?.focus(); } },
          el("strong", { text: item.name, title: item.name }), el("span", { text: `${item.molecule} · ${M.plural(item.sequence_count, "sequence")}${item.in_use ? " · in use" : ""}` })))
          : [el("p", { class: "field-help lb-library-none", text: `No ${role.folder.toLowerCase()} yet.` })])];
      }));
    }
    renderItem();
  }
  function renderItem() {
    const item = selectedItem();
    $("lb-item").hidden = !item; $("lb-item-none").hidden = !!item;
    if (!item) return;
    setText($("lb-item-name"), item.name); $("lb-item-name").title = visible(item.name);
    if (changed("item-facts", item)) facts($("lb-item-facts"), [["Type", `${item.molecule === "protein" ? "Protein" : "Nucleotide"} ${item.role === "query" ? "query" : "database"}`],
      ["Created", M.when(item.created)], ["Sequences", `${M.count(item.sequence_count)} · ${M.count(item.total_length)} ${M.unitOf(S.defs, item.molecule)} in total`],
      ["Disk use", item.bytes == null ? "Not measured yet. Click Refresh to measure." : `${M.bytes(item.bytes)} on disk`],
      ["Sources", item.sources.join(", ")], ["Compatible programs", item.programs.join(", ")], ["Database built with", item.database_version && "BLAST+ " + M.versionOnly(item.database_version)],
      ["GenBank names", item.template.fields.join(item.template.delimiter)]]);
    renderLocks();
  }
  // What the running operation and the current result forbid in the Library.
  function renderLocks() {
    const item = selectedItem(), st = S.status, busy = !!st?.operation || !st;
    $("lb-library-refresh").disabled = $("lb-library-create").disabled = busy;
    if (!item || !S.draft) return;
    const target = M.programForItem(S.defs, item, S.draft.program);
    $("lb-item-use").disabled = !target || st?.operation?.kind === "search";
    note($("lb-item-use-note"), M.useInSearchNote(S.defs, item, S.draft.program));
    $("lb-item-rename").disabled = busy;
    $("lb-item-rebuild").hidden = item.role !== "database";
    const pinned = item.in_use || !!S.result?.pinned.includes(item.id);
    $("lb-item-rebuild").disabled = busy || pinned || st.toolchain.state !== "ready";
    $("lb-item-rebuild").title = st && st.toolchain.state !== "ready" ? "Rebuilding needs BLAST+." : "";
    $("lb-item-delete").disabled = busy || pinned;
    note($("lb-item-lock"), pinned ? S.result?.pinned.includes(item.id)
      ? "In use by the current result. Dismiss it before deleting, replacing or rebuilding this item."
      : "In use. Wait for the operation to finish before changing this item." : "");
  }
  async function loadSequences() {
    const lib = S.lib, id = lib.selected, generation = ++lib.gen;
    try {
      const page = await get(`library/${id}/sequences`, { offset: lib.offset, limit: S.defs.limits.sequences, filter: lib.filter });
      if (generation !== S.lib.gen || id !== S.lib.selected) return;
      S.lib.page = page; note($("lb-seq-error"), "");
      if (!page.rows.some((row) => row.id === S.lib.sequence?.id)) { S.lib.sequence = null; S.lib.sequenceGen++; }
      renderSequences();
    } catch (error) { if (generation === S.lib.gen) note($("lb-seq-error"), error.message); if (error.status === 404) loadLibrary(); }
  }
  function renderSequences() {
    const page = S.lib.page, range = M.pageRange(page.offset, page.limit, page.total);
    setText($("lb-seq-range"), page.total ? `${range.text}${page.filter ? " matching" : ""}` : "");
    $("lb-seq-previous").disabled = !range.hasPrevious; $("lb-seq-next").disabled = !range.hasNext;
    $("lb-sequences").replaceChildren(...(page.rows.length ? page.rows.map((row) => el("button", { type: "button", class: "lb-sequence-row" + (row.id === S.lib.sequence?.id ? " active" : ""),
      title: row.name, data: { sequence: row.id }, onclick: () => loadSequence(row.id) }, el("span", { class: "lb-sequence-name", text: row.name }), el("span", { class: "mono subtle", text: M.count(row.length) })))
      : [el("p", { class: "field-help", text: page.filter ? `No sequence names match “${page.filter}”.` : "This item has no sequences." })]));
    renderSequence();
  }
  async function loadSequence(sequence) {
    const id = S.lib.selected, generation = ++S.lib.sequenceGen;
    try {
      const data = await get(`library/${id}/sequences/${sequence}`, { full: 0 });
      if (generation !== S.lib.sequenceGen || id !== S.lib.selected) return;
      S.lib.sequence = data; note($("lb-seq-error"), "");
      for (const row of $("lb-sequences").children) row.classList?.toggle("active", row.dataset?.sequence === data.id);
      renderSequence();
    } catch (error) { if (generation === S.lib.sequenceGen) note($("lb-seq-error"), error.message); }
  }
  function renderSequence() {
    const s = S.lib.sequence;
    $("lb-sequence").hidden = !s;
    if (!s) return;
    setText($("lb-sequence-name"), s.name); $("lb-sequence-name").title = visible(s.name);
    setText($("lb-sequence-meta"), `${s.id} · ${M.count(s.length)} ${s.unit}`);
    setText($("lb-sequence-residues"), s.residues);
    note($("lb-sequence-truncated"), s.truncated ? `Preview shows the first ${M.count(S.defs.limits.preview_residues)} residues; Copy includes the full sequence.` : "");
    const p = s.provenance || {};
    facts($("lb-sequence-facts"), [["Source file", p.source], ["Record", p.record], ["Original header", p.originalHeader], ["Location", p.location, true],
      ["Supplied translation", p.location && p.suppliedTranslation != null ? p.suppliedTranslation ? "Yes" : "No" : null],
      ...Object.entries(p.recordFields || {}), ...Object.entries(p.qualifiers || {}).map(([key, values]) => ["/" + key, values.join("\n"), key === "translation"]),
      ["Processing notes", (p.processingNotes || []).join("\n")]]);
  }
  $("lb-sequence-copy").addEventListener("click", async () => {
    const id = S.lib.selected, s = S.lib.sequence;
    try { const full = await get(`library/${id}/sequences/${s.id}`, { full: 1 });
      if (id === S.lib.selected && s === S.lib.sequence) copy(`>${full.name}\n${full.residues}\n`, "Full sequence copied as FASTA."); }
    catch (error) { note($("lb-seq-error"), error.message); }
  });
  $("lb-seq-filter").addEventListener("input", debounce(() => { S.lib.filter = $("lb-seq-filter").value.trim(); S.lib.offset = 0; if (S.lib.selected) loadSequences(); }));
  $("lb-seq-previous").addEventListener("click", () => { S.lib.offset = Math.max(0, S.lib.page.offset - S.defs.limits.sequences); loadSequences(); });
  $("lb-seq-next").addEventListener("click", () => { S.lib.offset = S.lib.page.offset + S.defs.limits.sequences; loadSequences(); });
  // A Library action that starts an operation; refusals are explained beside the list.
  async function libraryAction(path, body) {
    try { await post(path, body); note($("lb-library-error"), ""); poll(); return true; }
    catch (error) { note($("lb-library-error"), failure(error)); if (error.status === 404 || error.body.pinned) loadLibrary(); return false; }
  }
  $("lb-library-refresh").addEventListener("click", () => libraryAction("library/refresh"));
  $("lb-item-rebuild").addEventListener("click", () => libraryAction(`library/${S.lib.selected}/rebuild`));
  $("lb-item-delete").addEventListener("click", async () => {
    const item = selectedItem();
    if (await confirm({ title: `Delete “${item.name}”?`, text: "This removes Kblast's copy. Original files are not affected.", safe: "Cancel", go: "Delete", danger: true })) libraryAction(`library/${item.id}/delete`);
  });
  $("lb-item-use").addEventListener("click", () => {
    const item = selectedItem(), side = item.role === "query" ? "query" : "subject", program = M.programForItem(S.defs, item, S.draft.program);
    const switched = program !== S.draft.program;
    if (switched) setProgram(program);
    S.draft[side].kind = "saved"; S.draft[side].savedId = item.id;
    fieldError(""); renderDraft(); switchView("search");
    notify(`${item.name} is set as the ${side === "query" ? "query" : "subject database"}.${switched ? ` Program: ${program}.` : ""}`);
  });
  $("lb-item-rename").addEventListener("click", () => {
    S.renaming = selectedItem();
    $("lb-rename-name").value = S.renaming.name; note($("lb-rename-error"), "");
    openDialog($("lb-rename-dialog"), $("lb-rename-name"));
  });
  $("lb-rename-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (S.sending) return;
    const name = $("lb-rename-name").value.trim();
    if (!name) return note($("lb-rename-error"), "Enter a name.");
    // A rename never replaces: a taken name is simply refused with the server's sentence.
    S.sending = $("lb-rename-submit").disabled = true;
    try { await post(`library/${S.renaming.id}/rename`, { name }); $("lb-rename-dialog").close(); poll(); }
    catch (error) { note($("lb-rename-error"), failure(error)); }
    finally { S.sending = $("lb-rename-submit").disabled = false; }
  });

  // ------------------------------------------------------------------ create item
  const newCreate = () => ({ role: "query", molecule: null, name: "", input: M.newSide(S.defs, S.prefs, "protein") });
  function openCreate() {
    S.create = newCreate();
    $("lb-create-name").value = ""; note($("lb-create-error"), "");
    cards.create.fail("");
    renderCreate();
    openDialog($("lb-create-dialog"), $("lb-create-role-query"));
  }
  function renderCreate() {
    const c = S.create, st = S.status;
    for (const role of S.defs.roles) $("lb-create-role-" + role.id).checked = role.id === c.role;
    for (const molecule of S.defs.molecules) $("lb-create-molecule-" + molecule.id).checked = molecule.id === c.molecule;
    $("lb-create-card").hidden = !c.molecule;
    if (c.molecule) cards.create.update();
    const needsTools = c.role === "database" && st?.toolchain.state !== "ready";
    $("lb-create-submit").disabled = !c.molecule || !c.name.trim() || needsTools || !!st?.operation || S.sending;
    if (needsTools) note($("lb-create-error"), "Creating a Saved Database needs BLAST+, which is not ready. A Saved Query can be created without it.");
    else if (st?.operation) note($("lb-create-error"), "Wait for the running operation to finish before creating an item.");
    else if ($("lb-create-error").dataset.kind !== "server") note($("lb-create-error"), "");
  }
  function buildCreate() {
    S.create = newCreate();
    const created = (text, kind) => { $("lb-create-error").dataset.kind = kind || ""; note($("lb-create-error"), text); };
    $("lb-create-roles").replaceChildren(...S.defs.roles.map((role) => el("label", { class: "lb-segment" },
      el("input", { type: "radio", name: "lb-create-role", id: "lb-create-role-" + role.id, value: role.id, onchange: () => { S.create.role = role.id; created(""); renderCreate(); } }),
      el("span", { text: role.id === "query" ? "Query" : "Database" }))));
    $("lb-create-molecules").replaceChildren(...S.defs.molecules.map((molecule) => el("label", { class: "lb-check" },
      el("input", { type: "radio", name: "lb-create-molecule", id: "lb-create-molecule-" + molecule.id, value: molecule.id, onchange: () => {
        const c = S.create;
        c.molecule = molecule.id;
        if (!c.input.templateEdited) c.input.template = M.templateFor(S.defs, S.prefs, molecule.id);
        else c.input.template.fields = c.input.template.fields.filter((field) => S.defs.name_fields[molecule.id].includes(field));
        c.input.preview = null; created(""); renderCreate();
      } }), el("span", { text: molecule.label }))));
    cards.create = inputCard("create", $("lb-create-card"), { title: "Sequences", heading: "h3", allowSaved: false, changed: () => { created(""); renderCreate(); },
      side: () => S.create.input, role: () => S.create.role, molecule: () => S.create.molecule });
    $("lb-create-name").addEventListener("input", () => { S.create.name = $("lb-create-name").value; created(""); renderCreate(); });
    $("lb-create-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      if (S.sending) return;
      const problems = M.createProblems(S.create);
      if (problems.length) return created(problems[0].message);
      let replacing = null;
      for (;;) {
        S.sending = true; renderCreate();
        try {
          await post("library", M.createRequest(S.create, replacing));
          $("lb-create-dialog").close(); switchView("library"); poll();
          return;
        } catch (error) {
          if (error.body.conflict && await askCollision(error.body.conflict)) { replacing = error.body.conflict.id; continue; }
          if (error.body.conflict) $("lb-create-name").focus(); else created(failure(error), "server");
          return;
        } finally { S.sending = false; if ($("lb-create-dialog").open) renderCreate(); }
      }
    });
    $("lb-library-create").addEventListener("click", openCreate);
  }

  // ------------------------------------------------------------------ settings dialog
  function renderSettings() {
    const st = S.status, t = st?.toolchain;
    if (!st) { setText($("lb-tools-summary"), "Local BLAST Search is not available."); return; }
    const tools = M.toolsReady(t), helper = !st.supervisor.available;
    setText($("lb-tools-summary"), helper ? "Local BLAST operations are disabled." : t.state === "unchecked" ? "BLAST+ has not been checked yet."
      : t.state === "missing" ? "BLAST+ was not found. Choose the bin folder that holds blastp and the other BLAST+ programs."
      : t.state === "checking" ? "Checking BLAST+ executables…" : `${t.version ? "BLAST+ " + t.version : "BLAST+"} · ${tools.ready} of ${tools.total} tools ready${t.state === "ready" && !t.qualified ? " · not qualified" : ""}`);
    setText($("lb-tools-source"), t.detail || (t.folder ? `Folder: ${t.folder}` : t.state === "missing" ? "Kblast looked in PATH, /opt/homebrew/bin, /usr/local/bin and /usr/local/ncbi/blast/bin."
      : "No BLAST+ folder has been found yet."));
    note($("lb-tools-message"), helper ? st.supervisor.message : t.state === "missing" ? "" : t.message || (t.state === "ready" && !t.qualified
      ? `Kblast is qualified with BLAST+ 2.17.0+. Version ${t.version} runs, but its results have not been checked against Kblast's tests.` : ""));
    if (changed("tools", [t.tools, t.message])) $("lb-tools").replaceChildren(...Object.entries(t.tools).map(([name, tool]) => el("tr", { title: tool.path || "" },
      el("td", { class: "mono", text: name }),
      el("td", null, el("span", { class: "lb-tool-state " + (tool.problem ? "missing" : tool.path ? "ready" : "unknown"), text: tool.problem ? (tool.path ? "Problem" : "Not found") : tool.path ? "Ready" : "Not checked" }),
        tool.problem && tool.problem !== t.message ? el("span", { class: "row-error", text: tool.problem }) : null),
      el("td", { class: "mono", text: M.versionOnly(tool.version) || "—" }))));
    // Nothing to list until a folder has been found.
    $("lb-tool-scroll").hidden = t.state === "missing";
    const reason = helper ? "" : st.operation ? "Wait for the running operation to finish before changing BLAST+."
      : st.result ? "Dismiss the current result before changing the BLAST+ used for its exports." : "";
    const locked = helper || !!reason;
    for (const id of ["lb-tools-check", "lb-tools-folder", "lb-tools-shared", "lb-tools-discover", "lb-tools-typed-apply"]) $(id).disabled = locked;
    $("lb-tools-shared").hidden = !(t.shared_available && t.source !== "shared");
    $("lb-tools-discover").hidden = !(t.source === "configured" || t.source === "shared");
    $("lb-tools-folder").hidden = !st.desktop; $("lb-tools-typed").hidden = st.desktop;
    note($("lb-tools-locked"), reason);
    setText($("lb-pref-cores"), `of ${st.cores}`);
    setText($("lb-library-root"), st.library.root);
    $("lb-library-reveal").hidden = !st.desktop;
    if (S.library) setText($("lb-library-root-totals"), S.defs.roles.map((role) => `${role.folder}: ${M.plural(S.library.totals[role.id].count, "item")}`).join(" · "));
  }
  async function toolAction(path, body) {
    note($("lb-tools-error"), "");
    try { await post(path, body); poll(); }
    catch (error) { note($("lb-tools-error"), failure(error)); poll(); }
  }
  async function chooseFolder(path) {
    if (path === "") return note($("lb-tools-error"), "Enter the absolute path of the BLAST+ bin folder.");
    note($("lb-tools-error"), "");
    try {
      const picked = await post("pick-folder", path === undefined ? {} : { path });
      if (!picked.cancelled) await toolAction("toolchain/folder", { path: picked.path });
    } catch (error) { note($("lb-tools-error"), error.message); }
  }
  function resetPreferenceEditors() {
    S.prefDraft = { protein: M.cloneTemplate(S.prefs.protein_template), nucleotide: M.cloneTemplate(S.prefs.nucleotide_template) };
    $("lb-pref-threads").value = S.prefs.threads;
    editors.protein.render(); editors.nucleotide.render();
  }
  // Saved as they change. Defaults reach only the parts of the draft the user has not touched.
  let preferenceWrites = Promise.resolve();
  function savePreferences(change) {
    // Write edits in input order. Each reply contains all three preferences.
    const snapshot = JSON.parse(JSON.stringify(change));
    preferenceWrites = preferenceWrites.then(() => persistPreferences(snapshot));
  }
  async function persistPreferences(change) {
    try {
      S.prefs = await post("preferences", change);
      note($("lb-pref-error"), "");
      if (!S.draft.threadsEdited) S.draft.settings.threads = S.prefs.threads;
      for (const side of ["query", "subject"]) if (!S.draft[side].templateEdited) S.draft[side].template = M.templateFor(S.defs, S.prefs, M.sideMolecule(S.defs, S.draft.program, side));
      renderDraft();
    } catch (error) { note($("lb-pref-error"), error.message); }
  }
  function buildSettings() {
    S.prefDraft = { protein: M.cloneTemplate(S.prefs.protein_template), nucleotide: M.cloneTemplate(S.prefs.nucleotide_template) };
    for (const molecule of ["protein", "nucleotide"]) {
      const save = debounce(() => savePreferences({ [molecule + "_template"]: S.prefDraft[molecule] }), 400);
      editors[molecule] = templateEditor($("lb-pref-" + molecule), "lb-pref-" + molecule, () => molecule, () => S.prefDraft[molecule], save);
    }
    resetPreferenceEditors();
    const show = () => { note($("lb-tools-error"), ""); renderSettings(); openDialog($("lb-settings-dialog")); };
    for (const id of ["lb-settings-button", "lb-tool-chip", "lb-setup-settings"]) $(id).addEventListener("click", show);
    $("lb-pref-threads").addEventListener("change", () => {
      const threads = Number($("lb-pref-threads").value);
      if (!Number.isInteger(threads) || threads < 1) return note($("lb-pref-error"), "Default threads must be a whole number of 1 or more.");
      savePreferences({ threads });
    });
    $("lb-tools-check").addEventListener("click", () => toolAction("toolchain/check"));
    $("lb-tools-shared").addEventListener("click", () => toolAction("toolchain/source", { source: "shared" }));
    $("lb-tools-discover").addEventListener("click", () => toolAction("toolchain/source", { source: "discover" }));
    $("lb-tools-folder").addEventListener("click", () => chooseFolder());
    $("lb-tools-typed-apply").addEventListener("click", () => chooseFolder($("lb-tools-typed-path").value.trim()));
    $("lb-setup-folder").addEventListener("click", () => { show(); if (S.status?.desktop) chooseFolder(); else $("lb-tools-typed-path").focus(); });
    $("lb-library-reveal").addEventListener("click", () => reveal(S.status.library.root));
  }

  // ------------------------------------------------------------------ closing the window
  // The server vetoes a close while Local is busy or holds a result and says so in the status
  // snapshot. Esc and Keep working decline; only the explicit button confirms.
  function syncClose(requested) {
    const dialog = $("lb-close-dialog");
    if (!requested) { if (dialog.open && !S.closeBusy) dialog.close(); return; }
    setText($("lb-close-title"), requested.reason === "busy" ? "Cancel the Local BLAST operation and close?" : "Close Kblast?");
    setText($("lb-close-text"), requested.reason === "busy" ? "Kblast stops its own processes before temporary files are removed. Completed saves remain in the Library."
      : "The current Local BLAST result and its unsaved inputs will be discarded. Export first to keep them.");
    $("lb-close-ncbi").hidden = !requested.ncbi_active;
    if (dialog.open) return;
    note($("lb-close-error"), "");
    openDialog(dialog, $("lb-close-keep"));
  }
  async function answerClose(confirmed) {
    if (S.closeBusy) return;
    S.closeBusy = true;
    $("lb-close-keep").disabled = $("lb-close-confirm").disabled = true;
    try {
      const answer = await post("close", { confirm: confirmed });
      S.closeFloor = pollSent;
      $("lb-close-dialog").close();
      if (confirmed && !answer.closing) notify("Local BLAST work was stopped. This browser tab stays open.");
    } catch (error) { note($("lb-close-error"), error.message); }
    S.closeBusy = false;
    $("lb-close-keep").disabled = $("lb-close-confirm").disabled = false;
    poll();
  }
  $("lb-close-keep").addEventListener("click", () => answerClose(false));
  $("lb-close-confirm").addEventListener("click", () => answerClose(true));
  $("lb-close-dialog").addEventListener("cancel", (event) => { event.preventDefault(); answerClose(false); });

  // ------------------------------------------------------------------ start
  // Launch only watches the status snapshot. Definitions, preferences and the Library are read
  // when the Local tab is first opened, and BLAST+ is probed then, never before.
  async function open() {
    S.opened = true;
    if (S.defs || S.loading) return checkTools();
    S.loading = true;
    let loaded = null;
    try { loaded = await Promise.all([get("definitions"), get("preferences")]); } catch (error) { S.unavailable = error.message; }
    S.loading = false;
    if (loaded) {
      [S.defs, S.prefs] = loaded;
      S.draft = M.newDraft(S.defs, S.prefs);
      buildSearch(); buildCreate(); buildSettings();
      renderDraft();
      if (S.rv) { S.rv.sort = S.defs.sorts[0].id; renderResult(); loadQueries(); }
      loadLibrary();
    }
    renderStatus(); checkTools();
  }
  document.addEventListener("keydown", (event) => {
    if (!active() || !(event.metaKey || event.ctrlKey) || document.querySelector("dialog[open]")) return;
    if (event.key === "Enter" && S.view === "search") { event.preventDefault(); runSearch(); }
    else if (event.key === "." && S.status?.operation) { event.preventDefault(); cancelOperation(); }
  });
  window.kblastLocal = { requestClose: poll };
  window.kblastWorkspace.onChange((name) => { if (name === "local") open(); });
  renderStatus();
  poll();
  if (active()) open();
})();
