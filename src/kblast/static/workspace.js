"use strict";
// Shell of the two Kblast workspaces. Both panels stay mounted; switching only changes which
// one is shown and what the header says. It never starts, cancels or dismisses anything, and
// the workspaces exchange nothing through it.
(() => {
  const WORKSPACES = { ncbi: { title: "Kblast · Gene neighborhoods", name: "Gene neighborhoods" },
    local: { title: "Kblast · Local BLAST", name: "Local BLAST" } };
  const names = Object.keys(WORKSPACES);
  const tab = (name) => document.getElementById("workspace-tab-" + name);
  const panel = (name) => document.getElementById(name + "-workspace");
  const NCBI_ONLY = ["key-status", "history-button"];
  const listeners = [];
  const activity = { ncbi: false, local: false };
  let active = "ncbi";

  function render() {
    for (const name of names) {
      const selected = name === active;
      tab(name).setAttribute("aria-selected", String(selected));
      tab(name).tabIndex = selected ? 0 : -1;
      panel(name).hidden = !selected;
      // The dot belongs to the workspace that is out of sight.
      tab(name).querySelector(".tab-activity").hidden = selected || !activity[name];
    }
    document.querySelector(".app-header .workflow-name").textContent = WORKSPACES[active].name;
    for (const id of NCBI_ONLY) document.getElementById(id).hidden = active !== "ncbi";
    for (const node of document.querySelectorAll("[data-workspace-only]")) node.hidden = node.dataset.workspaceOnly !== active;
    document.title = WORKSPACES[active].title;
  }
  function select(name, focus) {
    if (!WORKSPACES[name]) return;
    const changed = name !== active;
    active = name;
    render();
    if (focus) tab(name).focus();
    if (changed) for (const listener of listeners) listener(name);
  }
  function setActivity(name, running) {
    if (activity[name] === !!running) return;
    activity[name] = !!running;
    render();
  }

  const bar = document.querySelector(".workspace-tabs");
  bar.addEventListener("click", (event) => {
    const button = event.target.closest("[data-workspace]");
    if (button) select(button.dataset.workspace);
  });
  bar.addEventListener("keydown", (event) => {
    const index = names.indexOf(active);
    const next = { ArrowRight: (index + 1) % names.length, ArrowLeft: (index + names.length - 1) % names.length,
      Home: 0, End: names.length - 1 }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    select(names[next], true);
  });

  // The NCBI controller shows its Cancel button exactly while a run is active; watching that
  // attribute keeps this shell out of the controller's state.
  const cancel = document.getElementById("cancel-button");
  const watch = () => setActivity("ncbi", !cancel.hidden);
  if (typeof MutationObserver === "function") new MutationObserver(watch).observe(cancel, { attributes: true, attributeFilter: ["hidden"] });
  else setInterval(watch, 1000);

  // File selection uses the picker. Prevent a file drop from navigating away from a draft.
  for (const type of ["dragover", "drop"]) {
    document.addEventListener(type, (event) => {
      const types = event.dataTransfer?.types;
      if (!types || !Array.from(types).includes("Files")) return;
      event.preventDefault();
      if (type === "dragover") event.dataTransfer.dropEffect = "none";
    });
  }

  window.kblastWorkspace = { active: () => active, select, setActivity,
    onChange(listener) { listeners.push(listener); } };
  render();
  watch();
})();
