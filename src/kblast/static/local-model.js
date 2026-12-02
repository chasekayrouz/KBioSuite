"use strict";
// Pure view model of Local BLAST Search: no DOM, no network, no clock. Shared by local.js and
// the node tests. Wire shapes are those of the kblast.local.routes contract.
const KblastLocalModel = (() => {
  const SETTING_LABELS = { threads: "Threads", word_size: "Word size", matrix: "Scoring matrix",
    reward: "Match reward", penalty: "Mismatch penalty", identity: "Minimum identity %",
    gap_open: "Gap open cost", gap_extend: "Gap extend cost", filtering: "Low-complexity filter",
    soft_masking: "Soft masking", coverage: "Minimum HSP query coverage %", strand: "Query strand" };
  const CHOICE_LABELS = { "": "Default", default: "Default", yes: "On", no: "Off", true: "On",
    false: "Off", both: "Both", plus: "Plus", minus: "Minus" };
  const MODE_NOTES = { table: "Sortable hit table. Pairwise text and XML are available to export.",
    alignments: "Hit table with pairwise alignments on demand.",
    overview: "Adds a graphical overview of the hits along each query.",
    csv: "Writes one CSV file. No interactive result is kept." };
  const FORMAT_NOTES = { csv: "Comma-separated rows with the fields you choose.",
    tsv: "Tab-separated rows with the fields you choose.",
    html: "One self-contained page that opens without Kblast.",
    xml: "The complete recorded BLAST report as XML.",
    text: "The complete recorded BLAST report as pairwise text.",
    fasta: "Each matching subject once, full length, with its full name.",
    svg: "The query overview with every HSP in scope." };

  // ---------------------------------------------------------------- numbers and text
  const DECIMAL = /^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$/;
  const HEXADECIMAL = /^[+-]?0x(?:[0-9A-Fa-f]+(?:\.[0-9A-Fa-f]*)?|\.[0-9A-Fa-f]+)(?:[pP][+-]?[0-9]+)?$/;
  // The server's number grammar: what the reference accepted, not what Number() accepts.
  function finiteNumber(text) {
    if (typeof text !== "string") return null;
    let value;
    if (DECIMAL.test(text)) value = Number(text);
    else if (HEXADECIMAL.test(text)) {
      const [, sign, whole = "", fraction = "", exponent = "0"] =
        /^([+-]?)0x([0-9A-Fa-f]*)\.?([0-9A-Fa-f]*)(?:[pP]([+-]?[0-9]+))?$/.exec(text);
      value = parseInt(whole + fraction || "0", 16) * 2 ** (Number(exponent) - 4 * fraction.length);
      if (sign === "-") value = -value;
    } else return null;
    return Number.isFinite(value) ? value : null;
  }
  const count = (value) => value == null ? "—" : Number(value).toLocaleString("en-US");
  const fixed = (value, digits = 1) => value == null ? "—"
    : Number(value).toLocaleString("en-US", { maximumFractionDigits: digits });
  // Scientific notation only below 0.001, so 2.7 does not read as 2.70e+0.
  function evalue(value) {
    if (value == null) return "—";
    const n = Number(value);
    return n === 0 ? "0" : n < 1e-3 ? n.toExponential(2) : n < 1 ? String(Number(n.toPrecision(2))) : n < 10 ? n.toFixed(1) : n.toFixed(0);
  }
  // A fixed number of decimals keeps a numeric column aligned (95.0 above 86.7).
  const decimal = (value, digits = 1) => value == null ? "—" : Number(value).toFixed(digits);
  const plural = (n, one, many) => `${count(n)} ${Number(n) === 1 ? one : many || one + "s"}`;
  // Decimal units, as Finder reports sizes. Null means the item has not been measured.
  function bytes(value) {
    if (value == null) return "not measured";
    const units = ["bytes", "KB", "MB", "GB", "TB"];
    let n = Number(value), unit = 0;
    while (n >= 1000 && unit < units.length - 1) { n /= 1000; unit++; }
    return unit === 0 ? `${n} ${n === 1 ? "byte" : "bytes"}` : `${n >= 100 ? n.toFixed(0) : n.toFixed(1)} ${units[unit]}`;
  }
  function elapsed(seconds) {
    const total = Math.max(0, Math.floor(Number(seconds) || 0));
    return total < 60 ? `${total} s` : `${Math.floor(total / 60)} m ${String(total % 60).padStart(2, "0")} s`;
  }
  const seconds = (value) => value == null ? "—" : Number(value) < 0.1
    ? `${Math.round(Number(value) * 1000)} ms` : `${Number(value).toFixed(Number(value) < 10 ? 1 : 0)} s`;
  function middle(text, limit = 60) {
    text = String(text ?? "");
    if (text.length <= limit) return text;
    const head = Math.ceil((limit - 1) / 2);
    return text.slice(0, head) + "…" + text.slice(text.length - (limit - 1 - head));
  }
  const baseName = (path) => String(path).replace(/\/+$/, "").split("/").pop() || String(path);
  function utf8Length(text) {
    let total = 0;
    for (let i = 0; i < text.length; i++) {
      const code = text.charCodeAt(i);
      if (code >= 0xd800 && code < 0xdc00 && text.charCodeAt(i + 1) >= 0xdc00 && text.charCodeAt(i + 1) < 0xe000) {
        i++; total += 4;
      } else total += code < 0x80 ? 1 : code < 0x800 ? 2 : 3;
    }
    return total;
  }
  // A hint only: the server parses the text. Headerless text is one record named "unnamed".
  function pasteSummary(text, limit) {
    const trimmed = text.trim();
    if (!trimmed) return { records: 0, bytes: 0, tooLarge: false, text: "Raw sequence or multi-FASTA. Raw input becomes one record named unnamed." };
    const size = utf8Length(text);
    let headers = 0;
    for (const _ of text.matchAll(/(?:^|[\r\n])>/g)) headers++;
    const records = headers || 1;
    const tooLarge = limit != null && size >= limit;
    return { records, bytes: size, tooLarge, text: tooLarge
      ? `${bytes(size)} is too large to paste. Save this as a file and use Files.`
      : `${plural(records, "record")} · ${bytes(size)}${headers ? "" : " · raw sequence, named unnamed"}` };
  }
  function when(iso) {
    const date = new Date(iso);
    return Number.isNaN(date.getTime()) ? String(iso ?? "—") : date.toLocaleString("en-US");
  }

  // ---------------------------------------------------------------- definitions
  const programOf = (defs, id) => defs.programs.find((p) => p.id === id);
  const moleculeOf = (defs, id) => defs.molecules.find((m) => m.id === id);
  const unitOf = (defs, molecule) => moleculeOf(defs, molecule)?.unit || "";
  const roleFolder = (defs, role) => defs.roles.find((r) => r.id === role)?.folder || role;
  const sideRole = (side) => side === "query" ? "query" : "database";
  const sideMolecule = (defs, program, side) => programOf(defs, program)[side === "query" ? "query" : "subject"];
  // `tasks` are the defaults of a checked, ready BLAST+; without them the documented task shows.
  function programCaption(defs, program, tasks) {
    const p = programOf(defs, program);
    const task = tasks?.[program] || p.default_task;
    return `${p.query} query → ${p.subject} database · task ${task}${task === p.default_task ? "" : " (default of the installed BLAST+)"}`;
  }
  function genbankNote(molecule) {
    return molecule === "protein" ? "GenBank files: CDS proteins are extracted." : "GenBank files: whole nucleotide records are used.";
  }

  // ---------------------------------------------------------------- drafts
  const cloneTemplate = (t) => ({ fields: [...t.fields], delimiter: t.delimiter });
  function templateFor(defs, prefs, molecule) {
    const stored = prefs?.[molecule + "_template"];
    return cloneTemplate(stored || defs.name_templates[molecule]);
  }
  function newSide(defs, prefs, molecule, kind = "files") {
    return { kind, files: [], paste: "", savedId: null, save: false, name: "",
      template: templateFor(defs, prefs, molecule), templateEdited: false, preview: null };
  }
  function newDraft(defs, prefs) {
    const program = "blastp";
    return { program, query: newSide(defs, prefs, sideMolecule(defs, program, "query")),
      subject: newSide(defs, prefs, sideMolecule(defs, program, "subject")),
      settings: { ...defs.settings.defaults, threads: prefs?.threads || defs.settings.defaults.threads },
      threadsEdited: false,
      mode: defs.modes.find((m) => m.default).id,
      csv: { semantics: "hits", fields: [...defs.export_defaults.hits] }, csvDestination: null };
  }
  const ADVANCED = (defs) => defs.settings.rules.map((r) => r.name).filter((n) => n !== "threads");
  // Changing the program keeps E-value, target count and threads; resets the program-specific
  // settings; clears saved selections the new program cannot use; and gives a side whose
  // molecule changed the stored naming default for the new molecule.
  function changeProgram(draft, program, defs, prefs, items = []) {
    const next = { ...draft, program, settings: { ...draft.settings } };
    const changed = [];
    for (const name of ADVANCED(defs)) {
      if (next.settings[name] !== defs.settings.defaults[name]) changed.push(name);
      next.settings[name] = defs.settings.defaults[name];
    }
    const cleared = [];
    for (const side of ["query", "subject"]) {
      const molecule = sideMolecule(defs, program, side);
      const before = sideMolecule(defs, draft.program, side);
      const current = { ...draft[side] };
      if (molecule !== before) {
        current.template = templateFor(defs, prefs, molecule);
        current.templateEdited = false;
        current.preview = null;
      }
      const item = items.find((i) => i.id === current.savedId);
      if (current.savedId && !(item && item.role === sideRole(side) && item.molecule === molecule)) {
        cleared.push({ side, name: item?.name || "" });
        current.savedId = null;
      }
      next[side] = current;
    }
    const notes = [`Settings for ${program}: advanced options reset to the installed defaults.`];
    for (const c of cleared) notes.push(`Saved ${c.side === "query" ? "query" : "database"} selection cleared: ${c.name || "the item"} cannot be used with ${program}.`);
    return { draft: next, cleared, resetSettings: changed, announcement: notes.join(" ") };
  }
  function resetSettings(draft, defs, prefs) {
    return { ...draft, threadsEdited: false,
      settings: { ...defs.settings.defaults, threads: prefs?.threads || defs.settings.defaults.threads } };
  }

  // ---------------------------------------------------------------- saved items
  const compatibleItems = (items, role, molecule) => items.filter((i) => i.role === role && i.molecule === molecule);
  function hiddenItemsNote(items, role, molecule, program) {
    const hidden = items.filter((i) => i.role === role && i.molecule !== molecule);
    if (!hidden.length) return "";
    const kind = role === "query" ? (hidden.length === 1 ? "query" : "queries") : (hidden.length === 1 ? "database" : "databases");
    return `${count(hidden.length)} ${hidden[0].molecule} ${kind} hidden: not usable with ${program}.`;
  }
  function itemLine(defs, item) {
    return `${plural(item.sequence_count, "sequence")} · ${count(item.total_length)} ${unitOf(defs, item.molecule)}`;
  }
  // The program a saved item is used with: the current one when it fits, otherwise the one
  // that keeps the molecule of the other side (a protein query and a nucleotide database give
  // tblastn). null when no program takes the item.
  function programForItem(defs, item, program) {
    const side = item.role === "query" ? "query" : "subject", other = side === "query" ? "subject" : "query";
    if (sideMolecule(defs, program, side) === item.molecule) return program;
    const usable = defs.programs.filter((p) => p[side] === item.molecule);
    return (usable.find((p) => p[other] === programOf(defs, program)[other]) || usable[0])?.id || null;
  }
  function useInSearchNote(defs, item, program) {
    const target = programForItem(defs, item, program);
    if (target === program) return "";
    if (!target) return "No BLAST program can use this item.";
    const p = programOf(defs, target);
    return `Use in Search switches the program from ${program} to ${target} (${p.query} query → ${p.subject} database).`;
  }

  // ---------------------------------------------------------------- settings
  // A control exists only when the rule applies to the program and the installed program
  // documents its flag.
  function visibleSettings(defs, program, supported) {
    const flags = new Set(supported?.[program] || []);
    return defs.settings.rules.filter((r) => r.flags[program] != null && flags.has(r.flags[program])).map((r) => r.name);
  }
  function settingControls(defs, program, supported) {
    const visible = new Set(visibleSettings(defs, program, supported));
    return defs.settings.rules.filter((r) => r.name !== "threads" && visible.has(r.name)).map((r) => ({
      name: r.name, kind: r.kind, flag: r.flags[program],
      label: r.name === "filtering" ? `${SETTING_LABELS.filtering} (${r.flags[program] === "dust" ? "DUST" : "SEG"})` : SETTING_LABELS[r.name] || r.name,
      choices: r.choices.map((value) => ({ value, label: CHOICE_LABELS[value] ?? value })),
    }));
  }
  const probed = (supported) => Object.values(supported || {}).some((flags) => flags.length);
  function threadsVisible(defs, program, supported) {
    return !probed(supported) || visibleSettings(defs, program, supported).includes("threads");
  }
  // Settings as sent: text trimmed; a control that is not shown sends nothing, so a value the
  // installed program cannot take never reaches it.
  function settingsPayload(draft, defs, supported) {
    const visible = new Set(visibleSettings(defs, draft.program, supported));
    const out = { evalue: String(draft.settings.evalue).trim(), max_targets: Number(draft.settings.max_targets),
      threads: threadsVisible(defs, draft.program, supported) ? Number(draft.settings.threads) : 1 };
    for (const name of ADVANCED(defs)) if (visible.has(name)) out[name] = String(draft.settings[name]).trim();
    return out;
  }
  function settingProblems(draft, defs, supported) {
    const s = draft.settings, problems = [];
    const e = finiteNumber(String(s.evalue).trim());
    if (e == null || e < 0) problems.push({ field: "evalue", message: "E-value must be a number that is zero or greater, such as 10 or 1e-5." });
    for (const [name, label] of [["max_targets", "Maximum targets per query"], ["threads", "Threads"]]) {
      if (name === "threads" && !threadsVisible(defs, draft.program, supported)) continue;
      if (!Number.isInteger(Number(s[name])) || Number(s[name]) < 1 || String(s[name]).trim() === "") problems.push({ field: name, message: `${label} must be a whole number of 1 or more.` });
    }
    for (const control of settingControls(defs, draft.program, supported)) {
      const text = String(s[control.name]).trim();
      if (control.kind === "choice" || text === "") continue;
      const n = finiteNumber(text);
      if (n == null) problems.push({ field: control.name, message: `${control.label} must be a number, or blank for the installed default.` });
      else if (control.kind === "percent" && !(n >= 0 && n <= 100)) problems.push({ field: control.name, message: `${control.label} must be between 0 and 100.` });
    }
    return problems;
  }

  // ---------------------------------------------------------------- requests
  function inputProblem(side, label) {
    if (side.kind === "files" && !side.files.length) return `Choose at least one FASTA or GenBank file for the ${label}.`;
    if (side.kind === "paste" && !side.paste.trim()) return `Paste at least one sequence for the ${label}.`;
    if (side.kind === "saved" && !side.savedId) return `Choose a saved ${label === "query" ? "query" : "database"}.`;
    return "";
  }
  function inputPayload(side) {
    if (side.kind === "files") return { kind: "files", paths: side.files.map((f) => f.path) };
    if (side.kind === "paste") return { kind: "paste", text: side.paste };
    return { kind: "saved", id: side.savedId };
  }
  function sidePayload(side, replacing) {
    const input = inputPayload(side);
    if (side.kind === "saved") return { input };
    return { input, template: cloneTemplate(side.template),
      save: side.save ? { name: side.name.trim(), replacing: replacing || null } : null };
  }
  function searchProblems(draft, defs, supported) {
    const problems = [];
    for (const [side, label] of [["query", "query"], ["subject", "subject database"]]) {
      const missing = inputProblem(draft[side], label);
      if (missing) problems.push({ field: side, message: missing });
      const s = draft[side];
      if (s.kind !== "saved" && s.save && !s.name.trim()) problems.push({ field: side + "-name", message: `Enter a name for the ${label} you want to save.` });
    }
    problems.push(...settingProblems(draft, defs, supported));
    if (draft.mode === "csv") {
      if (!draft.csv.fields.length) problems.push({ field: "csv-fields", message: "Choose at least one CSV field." });
      if (!draft.csvDestination) problems.push({ field: "csv-destination", message: "Choose a CSV destination before running." });
    }
    return problems;
  }
  // options.replacing: {query: id, subject: id} after an explicit Replace; options.discard after
  // an explicit Replace result.
  function searchRequest(draft, defs, supported, options = {}) {
    const body = { program: draft.program,
      query: sidePayload(draft.query, options.replacing?.query),
      subject: sidePayload(draft.subject, options.replacing?.subject),
      settings: settingsPayload(draft, defs, supported), mode: draft.mode };
    if (draft.mode === "csv") {
      body.csv = { semantics: draft.csv.semantics, fields: [...draft.csv.fields] };
      body.csv_destination = draft.csvDestination.path;
    }
    body.discard_current = options.discard === true;
    return body;
  }
  function createProblems(create) {
    const problems = [];
    if (!create.molecule) problems.push({ field: "molecule", message: "Choose whether the sequences are nucleotide or protein. Kblast does not guess the molecule type from the alphabet." });
    if (!create.name.trim()) problems.push({ field: "name", message: "Enter a name for the Library item." });
    const missing = inputProblem(create.input, "new item");
    if (missing) problems.push({ field: "input", message: missing });
    return problems;
  }
  function createRequest(create, replacing) {
    return { role: create.role, molecule: create.molecule, input: inputPayload(create.input),
      template: cloneTemplate(create.input.template), save: { name: create.name.trim(), replacing: replacing || null } };
  }
  function previewRequest(side, molecule) {
    return { molecule, input: inputPayload(side), template: cloneTemplate(side.template) };
  }

  // ---------------------------------------------------------------- ordered lists
  function moveItem(list, index, delta) {
    const target = index + delta;
    if (index < 0 || index >= list.length || target < 0 || target >= list.length) return [...list];
    const out = [...list];
    [out[index], out[target]] = [out[target], out[index]];
    return out;
  }
  const removeItem = (list, index) => list.filter((_, i) => i !== index);
  const addItem = (list, value) => list.includes(value) ? [...list] : [...list, value];
  const remaining = (all, chosen) => all.filter((value) => !chosen.includes(value));
  function availableExportFields(defs, semantics, chosen) {
    return defs.export_fields.filter((f) => (f.level === "both" || f.level === semantics) && !chosen.includes(f.id));
  }
  // A row-level change starts again from that level's defaults: fields of the other level
  // would be refused.
  const withSemantics = (defs, semantics) => ({ semantics, fields: [...defs.export_defaults[semantics]] });
  const exportFieldLabel = (defs, id) => defs.export_fields.find((f) => f.id === id)?.label || id;

  // ---------------------------------------------------------------- results
  function pageRange(offset, limit, total) {
    const from = total ? offset + 1 : 0, to = Math.min(total, offset + limit);
    return { from, to, total, hasPrevious: offset > 0, hasNext: offset + limit < total,
      previous: Math.max(0, offset - limit), next: offset + limit,
      text: total ? `${count(from)}–${count(to)} of ${count(total)}` : "0" };
  }
  function sortState(defs, sort, id) {
    if (sort !== id) return "none";
    return defs.sorts.find((s) => s.id === id)?.descending ? "descending" : "ascending";
  }
  function toggleSelection(selected, id, on) {
    const out = new Set(selected);
    (on ?? !out.has(id)) ? out.add(id) : out.delete(id);
    return out;
  }
  function pageSelection(rows, selected) {
    const chosen = rows.filter((r) => selected.has(r.id)).length;
    return !rows.length || !chosen ? "none" : chosen === rows.length ? "all" : "some";
  }
  function setPageSelection(rows, selected, on) {
    const out = new Set(selected);
    for (const row of rows) on ? out.add(row.id) : out.delete(row.id);
    return out;
  }
  function resultSummary(result) {
    return `${result.program} · ${plural(result.query_count, "query", "queries")} · ${result.subject.name} (${plural(result.subject_count, "sequence")}) · ${seconds(result.details?.first_table_seconds)} to table`;
  }
  function commandLine(args) {
    return args.map((arg) => /^[\w@%+=:,./-]+$/.test(arg) ? arg : "'" + arg.replaceAll("'", "'\\''") + "'").join(" ");
  }
  function exportFormats(defs, result) {
    return defs.export_formats.filter((f) => !f.requires_overview || result?.has_overview)
      .map((f) => ({ ...f, note: FORMAT_NOTES[f.id] || "" }));
  }
  // Whole-run formats ignore every restriction. Otherwise: current query or all, the applied
  // (not the typed) filter when asked for, and the selection when asked for.
  function exportScope(format, choice, view) {
    if (format.whole_run) return { query_id: null, filter: "", selected: null };
    return { query_id: choice.allQueries ? null : view.queryId,
      filter: choice.useFilter ? view.appliedFilter : "",
      selected: choice.selectedOnly ? [...view.selected].sort((a, b) => a - b) : null };
  }
  function exportProblem(format, choice, view, options) {
    if (!format.whole_run && choice.selectedOnly && !view.selected.size) return "Select at least one hit, or turn off “Only selected hits”.";
    if (!format.whole_run && !choice.allQueries && !view.queryId) return "Choose a query, or export all queries.";
    if (format.delimited && !options.fields.length) return "Choose at least one field.";
    return "";
  }
  function exportRequest(resultId, format, choice, view, options, destination) {
    const body = { result: resultId, format: format.id, scope: exportScope(format, choice, view) };
    if (format.delimited) body.options = { semantics: options.semantics, fields: [...options.fields] };
    body.destination = destination;
    return body;
  }
  function exportNote(format, result, defs) {
    if (format.whole_run) return "Exports the complete recorded BLAST report with every query. Filters and selections do not apply.";
    if (format.id === "fasta") return `Full-length ${result.subject.molecule} subjects, once per local ID, with their full names.`;
    if (format.id === "html") return `Includes ${(defs.modes.find((m) => m.id === result.mode)?.label || result.mode).toLowerCase()}. Works offline without Kblast and has no download buttons.`;
    if (format.id === "svg") return "Draws every HSP in scope along the query, colored by bit score, with a text legend.";
    return "";
  }

  // ---------------------------------------------------------------- alignment text
  // One block per `width` alignment columns. A coordinate advances by the signed step for
  // every non-gap column; the end shown is the last base that block covers.
  function alignmentBlocks(page, width = 60) {
    const q = page.hsp.query_sequence || "", s = page.hsp.subject_sequence || "";
    const qs = page.query_step, ss = page.subject_step;
    let qpos = page.query_cursor, spos = page.subject_cursor;
    const blocks = [];
    for (let i = 0; i < q.length; i += width) {
      const a = q.slice(i, i + width), b = s.slice(i, i + width);
      const qn = a.replace(/-/g, "").length, sn = b.replace(/-/g, "").length;
      const match = [...a].map((c, j) => c === b[j] && c !== "-" ? "|" : " ").join("");
      blocks.push({ query: a, subject: b, match, queryStart: qpos, subjectStart: spos,
        queryEnd: qn ? qpos + qn * qs - Math.sign(qs) : qpos,
        subjectEnd: sn ? spos + sn * ss - Math.sign(ss) : spos });
      qpos += qn * qs; spos += sn * ss;
    }
    return blocks;
  }
  function alignmentText(page, width = 60) {
    const lines = [];
    for (const b of alignmentBlocks(page, width)) {
      lines.push(`Query   ${String(b.queryStart).padStart(9)}  ${b.query}  ${b.queryEnd}`,
        `                   ${b.match}`,
        `Subject ${String(b.subjectStart).padStart(9)}  ${b.subject}  ${b.subjectEnd}`, "");
    }
    return lines.join("\n");
  }
  function orientation(molecule, step, frame) {
    if (step === 3) return ` frame ${Number(frame) > 0 ? "+" : ""}${frame}`;
    return molecule === "nucleotide" ? (Number(frame) < 0 ? " minus strand" : " plus strand") : "";
  }
  function alignmentStats(page, program) {
    const h = page.hsp;
    const span = (label, start, end, side, frame) => `${label} ${count(start)}→${count(end)}${program ? orientation(program[side], program[side + "_step"], frame) : ` frame ${frame}`}`;
    return `HSP ${page.hsp_index + 1}/${page.hsp_count} · ${fixed(h.bit_score)} bits · E = ${evalue(h.evalue)} · identity ${fixed(h.identity)}% · length ${count(h.length)} · gaps ${count(h.gaps)} · ${span("Query", h.query_start, h.query_end, "query", h.query_frame)} · ${span("Subject", h.subject_start, h.subject_end, "subject", h.subject_frame)} · 1-based inclusive`;
  }
  function columnRange(page, size) {
    const shown = (page.hsp.query_sequence || "").length;
    return { from: page.total_columns ? page.offset + 1 : 0, to: page.offset + shown, total: page.total_columns,
      hasPrevious: page.offset > 0, hasNext: page.offset + size < page.total_columns,
      previous: Math.max(0, page.offset - size), next: page.offset + size,
      text: `Columns ${count(page.total_columns ? page.offset + 1 : 0)}–${count(page.offset + shown)} of ${count(page.total_columns)}` };
  }

  // ---------------------------------------------------------------- overview
  function scoreBand(bits, bands) {
    let band = 0;
    for (const lower of bands) if (bits >= lower) band++;
    return band;
  }
  function scoreLegend(bands) {
    return [`<${bands[0]}`, ...bands.map((lower, i) => i + 1 < bands.length ? `${lower}–<${bands[i + 1]}` : `≥${lower}`)]
      .map((label, band) => ({ band, label: label + " bits" }));
  }
  // One row per hit of the page, drawn from its best HSP along the query (1-based inclusive
  // query coordinates; a reversed span is drawn from its lower end).
  function overviewLayout(query, hits, bands, width = 900) {
    const left = 190, right = width - 80, plot = right - left, length = Math.max(1, query.length);
    const ticks = [0, 1, 2, 3, 4].map((i) => ({ x: left + i * plot / 4,
      label: String(Math.max(1, Math.round(length * i / 4))), anchor: i === 4 ? "end" : "start" }));
    const rows = hits.map((hit, i) => {
      const b = hit.best, low = Math.min(b.query_start, b.query_end), span = Math.abs(b.query_end - b.query_start) + 1;
      const band = scoreBand(b.bit_score, bands);
      return { id: hit.id, y: 30 + i * 15, name: hit.subject_name,
        label: hit.subject_name.length > 25 ? hit.subject_name.slice(0, 24) + "…" : hit.subject_name,
        x: left + (low - 1) / length * plot, width: Math.max(1, span / length * plot), band,
        bits: `${fixed(b.bit_score)} bits`, valueX: right + 8,
        title: `${hit.subject_name} · query ${count(b.query_start)}→${count(b.query_end)} · ${fixed(b.bit_score)} bits (${scoreLegend(bands)[band].label})` };
    });
    return { width, height: 35 + hits.length * 15, axis: { x1: left, x2: right, y: 16 }, ticks, rows };
  }

  // ---------------------------------------------------------------- status
  const pollDelay = (status) => status?.operation ? 250 : 1500;
  const outcomeKey = (outcome) => outcome ? `${outcome.operation_id}:${outcome.finished}` : "";
  const versionOnly = (text) => text == null ? text : String(text).replace(/^[\w.-]+:\s*/, "");
  function toolsReady(toolchain) {
    const tools = Object.values(toolchain.tools || {});
    return { ready: tools.filter((t) => t.path && !t.problem).length, total: tools.length };
  }
  // tone: ready | pending | attention | problem. The text carries the meaning; the dot only
  // repeats it.
  function chip(status) {
    if (!status) return { text: "Local BLAST · connecting", tone: "pending" };
    if (!status.supervisor.available) return { text: "Local BLAST unavailable", tone: "problem" };
    const t = status.toolchain;
    if (t.state === "ready") return t.qualified ? { text: `BLAST+ ${t.version} · ready`, tone: "ready" }
      : { text: `BLAST+ ${t.version} · ready, not qualified`, tone: "attention" };
    if (t.state === "checking") return { text: "Checking BLAST+…", tone: "pending" };
    if (t.state === "unchecked") return { text: "BLAST+ not checked yet", tone: "pending" };
    if (t.state === "missing") return { text: "BLAST+ not found", tone: "problem" };
    return { text: "BLAST+ needs attention", tone: "problem" };
  }
  function idleLine(status) {
    if (!status) return "";
    if (status.outcome) return status.outcome.message;
    if (status.blocked) return status.blocked;
    const t = status.toolchain, tools = toolsReady(t);
    return `BLAST+ ${t.version} · ${tools.ready} of ${tools.total} tools ready${t.qualified ? "" : " · this version is not qualified for Kblast"}`;
  }
  function savedLine(saved, defs) {
    return (saved || []).map((s) => `Saved ${s.name} in ${roleFolder(defs, s.role)}`).join(" · ");
  }
  function runLabel(draft, status) {
    return status?.operation?.kind === "search" ? "Search in progress" : `Run ${draft.program}`;
  }
  function offlineNote(status) {
    const version = status?.toolchain?.version;
    return `Runs locally with BLAST+${version ? " " + version : ""}. Nothing leaves this Mac.`;
  }
  function busyMessage(busy) {
    return `Another Local BLAST operation is running (${busy.stage}). Wait for it to finish or cancel it, then try again.`;
  }

  return { SETTING_LABELS, MODE_NOTES, FORMAT_NOTES, finiteNumber, count, fixed, evalue, plural, bytes, elapsed, seconds,
    middle, baseName, utf8Length, pasteSummary, when, programOf, moleculeOf, unitOf, roleFolder, sideRole, sideMolecule,
    programCaption, genbankNote, cloneTemplate, templateFor, newSide, newDraft, changeProgram, resetSettings,
    compatibleItems, hiddenItemsNote, itemLine, visibleSettings, settingControls, threadsVisible,
    settingsPayload, settingProblems, inputProblem, inputPayload, sidePayload, searchProblems, searchRequest,
    createProblems, createRequest, previewRequest, moveItem, removeItem, addItem, remaining, availableExportFields,
    withSemantics, exportFieldLabel, pageRange, sortState, toggleSelection, pageSelection, setPageSelection,
    resultSummary, commandLine, decimal, programForItem, useInSearchNote, versionOnly, exportFormats, exportScope, exportProblem, exportRequest, exportNote, alignmentBlocks,
    alignmentText, alignmentStats, columnRange, scoreBand, scoreLegend, overviewLayout, pollDelay, outcomeKey,
    toolsReady, chip, idleLine, savedLine, runLabel, offlineNote, busyMessage };
})();
if (typeof module !== "undefined") module.exports = KblastLocalModel;
