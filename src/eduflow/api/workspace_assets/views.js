import { t } from "./i18n.js";

export const roles = { work: "Operator", reviews: "Reviewer", events: "Event source" };
const statusNames = {
  QUEUED: "Queued", RUNNING: "Running", SUCCEEDED: "Completed", FAILED: "Failed", TIMED_OUT: "Timed out",
  PENDING_APPROVAL: "Awaiting review", APPROVED: "Approved", REJECTED: "Rejected", EXECUTED: "Applied",
  RESERVED: "Accepted", UNSTARTED: "Awaiting dispatch", CLAIMED: "Dispatching",
  DISPATCHED: "Dispatched", SUPERSEDED: "Superseded revision", NO_DISPATCH: "No dispatch",
};
const tones = {
  QUEUED: "busy", RUNNING: "busy", CLAIMED: "busy", RESERVED: "busy", UNSTARTED: "busy",
  PENDING_APPROVAL: "pending", APPROVED: "busy", EXECUTED: "good", SUCCEEDED: "good",
  DISPATCHED: "good", FAILED: "bad", TIMED_OUT: "bad", REJECTED: "bad",
};
const workerNames = {
  ASSIGNMENT_GRADING: "Assignment grading", RAG_QA: "Q&A", LESSON_PREPARATION: "Lesson preparation",
};
const actionNames = {
  CHANGE_RECORDED_GRADE: "Grade change", RELEASE_MESSAGE: "Simulated message",
};
const conditionLabels = { QUALIFIES: "Qualifies", FALSE: "Not met", INSUFFICIENT: "Insufficient data" };
const conditionTones = { QUALIFIES: "PENDING_APPROVAL", FALSE: "NO_DISPATCH", INSUFFICIENT: "REJECTED" };

function conditionBadge(status) {
  return badge(conditionTones[status] || "NO_DISPATCH", conditionLabels[status] || status);
}

const riskLabels = {
  REPEATED_UNEXCUSED_ABSENCE: "Consecutive unexcused absences",
  DECLINING_GRADES: "Significant grade drop",
};

function tags(values) {
  return values?.length ? el("div", { class: "tag-list" },
    ...values.map((value) => el("span", { class: "tag" }, value))) : null;
}

function textList(values) {
  return values?.length ? el("ul", {}, ...values.map((value) => el("li", {}, value))) : null;
}

export function el(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) {
    if (value != null && value !== false) node.setAttribute(name, value === true ? "" : String(value));
  }
  node.append(...children.filter((child) => child != null && child !== false));
  return node;
}

function svgEl(tag, attrs = {}, ...children) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (value != null) node.setAttribute(name, String(value));
  }
  for (const child of children) {
    if (child != null) node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
  }
  return node;
}

export function svgIcon(name, size = 14) {
  const paths = {
    lock: "M7 11V7a5 5 0 0 1 10 0v4M5 11h14v10H5z",
    check: "M5 13l4 4L19 7",
    copy: "M9 9h10v10H9zM5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1",
    shield: "M12 3l7 3v6c0 5-3.5 8-7 9-3.5-1-7-4-7-9V6l7-3z",
    clock: "M12 6v6l4 2M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20z",
  };
  const d = paths[name] || paths.shield;
  return svgEl("svg", {
    width: size, height: size, viewBox: "0 0 24 24", fill: "none",
    stroke: "currentColor", "stroke-width": "2", "stroke-linecap": "round", "stroke-linejoin": "round",
    "aria-hidden": "true",
  }, svgEl("path", { d }));
}

export function href(area, id) {
  return "#/" + area + (id ? "/" + encodeURIComponent(id) : "");
}

function link(area, id, label) {
  return el("a", { href: href(area, id) }, label);
}

export function formatTime(value) {
  return value ? new Intl.DateTimeFormat(document.documentElement.lang, { dateStyle: "medium", timeStyle: "short" }).format(new Date(value)) : "—";
}

function badge(status, label = statusNames[status] || status) {
  return el("span", { class: "status " + (tones[status] || "neutral") }, t(label));
}

function button(text, callback, style = "primary") {
  const control = el("button", { type: "button", class: "button " + style }, text);
  control.addEventListener("click", () => callback(control));
  return control;
}

function submitButton(text, style = "primary") {
  return el("button", { type: "submit", class: "button " + style }, text);
}

function panel(title, ...children) {
  return el("section", { class: "panel" }, el("h2", {}, title), ...children);
}

function properties(entries) {
  return el("dl", { class: "properties" }, ...entries.map(([label, value]) =>
    el("div", {}, el("dt", {}, label), el("dd", {}, value ?? "—"))));
}

function table(title, headings, rows, empty, refresh) {
  return el("section", { class: "panel table-panel" },
    el("div", { class: "panel-head" }, el("h2", {}, title), button(t("Refresh"), refresh, "secondary")),
    rows.length ? el("div", { class: "table-scroll" }, el("table", { "aria-label": title },
      el("thead", {}, el("tr", {}, ...headings.map((heading) => el("th", { scope: "col" }, heading)))),
      el("tbody", {}, ...rows.map((row) => el("tr", {}, ...row.map((cell) => el("td", {}, cell)))))))
      : el("p", { class: "empty" }, empty));
}

function detailHead(area, name, status, refresh) {
  const areaTitle = { work: t("Work"), reviews: t("Reviews"), events: t("Events") }[area];
  return [
    el("div", { class: "detail-nav" }, link(area, null, t("Back to") + " " + areaTitle), button(t("Refresh"), refresh, "secondary")),
    el("div", { class: "detail-title" }, el("h2", {}, name), badge(status)),
  ];
}

export function copyChip(value, titleText) {
  if (!value) return el("span", { class: "muted" }, "—");
  const text = String(value);
  const btn = el("button", { type: "button", class: "copy-chip-btn", title: t("Copy") }, t("Copy"));
  btn.addEventListener("click", async (event) => {
    event.stopPropagation();
    try {
      await navigator.clipboard?.writeText(text);
      btn.textContent = t("Copied");
      btn.classList.add("copied");
      window.setTimeout(() => {
        btn.textContent = t("Copy");
        btn.classList.remove("copied");
      }, 1200);
    } catch {
      btn.textContent = t("Copy");
    }
  });
  return el("span", { class: "copy-chip", title: titleText ? titleText + ": " + text : text },
    el("span", { class: "copy-chip-text" }, text), btn);
}

const roleDescriptions = {
  "Event source": "Event source · submits events",
  Operator: "Operator · routes & inspects runs",
  Reviewer: "Reviewer · signs approvals & executes",
};

export function signIn(role, connect, demoToken) {
  const token = el("input", {
    id: "token", type: "password", required: "", autocomplete: "off",
    spellcheck: "false", maxlength: "4096",
  });
  const submit = submitButton(t("Sign in"));
  const demoBtn = demoToken ? button(t("Use demo credential"), (control) => {
    token.value = demoToken;
    connect(control, demoToken);
  }, "secondary") : null;
  const form = el("form", { class: "stacked" },
    el("label", { for: "token" }, t(role) + " · " + t("Credential")),
    token,
    el("div", { class: "action-row" }, submit, demoBtn));
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    connect(submit, token.value);
  });
  return el("section", { class: "panel sign-in" },
    el("h2", {}, t(role) + " · " + t("Sign in")),
    el("p", {}, t("EduFlow uses separate credentials for submitting events, running tasks, and signing approvals.")),
    demoToken && el("p", { class: "demo-mode" }, t("Offline demo credential"), ": ", el("code", {}, demoToken)),
    form);
}

export function renderRolePopover(role, { signedIn, demoToken, onConnect, onSignOut, onClose }) {
  const closeBtn = el("button", { type: "button", class: "icon-button", "aria-label": t("Close") }, "✕");
  closeBtn.addEventListener("click", onClose);
  const head = el("div", { class: "role-popover-head" },
    el("strong", {}, t(role)),
    el("div", { class: "action-row" }, badge(signedIn ? "SUCCEEDED" : "PENDING_APPROVAL", signedIn ? "Signed in" : "Signed out"), closeBtn));
  const desc = el("p", { class: "role-popover-desc" }, t(roleDescriptions[role] || role));
  if (signedIn) {
    return el("div", {}, head, desc,
      el("div", { class: "role-popover-actions" }, button(t("Sign out"), onSignOut, "secondary")));
  }
  const token = el("input", {
    type: "password", required: "", autocomplete: "off", spellcheck: "false",
    maxlength: "4096", placeholder: t("Credential"),
  });
  const submit = submitButton(t("Sign in"), "primary sm");
  const error = el("p", { class: "notice error", role: "alert", hidden: "" });
  const showError = (message) => {
    error.textContent = message || "";
    error.hidden = !message;
    token.setAttribute("aria-invalid", message ? "true" : "false");
  };
  const demoBtn = demoToken ? button(t("Use demo credential"), (control) => {
    token.value = demoToken;
    onConnect(control, demoToken, showError);
  }, "secondary sm") : null;
  token.addEventListener("input", () => showError(null));
  const form = el("form", { class: "stacked" }, token, error,
    el("div", { class: "role-popover-actions" }, submit, demoBtn));
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    onConnect(submit, token.value, showError);
  });
  return el("div", {}, head, desc,
    demoToken && el("p", { class: "demo-mode" }, t("Offline demo credential"), " ", el("code", {}, demoToken)),
    form);
}

export function renderCapacitySkeleton({ compact = true } = {}) {
  const pips = el("span", { class: "cap-pips", "aria-hidden": "true" },
    el("span", { class: "cap-pip", "data-cap-slot": "0" }),
    el("span", { class: "cap-pip", "data-cap-slot": "1" }),
    el("span", { class: "cap-pip", "data-cap-slot": "2" }));
  const barFill = el("span", { class: "cap-bar-fill", "data-cap-queue-bar": "" });
  const queueMeter = el("span", { class: "cap-queue-meter" },
    el("span", { class: "cap-bar", "aria-hidden": "true" }, barFill),
    el("span", { "data-cap-text": "" }, t("Active") + " 0/3 · " + t("Queue") + " 0/32"));
  return el("div", { class: compact ? "cap-widget" : "cap-inline-card", "data-cap-host": "" }, pips, queueMeter);
}

export function patchCapacitySkeleton(root, snapshot) {
  if (!root) return;
  const textEl = root.querySelector?.("[data-cap-text]");
  if (!snapshot) {
    if (textEl) textEl.textContent = t("Capacity unavailable");
    return;
  }
  const active = Number(snapshot.active || 0);
  const maxActive = Math.max(1, Number(snapshot.max_active || 3));
  const queued = Number(snapshot.queued || 0);
  const maxQueued = Math.max(1, Number(snapshot.max_queued || 32));
  const pips = root.querySelectorAll?.("[data-cap-slot]") || [];
  for (let i = 0; i < pips.length; i++) {
    pips[i].classList?.toggle("busy", i < active);
  }
  const bar = root.querySelector?.("[data-cap-queue-bar]");
  if (bar?.style) {
    const pct = Math.min(100, Math.round((queued / maxQueued) * 100));
    bar.style.width = pct + "%";
  }
  if (textEl) {
    textEl.textContent = t("Active") + " " + active + "/" + maxActive + " · " + t("Queue") + " " + queued + "/" + maxQueued;
  }
}

export function jsonTree(value) {
  const wrap = el("div", { class: "json-viewer-wrap" });
  const tree = el("div", { class: "json-tree" });
  const renderNode = (val, keyName, depth, defaultExpanded) => {
    const isObj = val !== null && typeof val === "object";
    if (!isObj) {
      const cls = val === null ? "json-null"
        : typeof val === "number" ? "json-num"
          : typeof val === "boolean" ? "json-bool" : "json-str";
      const display = typeof val === "string" ? JSON.stringify(val) : String(val);
      return el("div", { class: "json-row" },
        keyName !== null && el("span", { class: "json-key" }, JSON.stringify(keyName) + ": "),
        el("span", { class: cls }, display));
    }
    const isArray = Array.isArray(val);
    const entries = isArray ? val.map((v, i) => [i, v]) : Object.entries(val);
    const openChar = isArray ? "[" : "{";
    const closeChar = isArray ? "]" : "}";
    if (!entries.length) {
      return el("div", { class: "json-row" },
        keyName !== null && el("span", { class: "json-key" }, JSON.stringify(keyName) + ": "),
        el("span", { class: "json-punct" }, openChar + closeChar));
    }
    const container = el("div", { class: "json-node json-row" });
    let expanded = defaultExpanded;
    const toggle = el("button", { type: "button", class: "json-toggle" }, expanded ? "▾" : "▸");
    const summary = el("span", { class: "json-punct" },
      expanded ? openChar : openChar + " … " + entries.length + " " + closeChar);
    const body = el("div", { hidden: !expanded });
    for (const [k, v] of entries) {
      body.append(renderNode(v, isArray ? null : k, depth + 1, depth < 1));
    }
    const closer = el("div", { class: "json-punct", hidden: !expanded }, closeChar);
    const setOpen = (next) => {
      expanded = next;
      toggle.textContent = next ? "▾" : "▸";
      summary.textContent = next ? openChar : openChar + " … " + entries.length + " " + closeChar;
      body.hidden = !next;
      closer.hidden = !next;
    };
    container._setOpen = setOpen;
    toggle.addEventListener("click", () => setOpen(!expanded));
    container.append(toggle,
      keyName !== null ? el("span", { class: "json-key" }, JSON.stringify(keyName) + ": ") : null,
      summary, body, closer);
    return container;
  };
  tree.append(renderNode(value, null, 0, true));

  const setAll = (open) => {
    for (const node of tree.querySelectorAll(".json-node")) node._setOpen?.(open);
  };
  const copyBtn = button(t("Copy JSON"), async (ctrl) => {
    try {
      await navigator.clipboard?.writeText(JSON.stringify(value, null, 2));
      ctrl.textContent = t("Copied");
      window.setTimeout(() => { ctrl.textContent = t("Copy JSON"); }, 1200);
    } catch {
      ctrl.textContent = t("Copy JSON");
    }
  }, "secondary sm");
  const toolbar = el("div", { class: "json-toolbar" },
    el("div", { class: "action-row" },
      button(t("Expand all"), () => setAll(true), "secondary sm"),
      button(t("Collapse all"), () => setAll(false), "secondary sm")),
    copyBtn);
  wrap.append(toolbar, tree);
  return wrap;
}

export function architectureMiniMap(stages) {
  const nodes = [
    { id: "intake", label: t("Stage: Intake"), x: 4, y: 12 },
    { id: "auth", label: t("Stage: Auth"), x: 76, y: 12 },
    { id: "scheduler", label: t("Stage: Scheduler"), x: 148, y: 12 },
    { id: "worker", label: t("Stage: Worker"), x: 220, y: 12 },
    { id: "gate", label: t("Stage: HITL Gate"), x: 292, y: 12 },
    { id: "ledger", label: t("Stage: Ledger"), x: 364, y: 12 },
  ];
  const svg = svgEl("svg", { class: "arch-svg", viewBox: "0 0 434 56", role: "img", "aria-label": t("Architecture pipeline") });
  for (let i = 0; i < nodes.length - 1; i++) {
    const a = nodes[i];
    const b = nodes[i + 1];
    const done = stages[a.id] === "done";
    svg.appendChild(svgEl("line", {
      x1: a.x + 64, y1: a.y + 16, x2: b.x, y2: b.y + 16,
      class: "arch-edge" + (done ? " is-done" : ""),
    }));
  }
  for (const node of nodes) {
    const state = stages[node.id] || "idle";
    const cls = state === "done" ? "is-done" : state === "active" ? "is-active" : state === "blocked" ? "is-blocked" : "";
    const g = svgEl("g", { class: ("arch-node " + cls).trim() });
    g.appendChild(svgEl("rect", { x: node.x, y: node.y, width: 64, height: 32, rx: 6 }));
    const txt = svgEl("text", { x: node.x + 32, y: node.y + 19, "text-anchor": "middle" }, node.label);
    g.appendChild(txt);
    svg.appendChild(g);
  }
  return el("div", { class: "arch-map-wrap" }, svg);
}

export function traceWaterfall(task) {
  if (!task?.created_at) return null;
  const created = Date.parse(task.created_at);
  const started = task.started_at ? Date.parse(task.started_at) : null;
  const completed = task.completed_at ? Date.parse(task.completed_at) : null;
  const end = completed ?? Date.now();
  const totalMs = Math.max(1, end - created);
  const queueMs = started != null ? Math.max(0, started - created) : totalMs;
  const runMs = started != null ? Math.max(0, end - started) : 0;

  const makeRow = (label, ms, startMs, kind) => {
    const bar = el("div", { class: "trace-bar " + kind });
    bar.style.left = Math.min(98, (startMs / totalMs) * 100).toFixed(1) + "%";
    bar.style.width = Math.max(2, (ms / totalMs) * 100).toFixed(1) + "%";
    return el("div", { class: "trace-row" },
      el("div", { class: "trace-row-head" },
        el("span", {}, label),
        el("strong", { class: "mono" }, (ms / 1000).toFixed(3) + " s")),
      el("div", { class: "trace-track" }, bar));
  };

  const rows = [makeRow(t("Queue wait"), queueMs, 0, "queue")];
  if (started != null) {
    const kind = task.status === "FAILED" || task.status === "TIMED_OUT" ? "failed" : "worker";
    rows.push(makeRow(t("Worker run"), runMs, queueMs, kind));
  }
  return el("div", { class: "trace-waterfall" },
    ...rows,
    el("div", { class: "trace-budget-note" },
      el("span", {}, t("Budget ceiling") + ": " + t("60 / 30 / 15 s")),
      el("span", {}, t("Worker duration") + ": " + (totalMs / 1000).toFixed(2) + " s")));
}

export function preconditionsTable(proposal) {
  const pre = proposal?.preconditions;
  if (!pre) return null;
  const rows = [[t("Evidence kind"), el("code", {}, pre.kind)]];
  if (pre.kind === "grade" || pre.kind === "grading_feedback") {
    rows.push([t("Submission"), copyChip(pre.submission_id)]);
    rows.push([t("Submission revision"), String(pre.submission_revision)]);
    rows.push([t("Rubric version"), el("code", {}, pre.rubric_id + "@" + pre.rubric_version)]);
    if (pre.kind === "grade") {
      rows.push([t("Expected grade revision"), pre.expected_grade_revision == null ? "null (initial)" : String(pre.expected_grade_revision)]);
    }
  } else if (pre.kind === "risk_intervention") {
    rows.push([t("Case ID"), copyChip(pre.case_id)]);
    rows.push([t("Case revision"), String(pre.case_revision)]);
    rows.push([t("Policy version"), el("code", {}, pre.policy_version)]);
    rows.push([t("Evidence fingerprint"), copyChip(pre.evidence_fingerprint)]);
  } else if (pre.kind === "lesson_message") {
    rows.push([t("Draft ID"), copyChip(pre.draft_id)]);
    rows.push([t("Draft revision"), String(pre.draft_revision)]);
  }
  const tbl = el("table", { class: "info-table" },
    el("tbody", {}, ...rows.map(([k, v]) => el("tr", {}, el("td", {}, k), el("td", {}, v)))));
  return tbl;
}

export function stateDiffCards(diffs) {
  if (!diffs?.length) return null;
  return el("div", { class: "state-diff-list" }, ...diffs.map(({ title, before, after, beforeLabel, afterLabel }) =>
    el("div", { class: "state-diff-card" },
      el("div", { class: "state-diff-head" }, title),
      el("div", { class: "state-diff-cols" },
        el("div", { class: "state-diff-col" }, el("span", { class: "state-diff-label" }, t(beforeLabel || "Before")), el("div", {}, before)),
        el("div", { class: "state-diff-col" }, el("span", { class: "state-diff-label" }, t(afterLabel || "After")), el("div", {}, after))))));
}

function ledgerLines(pairs) {
  return el("div", { class: "ledger-lines" }, ...pairs.filter(Boolean).map(([label, value]) =>
    el("div", {}, el("span", { class: "muted" }, t(label)), " ", el("strong", { class: "mono" }, value ?? "—"))));
}

// Counts come from the server's read-only SQLite snapshot, never from approval status.
export function ledgerDiff(ledger) {
  const totals = ledger.totals;
  return {
    title: t("SQLite ledger (live query)"),
    beforeLabel: "This action",
    afterLabel: "Whole ledger",
    before: ledgerLines([
      ["Receipts", String(ledger.action_receipts)],
      ["Deliveries", String(ledger.action_deliveries)],
      ledger.target_grade_revision !== undefined && ["Grade revision", ledger.target_grade_revision == null ? "—" : String(ledger.target_grade_revision)],
    ]),
    after: ledgerLines([
      ["Grades", String(totals.recorded_grades)],
      ["Deliveries", String(totals.simulated_deliveries)],
      ["Receipts", String(totals.execution_receipts)],
    ]),
  };
}

export function roleLockCard(requiredRole, description, onUnlock) {
  return el("div", { class: "role-lock-card" },
    el("div", { class: "role-lock-title" }, svgIcon("lock", 15), el("span", {}, t("Requires " + requiredRole + " access"))),
    description && el("p", { class: "muted" }, description),
    onUnlock && button(t("Sign in as " + requiredRole), onUnlock, "secondary sm"));
}

export function expandableContent(text, maxLines = 10) {
  const raw = String(text ?? "");
  const lines = raw.split("\n");
  if (lines.length <= maxLines) {
    return el("p", { class: "message-body" }, raw);
  }
  let expanded = false;
  const body = el("p", { class: "message-body" }, lines.slice(0, maxLines).join("\n"));
  const toggleBtn = el("button", { type: "button", class: "button secondary sm" }, t("Show more"));
  toggleBtn.addEventListener("click", (event) => {
    event.stopPropagation();
    expanded = !expanded;
    body.textContent = expanded ? raw : lines.slice(0, maxLines).join("\n");
    toggleBtn.textContent = expanded ? t("Show less") : t("Show more");
  });
  return el("div", {}, body, el("div", { class: "expand-btn-wrap" }, toggleBtn));
}

export function runtimeMetadataAccordion(meta) {
  if (!meta) return null;
  const entries = Object.entries(meta).filter(([, v]) => v !== undefined && v !== null && v !== "");
  if (!entries.length) return null;
  let open = false;
  const summaryParts = [
    meta.model_tag && meta.model_tag,
    meta.input_tokens != null && `${meta.input_tokens}→${meta.output_tokens ?? 0} tok`,
    meta.step_attempts != null && `${t("Step attempts")}: ${meta.step_attempts}`,
    meta.stop_reason && meta.stop_reason,
  ].filter(Boolean);
  const toggle = el("button", { type: "button", class: "traj-meta-toggle" },
    "▸ " + t("Runtime metadata") + (summaryParts.length ? " (" + summaryParts.join(" · ") + ")" : ""));
  const grid = el("div", { class: "traj-meta-grid", hidden: true },
    ...entries.map(([k, v]) => el("div", {}, el("span", {}, t(k)), el("code", {}, String(v)))));
  toggle.addEventListener("click", (event) => {
    event.stopPropagation();
    open = !open;
    grid.hidden = !open;
    toggle.textContent = (open ? "▾ " : "▸ ") + t("Runtime metadata")
      + (summaryParts.length ? " (" + summaryParts.join(" · ") + ")" : "");
  });
  return el("div", {}, toggle, grid);
}

export function renderTrajectory(steps, { selectedKey, onSelect, onShowJson, filter = "all", onFilterChange, showFilters = false } = {}) {
  const items = steps || [];
  const matchesFilter = (step) => {
    if (filter === "gates") return step.kind === "gate" || step.kind === "interception";
    if (filter === "transitions") return Boolean(step.isTransition);
    return true;
  };
  const visible = items.filter(matchesFilter);

  const filterBar = showFilters ? el("div", { class: "traj-filter-row" },
    el("div", { class: "triage-filters" },
      ...[["all", "All steps"], ["gates", "Gates & blocks"], ["transitions", "Transitions"]].map(([key, label]) => {
        const btn = el("button", {
          type: "button",
          class: "triage-tab" + (filter === key ? " is-active" : ""),
        }, t(label));
        btn.addEventListener("click", () => onFilterChange?.(key));
        return btn;
      })),
    el("span", { class: "muted" }, visible.length + "/" + items.length)) : null;

  if (!visible.length) {
    return el("div", { class: "traj-wrap" }, filterBar,
      el("p", { class: "muted" }, t("No runs yet.")));
  }

  const cards = visible.map((step, idx) => {
    const kind = step.kind || "observation";
    const key = step.key || ("step-" + idx);
    let collapsed = Boolean(step.defaultCollapsed);
    const body = el("div", { class: "traj-body", hidden: collapsed },
      step.summary ? expandableContent(step.summary, 10) : null,
      step.tags?.length ? tags(step.tags) : null,
      step.meta ? runtimeMetadataAccordion(step.meta) : null);

    const arrow = el("span", {}, collapsed ? "▸" : "▾");
    const head = el("div", { class: "traj-head" },
      el("div", { class: "traj-head-left" },
        el("span", { class: "traj-kind-pill" }, t(kind)),
        el("span", {}, step.title)),
      el("div", { class: "traj-head-right" },
        step.delta && el("span", { class: "mono" }, step.delta),
        step.time && el("span", {}, formatTime(step.time)),
        arrow));
    head.addEventListener("click", (event) => {
      event.stopPropagation();
      collapsed = !collapsed;
      body.hidden = collapsed;
      arrow.textContent = collapsed ? "▸" : "▾";
      onSelect?.(step);
    });

    const jsonBtn = el("button", { type: "button", class: "copy-chip-btn" }, t("Show JSON"));
    jsonBtn.addEventListener("click", (event) => {
      event.stopPropagation();
      onShowJson?.(step);
    });
    const foot = step.raw !== undefined
      ? el("div", { class: "traj-foot" },
        el("span", { class: "muted" }, step.subtitle || ""),
        jsonBtn)
      : null;

    const card = el("section", {
      class: "traj-card kind-" + kind + (selectedKey === key ? " is-selected" : ""),
    }, head, body, foot);
    card.addEventListener("click", () => onSelect?.(step));
    return card;
  });

  return el("div", { class: "traj-wrap" }, filterBar, el("div", { class: "traj-list" }, ...cards));
}

export function renderInspector(model, handlers) {
  const { activeTab, onSelectTab, onOpenRolePopover, filter, onFilterChange, selectedStepKey, selectedStepRaw, onSelectStep, onClearStepRaw } = handlers;
  const wrap = el("div", { class: "detail" });

  if (!model || model.empty) {
    if (model?.capacity) {
      const capSection = el("section", { class: "inspector-section" },
        el("div", { class: "inspector-section-head" }, el("h3", {}, t("Scheduler slots"))),
        renderCapacitySkeleton({ compact: false }));
      patchCapacitySkeleton(capSection, model.capacity);
      wrap.append(capSection);
    }
    wrap.append(el("section", { class: "inspector-section" },
      el("p", { class: "muted" }, t("Select a run, event, or proposal to inspect its live engineering telemetry."))));
    return wrap;
  }

  if (activeTab === "events") {
    const items = model.timeline || [];
    wrap.append(renderTrajectory(items, {
      selectedKey: selectedStepKey,
      filter: filter || "all",
      onFilterChange,
      showFilters: true,
      onSelect: (step) => onSelectStep?.(step, false),
      onShowJson: (step) => onSelectStep?.(step, true),
    }));
    return wrap;
  }

  if (activeTab === "state") {
    if (model.diffs?.length) {
      wrap.append(el("section", { class: "inspector-section" },
        el("div", { class: "inspector-section-head" }, el("h3", {}, t("State transitions"))),
        stateDiffCards(model.diffs)));
    }
    if (model.proposal) {
      wrap.append(el("section", { class: "inspector-section" },
        el("div", { class: "inspector-section-head" }, el("h3", {}, t("Preconditions guard"))),
        preconditionsTable(model.proposal)));
    }
    if (model.infoRows?.length) {
      wrap.append(el("section", { class: "inspector-section" },
        el("div", { class: "inspector-section-head" }, el("h3", {}, t("Correlation index"))),
        el("table", { class: "info-table" },
          el("tbody", {}, ...model.infoRows.map(([k, v]) => el("tr", {}, el("td", {}, k), el("td", {}, v)))))));
    }
    if (!wrap.children.length) {
      wrap.append(el("section", { class: "inspector-section" },
        el("p", { class: "muted" }, t("Select a run, event, or proposal to inspect its live engineering telemetry."))));
    }
    return wrap;
  }

  if (activeTab === "trace") {
    if (model.stages) {
      wrap.append(el("section", { class: "inspector-section" },
        el("div", { class: "inspector-section-head" }, el("h3", {}, t("Architecture pipeline"))),
        architectureMiniMap(model.stages)));
    }
    if (model.task) {
      const wf = traceWaterfall(model.task);
      if (wf) {
        wrap.append(el("section", { class: "inspector-section" },
          el("div", { class: "inspector-section-head" }, el("h3", {}, t("Execution timing waterfall"))),
          wf));
      }
    } else if (model.crossRoleLock) {
      wrap.append(el("section", { class: "inspector-section" },
        el("div", { class: "inspector-section-head" }, el("h3", {}, t("Execution timing waterfall"))),
        roleLockCard(model.crossRoleLock.role, model.crossRoleLock.description,
          () => onOpenRolePopover?.(model.crossRoleLock.role))));
    }
    if (model.capacity) {
      const capSection = el("section", { class: "inspector-section" },
        el("div", { class: "inspector-section-head" }, el("h3", {}, t("Scheduler slots"))),
        renderCapacitySkeleton({ compact: false }));
      patchCapacitySkeleton(capSection, model.capacity);
      wrap.append(capSection);
    } else if (model.needOperatorForCapacity) {
      wrap.append(el("section", { class: "inspector-section" },
        el("div", { class: "inspector-section-head" }, el("h3", {}, t("Scheduler slots"))),
        roleLockCard("Operator", null, () => onOpenRolePopover?.("Operator"))));
    }
    if (model.raw) {
      wrap.append(el("div", { class: "action-row" },
        button(t("Raw JSON"), () => onSelectTab?.("json"), "secondary sm")));
    }
    return wrap;
  }

  const showingStep = selectedStepRaw !== undefined && selectedStepRaw !== null;
  wrap.append(el("section", { class: "inspector-section" },
    el("div", { class: "inspector-section-head" },
      el("h3", {}, showingStep ? t("Step payload") : t("Raw JSON")),
      showingStep && button(t("Full response"), () => onClearStepRaw?.(), "secondary sm")),
    jsonTree(showingStep ? selectedStepRaw : (model.raw ?? {}))));
  return wrap;
}

/* ---------------- Business Stage Views ---------------- */

const scenarioCaps = {
  "Refund policy question": "RAG + citation",
  "Unsupported question": "Closed abstention",
  "Ambiguous request": "Ambiguous gate",
  "Equivalent fractions lesson": "Multi-step plan",
  "Count attainment": "Exact attainment",
};

function turnCard(turn, actions) {
  const routerRes = turn.router;
  const isClarify = routerRes?.disposition === "CLARIFICATION";
  const routerRow = routerRes ? el("div", { class: "turn-router" },
    badge(isClarify ? "REJECTED" : "DISPATCHED", isClarify ? "Clarification needed" : "Dispatched"),
    routerRes.replayed && el("span", { class: "tag" }, t("Replayed")),
    routerRes.reason && el("span", { class: "muted" }, routerRes.reason),
    routerRes.correlation_id && copyChip(routerRes.correlation_id)) : null;

  const outcomes = turn.error
    ? el("p", { class: "notice error" }, turn.error)
    : isClarify
      ? el("div", { class: "clarification" },
        el("strong", {}, t("Clarification needed")),
        el("p", {}, routerRes.clarification),
        el("small", {}, t("Include the missing details in a complete new request.")))
      : (turn.tasks || []).map((tk) => {
        if (tk.task) {
          return el("div", { class: "request-task" },
            el("div", { class: "panel-head" },
              link("work", tk.id, t("Open detail")),
              badge(tk.task.status)),
            runOutcome(tk.task) || el("p", { class: "muted" }, tk.task.status));
        }
        return el("div", { class: "request-task" },
          link("work", tk.id, t("Open detail")),
          el("p", { class: "muted" }, t(tk.status || "Routing request…")));
      });

  const card = el("article", {
    class: "turn-card" + (actions.selectedInspectId === turn.id ? " is-selected" : ""),
  },
  el("div", { class: "turn-prompt" },
    el("span", { class: "hand" }, turn.text),
    turn.structured && el("span", { class: "tag" }, t("Structured request")),
    el("span", { class: "muted" }, t("You"))),
  routerRow,
  ...(Array.isArray(outcomes) ? outcomes : [outcomes]));
  card.addEventListener("click", () => actions.onInspectTurn?.(turn));
  return card;
}

// Rendered on its own so the conversation can refresh in place after a submission (list-only refreshes too).
export function turnFeed(actions = {}) {
  const feed = el("div", { class: "turn-feed", "data-work-turns": "" });
  if (actions.workTurns?.length) feed.append(...actions.workTurns.map((turn) => turnCard(turn, actions)));
  return feed;
}

function requestDeck(examples, submitRequest, demo, actions = {}) {
  const question = el("textarea", { id: "request-text", rows: "2", maxlength: "8000", required: "", placeholder: t("Question or request") });
  const send = submitButton(t("Send (Enter)"));
  const output = el("div", { class: "request-results", "aria-live": "polite" });
  const feedEl = turnFeed(actions);

  // Typed text is sent as plain text; only a preset card carries its structured lesson_request.
  const dispatch = () => {
    const text = question.value.trim();
    if (!text) return;
    submitRequest(send, { text }, output);
  };

  const form = el("form", { class: "composer-box" },
    el("label", { for: question.id }, t("Command deck")),
    question,
    el("div", { class: "composer-foot" },
      el("span", { class: "muted" }, t("Press Enter to send, Shift+Enter for newline.")),
      send),
    el("p", { class: "muted" },
      t("Chat only dispatches read-only tasks or asks for clarification. Grade changes and messages require reviewer approval.")));
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    dispatch();
  });
  question.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      dispatch();
    }
  });

  const scenarioCards = examples.length ? el("div", { class: "scenario-grid" },
    ...examples.map((example) => {
      const card = el("button", { type: "button", class: "scenario-card" },
        el("span", { class: "scenario-cap" }, t(scenarioCaps[example.label] || "Worker")),
        el("strong", {}, t(example.label)),
        el("span", { class: "muted" }, example.text.length > 52 ? example.text.slice(0, 52) + "…" : example.text));
      card.addEventListener("click", () => {
        question.value = "";
        submitRequest(send, example.lesson_request
          ? { text: example.text, lesson_request: example.lesson_request } : { text: example.text }, output);
      });
      return card;
    })) : null;

  return panel(t("Ask EduFlow"),
    demo && el("aside", { class: "demo-mode" },
      el("strong", {}, t("Offline deterministic demo")),
      el("p", {}, t("Uses a synthetic policy library and deterministic replies. Live model reasoning is disabled in this mode."))),
    scenarioCards,
    feedEl,
    output,
    form);
}

export function workList({ rows, examples }, actions, { runsOnly = false } = {}) {
  const { refresh, submitRequest, demo, onInspectRun, selectedInspectId } = actions;
  const feed = el("section", { class: "panel table-panel" },
    el("div", { class: "panel-head" }, el("h2", {}, t("Recent runs")), button(t("Refresh"), refresh, "secondary sm")),
    rows.length
      ? el("div", { class: "feed-list" }, ...rows.map((row) => {
        const item = el("div", {
          class: "feed-row" + (selectedInspectId === row.task_id ? " is-selected" : ""),
        },
        el("div", { class: "feed-main" },
          el("strong", {}, t(workerNames[row.worker_type])),
          el("span", { class: "muted mono" }, row.task_id.slice(0, 14) + " · " + row.origin_id)),
        badge(row.status),
        el("time", { datetime: row.created_at }, formatTime(row.created_at)),
        el("a", { class: "button secondary sm", href: href("work", row.task_id) }, t("Open detail")));
        item.addEventListener("click", (event) => {
          if (event.target.closest?.("a")) return;
          onInspectRun?.(row);
        });
        return item;
      }))
      : el("p", { class: "empty" }, t("No runs yet.")));
  feed.setAttribute("data-work-runs", "");
  return runsOnly ? feed : el("div", { class: "detail" }, requestDeck(examples, submitRequest, demo, actions),
    actions.burstProbe && burstPanel(actions.burst, actions.burstProbe), feed);
}

export function burstPanel(burst, onRun) {
  const rejected = burst?.rejected || [];
  const overflow = rejected.filter((item) => item.status === 503 && item.code === "QUEUE_FULL");
  const tasksDelta = burst?.after && burst.before && burst.after.tasks != null && burst.before.tasks != null
    ? burst.after.tasks - burst.before.tasks : null;
  const clean = burst && !burst.running && tasksDelta === burst.acceptedTasks;
  const run = button(t(burst?.running ? "Sending…" : "Burst 36 requests"), onRun, "secondary sm");
  run.disabled = Boolean(burst?.running);
  const result = burst && !burst.running ? el("div", { class: "callout " + (overflow.length && clean ? "good" : "warn") },
    el("strong", {}, "HTTP 202 × " + burst.accepted + " · HTTP 503 QUEUE_FULL × " + overflow.length),
    ledgerLines([
      ["New tasks in SQLite", tasksDelta == null ? "—" : String(tasksDelta)],
      ["Accepted tasks", String(burst.acceptedTasks)],
      ["Rejected rows written", tasksDelta == null ? "—" : String(Math.max(0, tasksDelta - burst.acceptedTasks))],
    ]),
    rejected.length > overflow.length && el("p", { class: "muted" },
      rejected.filter((item) => !overflow.includes(item)).map((item) => "#" + item.index + " HTTP " + item.status + " " + item.code).join(" · ")))
    : null;
  const section = el("section", { class: "panel" },
    el("div", { class: "panel-head" }, el("h2", {}, t("Backpressure test")), run),
    el("p", { class: "muted" }, t("3 slots + 32 queued; request 36 is refused.")),
    result);
  section.setAttribute("data-burst-panel", "");
  return section;
}

function duration(task) {
  if (!task.started_at) return "—";
  const end = task.completed_at ? Date.parse(task.completed_at) : Date.now();
  return Math.max(0, (end - Date.parse(task.started_at)) / 1000).toFixed(2) + " s";
}

function runRecord(task) {
  const source = task.origin_type === "TRIGGER" ? link("events", task.origin_id, task.origin_id) : task.origin_id;
  return panel(t("Run record"), properties([
    [t("Run ID"), task.task_id], [t("Source"), source], [t("Created"), formatTime(task.created_at)],
    [t("Worker duration"), duration(task)],
    [t("Submission"), task.result?.submission_id], [t("Revision"), task.result?.submission_revision],
  ]));
}

function qaOutcome(output, status) {
  const answer = output.result;
  const matches = [...answer.answer.matchAll(/\[source:([^@\]\/]+)@([^\]\/]+)\/([^\]]+)\]/g)];
  const notFound = status === "SUCCEEDED" && answer.needs_teacher_review && answer.answer === "Not Found" && !matches.length;
  const citations = new Map(matches.map(([raw, doc, version, chunk]) => [raw, { doc, version, chunk }]));
  const text = answer.answer.replace(/\s*\[source:[^\]]+\]/g, "");
  const points = answer.key_points.filter((point) => point !== answer.answer);
  return panel(t("Answer"),
    notFound ? badge("PENDING_APPROVAL", "Not Found · Human review needed") : el("p", { class: "message-body" }, text),
    citations.size ? el("span", { class: "tag" }, t("Verbatim quote")) : null,
    citations.size ? el("ul", { class: "citations", "aria-label": t("Sources") },
      ...Array.from(citations.values(), ({ doc, version, chunk }) => el("li", { class: "tag" },
        doc + " · " + t("Document version") + " " + version + " · " + chunk))) : null,
    textList(points),
    answer.needs_teacher_review && !notFound && badge("PENDING_APPROVAL", "Teacher review needed"));
}

function usageSummary(usage) {
  return usage && properties([[t("Input tokens"), usage.input_tokens], [t("Output tokens"), usage.output_tokens]]);
}

function riskCitation(ref) {
  if (!ref.startsWith("risk:")) return null;
  // evidence_refs were checked against the citation catalog, whose keys the server builds with
  // urllib.parse.quote, so decoding cannot fail. Model-written text is never decoded.
  const parts = ref.slice(5).split(":").map(decodeURIComponent);
  return parts.length === 5 && ["attendance", "grade"].includes(parts[2]) ? { kind: parts[2], recordId: parts[3] } : null;
}

// Teacher-facing lesson text cites pinned risk records by opaque keys. Number the validated evidence_refs per
// kind in order of first use so "risk:risk-case%3A...:attendance:att-2:1" reads as "Attendance record #1".
export function citationLabels(steps) {
  const labels = new Map();
  const counters = {};
  const register = (ref) => {
    const risk = riskCitation(ref);
    if (!risk || labels.has(ref)) return;
    counters[risk.kind] = (counters[risk.kind] || 0) + 1;
    labels.set(ref, { ...risk, text: t(risk.kind === "grade" ? "Grade record" : "Attendance record") + " #" + counters[risk.kind] });
  };
  for (const step of steps) step.evidence_refs.forEach(register);
  return labels;
}

export function readableLessonText(text, labels) {
  let out = text;
  for (const [token, label] of labels) out = out.split(token).join(label.text);
  const byLength = [...labels.values()].sort((a, b) => b.recordId.length - a.recordId.length);
  for (const label of byLength) out = out.split(label.recordId).join(label.text);
  for (const [code, label] of Object.entries(riskLabels)) out = out.split(code).join(t(label));
  return out;
}

function lessonOutcome(output) {
  if (!output) return null;
  if (output.kind === "attainment_count") {
    const count = output.attainment_result;
    return panel(t("Attainment"), el("p", { class: "score" }, count.met_count + " / " + count.cohort_size),
      tags(count.supporting_records.map((record) => record.record_id + "@" + record.record_revision)));
  }
  if (output.kind === "evidence_rejected") {
    return panel(t("Evidence issues"), ...output.evidence_issues.map((issue) =>
      el("div", { class: "evidence-item" }, el("strong", {}, issue.code), tags(issue.refs))));
  }
  const plan = new Map((output.plan?.steps || []).map((step) => [step.step_id, step]));
  const completed = new Map(output.completed_steps.map((step) => [step.step_id, step]));
  const labels = citationLabels(output.completed_steps);
  return panel(t("Lesson plan"), ...Array.from(plan, ([id, step]) => {
    const result = completed.get(id);
    return el("div", { class: "evidence-item" }, el("strong", {}, step.description),
      el("p", { class: "message-body" }, result ? readableLessonText(result.content, labels) : step.expected_output),
      result ? tags(result.evidence_refs.map((ref) => labels.get(ref)?.text || ref)) : badge("QUEUED", "Not completed"));
  }), output.intervention_message_draft && el("section", {},
    // The draft is shown verbatim: it is the exact text a reviewer approves for delivery.
    el("h3", {}, t("Intervention draft")), el("p", { class: "message-body" }, output.intervention_message_draft)),
  usageSummary(output.usage));
}

export function runOutcome(task) {
  if (task.error_message) return panel(t("Run outcome"), el("p", {}, task.error_message), el("code", {}, task.error_code));
  const output = task.result?.output;
  if (!output) return null;
  if (task.worker_type === "RAG_QA") return qaOutcome(output, task.status);
  if (task.worker_type === "LESSON_PREPARATION") return lessonOutcome(output);
  const result = output.result;
  if (!result || task.worker_type !== "ASSIGNMENT_GRADING") return null;
  return panel(t("Proposed grade"), el("p", { class: "score" }, result.proposed_score + " / " + result.maximum_score),
    el("p", {}, result.feedback_draft));
}

function runReviews(reviews) {
  if (!reviews.length) return panel(t("Review and execution"), el("p", { class: "muted" }, t("No proposals for this run.")));
  return panel(t("Review and execution"), el("ul", { class: "record-list" }, ...reviews.map((review) => {
    const recorded = review.status === "EXECUTED" && review.action_type === "CHANGE_RECORDED_GRADE";
    return el("li", {}, link("reviews", review.approval_id, t(actionNames[review.action_type])),
      badge(review.status, recorded ? "Grade recorded" : undefined),
      review.executed_at && el("time", { datetime: review.executed_at }, formatTime(review.executed_at)));
  })));
}

const modelTaskNames = { "grading draft": "Draft", "grading evaluation": "Judge" };

function mismatchText(criteria) {
  return (criteria || []).map((item) => item.criterion_id + ": " + t("deducted") + " " + item.deducted_points
    + " ≠ " + t("required") + " " + item.required_deduction).join("\n");
}

// Model-layer ledger rows (worker_events), already reduced server-side to bounded summary fields.
function workerTraceStep(ev) {
  const base = { key: "worker-" + ev.event_number, time: ev.created_at, raw: ev };
  const tokens = ev.usage ? { input_tokens: ev.usage.input_tokens, output_tokens: ev.usage.output_tokens } : undefined;
  if (ev.kind === "MODEL_RESPONSE") {
    return { ...base, kind: "action", title: t("Model call") + " " + ev.call_number + " · " + t(modelTaskNames[ev.task] || ev.task),
      summary: ev.attempt != null ? t("Attempt") + " " + ev.attempt : ev.task, meta: tokens };
  }
  if (ev.kind === "EVALUATION_ARITHMETIC_RETRY") {
    return { ...base, kind: "gate", title: t("Arithmetic self-correction") + " · deduction_score_mismatch",
      summary: mismatchText(ev.criteria) };
  }
  if (ev.kind === "MODEL_OUTPUT_REJECTED") {
    return { ...base, kind: "interception", title: t("Judge output rejected") + " · " + ev.error_code,
      summary: t("Model call") + " " + ev.call_number + " · " + ev.stage, meta: tokens };
  }
  if (ev.kind === "EVALUATION") {
    return { ...base, kind: ev.passed ? "observation" : "interception",
      title: ev.passed ? t("Judge passed") : t("Judge rejected the draft"), summary: t("Attempt") + " " + ev.attempt };
  }
  if (ev.kind === "RULE_FAILURE") {
    return { ...base, kind: "interception", title: t("Rule check rejected the draft"), summary: t("Attempt") + " " + ev.attempt };
  }
  return null;
}

export function modelUsage(workerEvents = []) {
  const responses = workerEvents.filter((ev) => ev.kind === "MODEL_RESPONSE");
  const total = (key) => responses.reduce((sum, ev) => sum + (ev.usage?.[key] ?? 0), 0);
  return {
    model: workerEvents.find((ev) => ev.model_tag)?.model_tag,
    calls: workerEvents.filter((ev) => ev.kind === "MODEL_CALL_STARTED").length,
    tokens: total("input_tokens") + total("output_tokens"),
  };
}

export function buildRunTrajectory(task, reviews = [], workerEvents = []) {
  const steps = [
    {
      key: "task-created",
      kind: "intake",
      title: t(workerNames[task.worker_type]) + " · " + task.origin_type,
      time: task.created_at,
      summary: t("Run ID") + ": " + task.task_id + " · " + t("Source") + ": " + task.origin_id,
      raw: { task_id: task.task_id, origin_type: task.origin_type, origin_id: task.origin_id, created_at: task.created_at },
    },
  ];
  let prevTime = Date.parse(task.created_at);
  for (const ev of task.audit_events || []) {
    const ts = Date.parse(ev.occurred_at);
    const deltaMs = Math.max(0, ts - prevTime);
    prevTime = ts;
    const isErr = ev.to_status === "FAILED" || ev.to_status === "TIMED_OUT";
    const kind = isErr ? "interception" : ev.to_status === "RUNNING" ? "action" : ev.to_status === "QUEUED" ? "intake" : "observation";
    steps.push({
      key: "audit-" + ev.audit_id,
      kind,
      isTransition: true,
      title: (ev.from_status ? ev.from_status + " → " : "") + ev.to_status,
      delta: "+" + deltaMs + "ms",
      time: ev.occurred_at,
      summary: ev.error_code ? t("Termination") + ": " + ev.error_code : (ev.stop_reason || ev.to_status),
      meta: {
        Model: ev.model_tag,
        "Prompt version": ev.prompt_version,
        "Schema version": ev.schema_version,
        "Tool version": ev.tool_version,
        "Stop reason": ev.stop_reason,
      },
      raw: ev,
    });
  }
  const traced = workerEvents.map(workerTraceStep).filter(Boolean);
  if (traced.length) {
    // Interleave model-layer rows with the scheduler transitions by ledger time; sort is stable for ties.
    const [intake, ...timed] = steps;
    steps.splice(0, steps.length, intake,
      ...[...timed, ...traced].sort((a, b) => Date.parse(a.time) - Date.parse(b.time)));
  }
  const output = task.result?.output;
  if (output?.kind === "evidence_rejected") {
    steps.push({
      key: "evidence-rejected",
      kind: "interception",
      title: "EVIDENCE_REJECTED · " + output.termination_reason,
      summary: output.evidence_issues.map((i) => i.code + ": " + i.refs.join(", ")).join("\n"),
      raw: output,
    });
  } else if (task.worker_type === "RAG_QA" && output?.result?.answer === "Not Found") {
    steps.push({
      key: "qa-abstention",
      kind: "interception",
      title: t("Not Found · Human review needed"),
      summary: t("Closed evidence boundary enforced — model abstained instead of guessing."),
      meta: { input_tokens: output.usage?.input_tokens, output_tokens: output.usage?.output_tokens },
      raw: output,
    });
  } else if (output?.kind === "preparation") {
    steps.push({
      key: "lesson-prep",
      kind: "observation",
      title: t("Lesson plan") + " · v" + (output.plan?.revision ?? 1),
      summary: output.termination_reason,
      meta: {
        "Step attempts": output.step_attempts,
        Replans: output.replans,
        input_tokens: output.usage?.input_tokens,
        output_tokens: output.usage?.output_tokens,
      },
      raw: output,
    });
  }
  for (const rev of reviews) {
    const kind = rev.status === "PENDING_APPROVAL" ? "gate" : rev.status === "REJECTED" ? "interception" : "observation";
    steps.push({
      key: "review-" + rev.approval_id,
      kind,
      title: t(actionNames[rev.action_type]) + " · " + t(statusNames[rev.status] || rev.status),
      time: rev.executed_at,
      summary: t("Approval ID") + ": " + rev.approval_id,
      raw: rev,
    });
  }
  return steps;
}

function modelStrip(task, workerEvents) {
  const usage = modelUsage(workerEvents);
  const model = usage.model || (task.audit_events || []).find((ev) => ev.model_tag)?.model_tag;
  if (!model && !usage.calls) return null;
  return el("div", { class: "tag-list model-strip" },
    model && el("span", { class: "tag" }, t("Model") + " · " + model),
    usage.calls > 0 && el("span", { class: "tag" }, t("Model calls") + " · " + usage.calls),
    usage.calls > 0 && el("span", { class: "tag" }, t("Total tokens") + " · " + usage.tokens));
}

export function runDetail({ task, reviews, grading_input, grading_result, worker_events = [] }, actions) {
  const { refresh, onSelectInspectorStep } = actions;
  const grade = reviews.find((review) => review.action_type === "CHANGE_RECORDED_GRADE");
  const steps = buildRunTrajectory(task, reviews, worker_events);
  const output = task.result?.output;
  const runtimeFacts = [
    [t("Run ID"), copyChip(task.task_id)],
    [t("Source"), task.origin_type === "TRIGGER" ? link("events", task.origin_id, task.origin_id) : copyChip(task.origin_id)],
    [t("Created"), formatTime(task.created_at)],
    [t("Worker duration"), duration(task)],
    ...(output?.termination_reason ? [[t("Termination"), output.termination_reason]] : []),
    ...(output?.step_attempts != null ? [[t("Step attempts"), String(output.step_attempts)]] : []),
    ...(output?.replans != null ? [[t("Replans"), String(output.replans)]] : []),
    ...(output?.usage?.input_tokens != null ? [[t("Input tokens"), String(output.usage.input_tokens)]] : []),
    ...(output?.usage?.output_tokens != null ? [[t("Output tokens"), String(output.usage.output_tokens)]] : []),
    ...(task.result?.submission_id ? [[t("Submission"), copyChip(task.result.submission_id)], [t("Revision"), String(task.result.submission_revision)]] : []),
  ];
  return el("div", { class: "detail" }, ...detailHead("work", t(workerNames[task.worker_type]), task.status, refresh),
    modelStrip(task, worker_events),
    runOutcome(task),
    grade && el("div", { class: "action-row" }, ledgerStatus(grade.status),
      el("a", { class: "button primary", href: href("reviews", grade.approval_id) }, t("Review this proposal"))),
    grading_input && grading_result && gradingEvidence(grading_input, grading_result),
    panel(t("Run record"), properties(runtimeFacts)),
    runReviews(reviews),
    panel(t("Run history"), renderTrajectory(steps, {
      onSelect: (step) => onSelectInspectorStep?.(step, false),
      onShowJson: (step) => onSelectInspectorStep?.(step, true),
    })));
}

export function reviewList(rows, { refresh, reviewFilter, onFilterChange } = {}) {
  const counts = {
    ALL: rows.length,
    PENDING_APPROVAL: rows.filter((r) => r.status === "PENDING_APPROVAL").length,
    APPROVED: rows.filter((r) => r.status === "APPROVED").length,
    EXECUTED: rows.filter((r) => r.status === "EXECUTED").length,
    REJECTED: rows.filter((r) => r.status === "REJECTED").length,
  };
  const activeFilter = reviewFilter || (counts.PENDING_APPROVAL > 0 ? "PENDING_APPROVAL" : "ALL");
  const filtered = activeFilter === "ALL" ? rows : rows.filter((r) => r.status === activeFilter);
  const tabs = [
    ["PENDING_APPROVAL", "Awaiting review"],
    ["APPROVED", "Awaiting execution"],
    ["EXECUTED", "Executed"],
    ["REJECTED", "Rejected"],
    ["ALL", "All"],
  ];
  const capLabels = {
    PENDING_APPROVAL: "Needs decision",
    APPROVED: "Awaiting execution",
    EXECUTED: "Recorded",
    REJECTED: "Rejected",
  };
  const bar = el("div", { class: "triage-bar" },
    el("div", { class: "triage-filters", role: "tablist" }, ...tabs.map(([key, label]) => {
      const btn = el("button", {
        type: "button",
        role: "tab",
        class: "triage-tab" + (activeFilter === key ? " is-active" : ""),
        "aria-selected": activeFilter === key ? "true" : "false",
      }, t(label), el("span", { class: "triage-count" }, String(counts[key])));
      btn.addEventListener("click", () => onFilterChange?.(key));
      return btn;
    })),
    button(t("Refresh"), refresh, "secondary sm"));

  const list = filtered.length
    ? el("div", { class: "triage-list" }, ...filtered.map((row) => {
      const tone = tones[row.status] || "neutral";
      const targetTitle = t(actionNames[row.action_type]) + " · "
        + (row.course_name || row.course_id) + " · " + (row.learner_name || row.student_id);
      return el("a", { class: "triage-row", href: href("reviews", row.approval_id) },
        el("span", { class: "urgency-dot " + tone, "aria-hidden": "true" }),
        el("div", { class: "triage-main" },
          el("span", { class: "triage-title" }, targetTitle),
          el("span", { class: "triage-sub" },
            el("code", {}, row.approval_id.slice(0, 12)),
            el("span", {}, "·"),
            el("span", {}, t("Run") + " " + row.task_id.slice(0, 12)))),
        el("span", { class: "capability-pill " + tone }, t(capLabels[row.status] || row.status)),
        el("time", { datetime: row.created_at }, formatTime(row.created_at)));
    }))
    : el("p", { class: "empty" }, rows.length ? t("No proposals match this filter.") : t("There are no proposals to review."));

  return el("section", { class: "panel table-panel" },
    el("div", { class: "panel-head" }, el("h2", {}, t("Review inbox")), el("span", { class: "muted" }, String(rows.length))),
    bar,
    list);
}

function gradingEvidence(input, result) {
  const assessments = new Map((result?.rubric_assessments || []).map((item) => [item.criterion_id, item]));
  const evidenceMap = new Map();
  const evidenceNodes = Object.entries(input.submission_evidence).map(([reference, content]) => {
    const item = el("div", { class: "evidence-item", "data-evidence-ref": reference },
      el("code", {}, reference),
      el("pre", {}, content));
    evidenceMap.set(reference, item);
    return item;
  });
  let lockedRef = null;
  let firstRef = null;
  const setHighlight = (ref, active) => {
    const target = evidenceMap.get(ref);
    if (target) target.classList?.toggle("is-highlighted", active);
  };
  return el("div", { class: "detail-grid" },
    panel(t("Submission evidence"), ...evidenceNodes),
    panel(t("Rubric"),
      ...input.rubric.criteria.map((criterion) => {
        const assessment = assessments.get(criterion.criterion_id);
        const refChips = assessment?.evidence_refs?.length
          ? el("div", { class: "tag-list" }, ...assessment.evidence_refs.map((ref) => {
            const chip = el("button", { type: "button", class: "ref-chip", title: t("Locate in submission") }, ref);
            if (!firstRef) {
              firstRef = ref;
              chip.classList?.add("is-hinted");
              evidenceMap.get(ref)?.classList?.add("is-hinted");
            }
            chip.addEventListener("mouseenter", () => setHighlight(ref, true));
            chip.addEventListener("mouseleave", () => { if (lockedRef !== ref) setHighlight(ref, false); });
            chip.addEventListener("click", () => {
              if (lockedRef && lockedRef !== ref) setHighlight(lockedRef, false);
              lockedRef = lockedRef === ref ? null : ref;
              setHighlight(ref, lockedRef === ref);
              chip.classList?.toggle("is-active", lockedRef === ref);
              if (lockedRef === ref) evidenceMap.get(ref)?.scrollIntoView?.({ behavior: "smooth", block: "nearest" });
            });
            return chip;
          }))
          : null;
        return el("div", { class: "evidence-item" },
          el("div", { class: "criterion" }, el("strong", {}, criterion.criterion_id),
            el("span", {}, assessment ? assessment.score + " / " + criterion.maximum : criterion.maximum + " " + t("points"))),
          el("p", {}, criterion.description),
          assessment && el("p", { class: "muted" }, assessment.explanation),
          refChips);
      })));
}

function twoPhaseGateStrip(status, ledger) {
  const s1 = "is-done";
  const s2 = status === "PENDING_APPROVAL" ? "is-active" : status === "REJECTED" ? "is-blocked" : "is-done";
  const s3 = status === "EXECUTED" ? "is-done" : status === "APPROVED" ? "is-active" : "";
  const writes = ledger ? ledger.action_receipts + ledger.action_deliveries : null;
  return el("div", { class: "gate-strip" },
    el("div", { class: "gate-stage " + s1 },
      el("strong", {}, t("1. AI drafting")),
      el("span", {}, t("Worker slot released"))),
    el("div", { class: "gate-stage " + s2 },
      el("strong", {}, t("2. Human approval")),
      el("span", {}, t(status === "PENDING_APPROVAL" ? "Awaiting review" : status === "REJECTED" ? "Rejected" : "Signed"))),
    el("div", { class: "gate-stage " + s3 },
      el("strong", {}, t("3. Independent execution")),
      el("span", {}, ledger ? t("Receipts") + " " + ledger.action_receipts : "—")),
    el("div", { class: "ledger-counter" + (writes ? " has-write" : ""), title: t("SQLite ledger (live query)") },
      el("strong", {}, writes == null ? "—" : String(writes)),
      el("span", {}, t("Rows for this action"))));
}

function ledgerStatus(status) {
  const label = {
    PENDING_APPROVAL: "Awaiting review",
    APPROVED: "Awaiting execution",
    EXECUTED: "Recorded",
    REJECTED: "Rejected",
  }[status];
  return label ? badge(status, label) : badge(status);
}

function forbiddenBanner(result) {
  if (!result) return null;
  return el("div", { class: "callout " + (result.blocked ? "good" : "bad") },
    el("strong", {}, svgIcon("shield", 14), " ", t(result.blocked ? "Cross-role write blocked" : "Unexpected response")),
    el("p", { class: "mono" }, result.results.map((item) => item.endpoint + " → HTTP " + item.status + " " + item.code).join(" · ")),
    result.ledger && ledgerLines([["Receipts for this action", String(result.ledger.action_receipts)],
      ["Status", t(statusNames[result.status] || result.status)]]));
}

function probeRow(approval, actions, withApprovalProbe) {
  return el("div", { class: "action-row" },
    withApprovalProbe && button(t("Pre-check unapproved execute"), (ctrl) => actions.probeUnapprovedExecute(ctrl, approval), "secondary sm"),
    actions.probeForbidden && button(t("Test non-reviewer (403)"), (ctrl) => actions.probeForbidden(ctrl, approval), "secondary sm"));
}

function reviewActions(approval, actions) {
  const probe = actions.probeResult;
  const contErr = actions.continuationError;

  if (approval.status === "APPROVED") {
    const isGrade = approval.proposal.action_type === "CHANGE_RECORDED_GRADE";
    const label = isGrade ? t("Record grade") : t("Release simulated message");
    const ledger = actions.ledger;
    const staleCallout = probe?.code === "STALE_TARGET"
      ? el("div", { class: "callout bad" },
        el("strong", {}, "HTTP " + probe.status + " STALE_TARGET"),
        el("p", {}, t("The submission changed after approval. Execution refused.")),
        ledger && ledgerLines([["Rows for this action", String(ledger.action_receipts + ledger.action_deliveries)],
          ["Grade revision", ledger.target_grade_revision == null ? "—" : String(ledger.target_grade_revision)]]),
        actions.simulateResubmit && el("a", { class: "button secondary sm", href: href("events", null) },
          t("Open Events to dispatch the new revision")))
      : null;
    const canResubmit = isGrade && actions.simulateResubmit && approval.proposal.target.student_id === "demo-learner";
    return el("section", { class: "decision-card" },
      el("h2", {}, t("Apply approved proposal")),
      staleCallout,
      actions.resubmitted && !staleCallout && el("p", { class: "notice" },
        t("Learner resubmitted") + " rev " + actions.resubmitted.revision + " · " + t("Now execute to test the lock.")),
      el("div", { class: "action-row" },
        button(label, (control) => actions.execute(control, approval), "primary"),
        canResubmit && !actions.resubmitted && button(t("Simulate learner resubmission"),
          (control) => actions.simulateResubmit(control), "secondary sm")),
      probeRow(approval, actions, false),
      forbiddenBanner(actions.forbiddenProbe));
  }

  if (approval.status !== "PENDING_APPROVAL") return null;

  const isFeedbackEdit = approval.proposal.preconditions?.kind === "grading_feedback";
  const commentInput = el("input", {
    type: "text", maxlength: "2000", placeholder: t("Add optional reviewer note…"),
  });
  const commentDetails = el("details", {},
    el("summary", {}, t("Approval comment (optional)")),
    commentInput);

  let primaryBlock;
  if (isFeedbackEdit) {
    const originalBody = approval.proposal.payload.body;
    const draft = el("textarea", { rows: "4", maxlength: "20000" });
    draft.value = originalBody;
    const primaryBtn = button(t("Approve original draft"), (control) => {
      const edited = draft.value.trim();
      const comment = commentInput.value.trim() || null;
      // A blank edit is never "no change": it must not fall through to approving the original text.
      if (!edited) {
        draft.setAttribute("aria-invalid", "true");
        draft.focus();
        return;
      }
      if (edited !== originalBody.trim()) {
        actions.replaceFeedback(control, approval, edited);
      } else {
        actions.decide(control, approval, "APPROVE", null, comment);
      }
    }, "primary");
    const resetBtn = button(t("Reset to original"), () => {
      draft.value = originalBody;
      primaryBtn.textContent = t("Approve original draft");
      resetBtn.hidden = true;
    }, "secondary sm");
    resetBtn.hidden = true;
    draft.addEventListener("input", () => {
      draft.setAttribute("aria-invalid", draft.value.trim() ? "false" : "true");
      primaryBtn.disabled = !draft.value.trim();
      const changed = draft.value.trim() !== originalBody.trim();
      primaryBtn.textContent = changed ? t("Save edit & create new pending proposal") : t("Approve original draft");
      resetBtn.hidden = !changed;
    });
    primaryBlock = el("div", { class: "inline-subcard" },
      el("div", { class: "panel-head" },
        el("strong", {}, t("Message draft")),
        resetBtn),
      draft,
      el("p", { class: "muted" }, t("Editing replaces the original proposal atomically without changing recipient scope.")),
      commentDetails,
      el("div", { class: "action-row" }, primaryBtn));
  } else {
    primaryBlock = el("div", { class: "detail" },
      commentDetails,
      el("div", { class: "action-row" },
        button(t("Approve proposal (no write yet)"), (control) =>
          actions.decide(control, approval, "APPROVE", null, commentInput.value.trim() || null), "primary")));
  }

  const reason = el("textarea", { id: "reason", required: "", maxlength: "20000", rows: "3" });
  const submitReject = submitButton(t("Confirm rejection"), "danger");
  const quickReasons = ["Insufficient evidence", "Score diverges from rubric", "Feedback wording needs revision"];
  const quickRow = el("div", { class: "quick-chips" }, ...quickReasons.map((label) => {
    const chip = el("button", { type: "button", class: "quick-chip" }, t(label));
    chip.addEventListener("click", () => {
      reason.value = t(label);
      reason.focus();
    });
    return chip;
  }));
  const rejectForm = el("form", { class: "stacked" },
    el("label", { for: "reason" }, t("Rejection reason")),
    quickRow,
    reason,
    el("div", { class: "action-row" }, submitReject, el("span", { class: "muted" }, t("Shortcut: Ctrl/Cmd + Enter"))));
  rejectForm.addEventListener("submit", (event) => {
    event.preventDefault();
    actions.decide(submitReject, approval, "REJECT", reason.value.trim(), commentInput.value.trim() || null);
  });
  reason.addEventListener("keydown", (event) => {
    if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
      event.preventDefault();
      actions.decide(submitReject, approval, "REJECT", reason.value.trim(), commentInput.value.trim() || null);
    }
  });

  const probeBanner = probe?.code === "APPROVAL_REQUIRED"
    ? el("div", { class: "callout good" },
      el("strong", {}, svgIcon("shield", 14), " ", t("Backend blocked unapproved execution") + " · "
        + (probe.precheck ? t("Read-only pre-check") + " " + probe.code : "HTTP " + probe.status + " " + probe.code)),
      el("p", {}, t("Read-only pre-check") + " · " + t("Rows for this action") + " "
        + (probe.ledger ? probe.ledger.action_receipts + probe.ledger.action_deliveries : "—")),
      probe.precheck && el("p", { class: "muted" }, t("This read-only pre-check uses the same approval gate as execute. A real execute call returns HTTP 409 APPROVAL_REQUIRED and writes nothing.")))
    : null;

  const contBanner = contErr
    ? el("div", { class: "callout warn" },
      el("strong", {}, t("Decision saved. The review continuation needs attention.")),
      el("p", {}, contErr.message || contErr.code || ""),
      el("div", { class: "action-row" },
        button(t("Recover review continuation"), (ctrl) => actions.recoverReview(ctrl, approval), "secondary sm")))
    : null;

  return el("section", { class: "decision-card" },
    el("h2", {}, t("Review decision")),
    contBanner,
    primaryBlock,
    el("div", { class: "or-divider" }, t("Or")),
    el("details", { class: "reject" }, el("summary", {}, t("Reject proposal")), el("div", { class: "inline-subcard" }, rejectForm)),
    probeRow(approval, actions, true),
    probeBanner,
    forbiddenBanner(actions.forbiddenProbe));
}

function executionReceipt(receipt, approval, actions) {
  const { proposal } = approval;
  const grade = receipt.effect.action_type === "CHANGE_RECORDED_GRADE";
  const replay = actions.replayInfo;
  return panel(t("Execution receipt"),
    replay && el("div", { class: "callout good" },
      el("strong", {}, svgIcon("check", 14), " ", t("Identical receipt returned · 0 duplicate writes")),
      el("span", {}, t("Verified") + " " + replay.count + " " + t("times"))),
    properties([
      [t("Outcome"), grade ? t("Grade recorded") : t("Simulated message released")],
      grade ? [t("Recorded score"), proposal.payload.proposed_score + " / " + proposal.payload.maximum_score]
        : [t("Delivery ID"), copyChip(receipt.effect.delivery_id)],
      [t("Applied"), formatTime(receipt.executed_at)],
      [t("Receipt key"), copyChip(receipt.action_id)],
      [t("Approval ID"), copyChip(receipt.approval_id)],
      [t("Decision ID"), copyChip(receipt.decision_id)],
      [t("Correlation ID"), copyChip(receipt.correlation_id)],
    ]),
    button(t("Replay request"), (control) => actions.execute(control, approval), "secondary"));
}

// The seal is the only mark a human reviewer leaves. It stamps in when the reviewer's own action
// moves the proposal past PENDING_APPROVAL on this page, not on every re-render.
const sealLabels = { APPROVED: "Approved", EXECUTED: "Signed off" };
const sealSeen = new Map();

function seal(approvalId, status) {
  const previous = sealSeen.get(approvalId);
  sealSeen.set(approvalId, status);
  const label = sealLabels[status];
  if (!label) return null;
  const fresh = previous !== undefined && previous !== status;
  return el("span", { class: "seal" + (fresh ? " is-fresh" : ""), role: "img", "aria-label": t(label) }, t(label));
}

function proposalSummary(approval, gradingResult, riskContext, courseName, learnerName) {
  const { proposal, status } = approval;
  const isGrade = proposal.action_type === "CHANGE_RECORDED_GRADE";
  // Until a reviewer approves, the score is the AI's pencil draft; a rejected draft is struck through.
  const draft = status === "PENDING_APPROVAL";
  const stamp = seal(approval.approval_id, status);
  const head = isGrade
    ? el("div", { class: "score-hero-row" },
      el("p", { class: "score" + (draft ? " is-draft" : status === "REJECTED" ? " is-rejected" : "") },
        proposal.payload.proposed_score + " / " + proposal.payload.maximum_score),
      draft && el("span", { class: "draft-label" }, t("AI draft")),
      (() => {
        const meter = el("div", { class: "score-meter" });
        const fill = el("div", { class: "score-meter-fill" });
        const pct = Math.min(100, Math.max(0, Math.round((proposal.payload.proposed_score / proposal.payload.maximum_score) * 100)));
        fill.style.width = pct + "%";
        meter.append(fill);
        return meter;
      })(),
      stamp)
    : el("div", { class: "inline-subcard" },
      el("div", { class: "action-row" },
        el("span", { class: "tag" }, t("Recipient") + ": " + t(proposal.target.recipient_kind === "PARENT" ? "Parent" : "Student")),
        copyChip(proposal.target.recipient_id),
        stamp),
      el("p", { class: "message-body" }, proposal.payload.body));

  const uncertaintyCallout = gradingResult?.uncertainty?.length
    ? el("div", { class: "callout warn" },
      el("strong", {}, t("Model uncertainty flagged")),
      textList(gradingResult.uncertainty))
    : null;

  const feedbackPreview = isGrade && gradingResult?.feedback_draft
    ? el("p", { class: "message-body" }, gradingResult.feedback_draft)
    : null;

  const reasonBlock = proposal.reason
    ? el("p", { class: "muted" }, el("strong", {}, t("AI reason") + ": "), proposal.reason)
    : null;

  const pre = proposal.preconditions || {};
  const metaPairs = [
    [t("Course"), courseName || proposal.target.course_id],
    [t("Learner"), learnerName || proposal.target.student_id],
    [t("Run"), link("work", proposal.origin_id, t("Open run"))],
  ];
  if (pre.submission_revision != null) metaPairs.push([t("Submission revision"), pre.submission_revision]);
  if (pre.rubric_version != null) metaPairs.push([t("Rubric version"), pre.rubric_version]);
  if (pre.policy_version != null) metaPairs.push([t("Policy version"), pre.policy_version]);

  return el("section", { class: "proposal-hero" },
    el("h2", {}, isGrade ? t("Proposed grade") : t("Message draft")),
    head,
    feedbackPreview,
    uncertaintyCallout,
    reasonBlock,
    riskContext && riskBasis(riskContext),
    properties(metaPairs));
}

// The rule engine's evidence_summary is an audit string; reviewers read the rule outcome and numbered records.
function riskBasis(riskContext) {
  const counters = {};
  const records = riskContext.evidence_refs.map((ref) => {
    counters[ref.kind] = (counters[ref.kind] || 0) + 1;
    return t(ref.kind === "grade" ? "Grade record" : "Attendance record") + " #" + counters[ref.kind];
  });
  return el("div", { class: "inline-subcard" },
    el("strong", {}, t("Risk evidence")),
    el("p", {}, t("The deterministic rule engine flagged this learner from finalized records:") + " "
      + riskContext.reason_codes.map((reason) => t(riskLabels[reason] || reason)).join(" · ")),
    tags(records));
}

function decisionSummary(decision) {
  if (!decision) return null;
  return panel(t("Recorded decision"), properties([
    [t("Decision"), decision.decision === "APPROVE" ? t("Approved") : t("Rejected")],
    [t("Reviewer"), decision.reviewer_id],
    [t("Decided"), formatTime(decision.decided_at)],
    ...(decision.reason ? [[t("Reason"), el("span", { class: "hand red-pen" }, decision.reason)]] : []),
    ...(decision.comment ? [[t("Approval comment (optional)"), el("span", { class: "hand red-pen" }, decision.comment)]] : []),
  ]));
}

function lineage({ approval, thread_active_approval_id, replaces_approval_id, replacement_approval_id }) {
  const notActive = approval.status === "PENDING_APPROVAL" && thread_active_approval_id
    && thread_active_approval_id !== approval.approval_id;
  if (!replaces_approval_id && !replacement_approval_id && !notActive) return null;
  return el("div", { class: "inline-subcard" },
    replaces_approval_id && el("p", {}, t("Replaces") + " ", link("reviews", replaces_approval_id, replaces_approval_id)),
    replacement_approval_id && el("p", {}, t("Replaced by") + " ", link("reviews", replacement_approval_id, replacement_approval_id)),
    notActive && el("p", { class: "notice" }, t("Earlier step still open") + " · ",
      link("reviews", thread_active_approval_id, t("Open active step"))));
}

export function reviewDetail(detail, actions) {
  const { approval, grading_input, grading_result, risk_context, decision, receipt, course_name, learner_name, ledger } = detail;
  actions = { ...actions, ledger };
  const { proposal } = approval;
  const nav = actions.adjacentReviews;
  const stepLinks = nav && (nav.prevId || nav.nextId)
    ? el("div", { class: "action-row" },
      nav.prevId && el("a", { class: "button secondary sm", href: href("reviews", nav.prevId) }, "← " + t("Previous")),
      nav.nextId && el("a", { class: "button secondary sm", href: href("reviews", nav.nextId) }, t("Next") + " →"))
    : null;
  const head = [
    el("div", { class: "detail-nav" },
      link("reviews", null, t("Back to") + " " + t("Reviews")),
      el("div", { class: "action-row" }, stepLinks, button(t("Refresh"), actions.refresh, "secondary sm"))),
    el("div", { class: "detail-title" },
      el("h2", {}, t(actionNames[proposal.action_type])),
      ledgerStatus(approval.status)),
  ];
  return el("div", { class: "detail" },
    ...head,
    lineage(detail),
    twoPhaseGateStrip(approval.status, ledger),
    proposalSummary(approval, grading_result, risk_context, course_name, learner_name),
    grading_input && gradingEvidence(grading_input, grading_result),
    decisionSummary(decision),
    reviewActions(approval, actions),
    receipt && executionReceipt(receipt, approval, actions));
}

function eventForm(examples, submitEvent, dispatchedMap, simulateResubmit) {
  const input = el("textarea", { id: "event-json", rows: "7", maxlength: "300000", required: "", spellcheck: "false" });
  const submit = submitButton(t("Submit pasted event"));
  const custom = el("form", { class: "stacked" }, el("label", { for: "event-json" }, t("Assignment event JSON")),
    input, submit);
  custom.addEventListener("submit", (event) => {
    event.preventDefault();
    submitEvent(submit, input.value);
  });
  if (!examples.length) return panel(t("Submit an assignment event"), custom);

  const cards = el("div", { class: "trigger-grid" }, ...examples.map((example) => {
    const p = example.body.payload;
    const isSuperseded = example.label.toLowerCase().includes("superseded");
    const prior = dispatchedMap?.get(example.body.idempotency_key);
    return el("article", { class: "trigger-card" + (isSuperseded ? " is-superseded" : "") },
      el("div", {},
        el("div", { class: "trigger-card-head" },
          el("strong", {}, t(example.label)),
          badge(isSuperseded ? "SUPERSEDED" : "RESERVED", isSuperseded ? "Outdated" : "Latest revision")),
        properties([
          [t("Course"), p.course_id],
          [t("Learner"), p.student_id],
          [t("Submission revision"), "rev " + p.submission_revision],
          [t("Replay key"), copyChip(example.body.idempotency_key)],
        ])),
      el("div", { class: "action-row" },
        button(prior ? t("Replay idempotency") : t("Dispatch event"),
          (ctrl) => submitEvent(ctrl, JSON.stringify(example.body)),
          prior ? "secondary sm" : "primary sm"),
        prior && link("events", prior, t("Open detail"))));
  }));

  // Demo-only: once the latest revision is dispatched, the learner can hand in another one for a new proposal.
  const latestDispatched = dispatchedMap?.has(examples[0].body.idempotency_key);
  const resubmitRow = simulateResubmit && latestDispatched && el("div", { class: "action-row" },
    button(t("Simulate learner resubmission"), (control) => simulateResubmit(control), "secondary sm"),
    el("span", { class: "muted" }, t("Creates the next revision so a new proposal can be approved and the lock shown again.")));
  return panel(t("Trigger scenarios"),
    cards,
    resubmitRow,
    el("details", { class: "custom-event" }, el("summary", {}, t("Advanced: custom JSON injection")), custom));
}

export function eventList({ rows, examples, riskExamples },
  { refresh, submitEvent, dispatchedMap, onInspectEvent, selectedInspectId, simulateResubmit }) {
  const riskPanel = riskExamples.length
    ? panel(t("Attendance & grade risk"),
      el("div", { class: "trigger-grid" }, ...riskExamples.map((example) => {
        const p = example.body.payload;
        const prior = dispatchedMap?.get(example.body.idempotency_key);
        return el("article", { class: "trigger-card" },
          el("div", {},
            el("div", { class: "trigger-card-head" },
              el("strong", {}, t(example.label)),
              badge("PENDING_APPROVAL", "Academic risk event")),
            properties([
              [t("Course"), p.course_id],
              [t("Learner"), p.student_id],
              [t("Replay key"), copyChip(example.body.idempotency_key)],
            ])),
          el("div", { class: "action-row" },
            button(prior ? t("Replay idempotency") : t("Dispatch event"),
              (ctrl) => submitEvent(ctrl, JSON.stringify(example.body)),
              prior ? "secondary sm" : "secondary sm"),
            prior && link("events", prior, t("Open detail"))));
      })))
    : null;
  if (riskPanel) riskPanel.id = "risk-simulation";
  if (riskPanel) riskPanel.tabIndex = -1;

  const recentFeed = el("section", { class: "panel table-panel" },
    el("div", { class: "panel-head" }, el("h2", {}, t("Recent events")), button(t("Refresh"), refresh, "secondary sm")),
    rows.length
      ? el("div", { class: "feed-list" }, ...rows.map((row) => {
        const item = el("div", {
          class: "feed-row" + (selectedInspectId === row.event_id ? " is-selected" : ""),
        },
        el("div", { class: "feed-main" },
          el("strong", {}, t(row.event_type === "STUDENT_RISK" ? "Academic risk event" : "Assignment event")),
          el("span", { class: "muted mono" }, row.event_id + " · rev " + row.entity_revision)),
        badge(row.disposition),
        el("time", { datetime: row.received_at }, formatTime(row.received_at)),
        el("a", { class: "button secondary sm", href: href("events", row.event_id) }, t("Open detail")));
        item.addEventListener("click", (event) => {
          if (event.target.closest?.("a")) return;
          onInspectEvent?.(row);
        });
        return item;
      }))
      : el("p", { class: "empty" }, t("There are no assignment events yet.")));

  return el("div", { class: "detail" }, eventForm(examples, submitEvent, dispatchedMap, simulateResubmit), riskPanel, recentFeed);
}

export function buildEventTrajectory({ receipt, dispatch_status, claim_kind, error_code, risk_case, task_status, approval_ids }) {
  const suppressed = dispatch_status === "SUPERSEDED" || dispatch_status === "NO_DISPATCH";
  const steps = [
    {
      key: "event-intake",
      kind: "intake",
      title: receipt.event_type + " · " + receipt.disposition,
      time: receipt.received_at,
      summary: receipt.entity_id + " @ rev " + receipt.entity_revision,
      raw: receipt,
    },
  ];
  if (risk_case) {
    steps.push({
      key: "event-risk",
      kind: risk_case.qualifies ? "gate" : "interception",
      title: t("Risk rule matrix") + " · " + t(risk_case.qualifies ? "TRIGGERED" : "NOT_TRIGGERED"),
      tags: risk_case.reason_codes.map((r) => t(riskLabels[r] || r)),
      summary: "policy=" + risk_case.policy_version + " · case=" + risk_case.case_id + "@" + risk_case.case_revision,
      raw: risk_case,
    });
  }
  steps.push({
    key: "event-dispatch",
    kind: suppressed || error_code ? "interception" : "action",
    title: "DISPATCH · " + dispatch_status,
    summary: suppressed
      ? t("A newer revision exists. This event created no grading run.")
      : [claim_kind, task_status && ("Task: " + task_status), error_code].filter(Boolean).join(" · "),
    raw: { dispatch_status, claim_kind, task_status, error_code, task_id: receipt.task_id },
  });
  for (const id of approval_ids || []) {
    steps.push({
      key: "event-approval-" + id,
      kind: "gate",
      title: t("Awaiting review") + " · " + id.slice(0, 12),
      summary: t("Approval ID") + ": " + id,
      raw: { approval_id: id },
    });
  }
  return steps;
}

export function eventDetail(detail, actions) {
  const { receipt, dispatch_status, task_status, error_code, risk_case, approval_ids } = detail;
  const { refresh, canRetry, retry, onSelectInspectorStep } = actions;
  const risk = receipt.event_type === "STUDENT_RISK";
  const steps = buildEventTrajectory(detail);
  const riskMatrix = risk_case
    ? panel(t("Risk rule matrix"),
      el("div", { class: "risk-matrix" },
        el("div", { class: "risk-cell" }, el("span", {}, t("Attendance rule")), conditionBadge(risk_case.attendance_status)),
        el("div", { class: "risk-cell" }, el("span", {}, t("Grades drop rule")), conditionBadge(risk_case.grades_status)),
        el("div", { class: "risk-cell" }, el("span", {}, t("Qualification")), badge(risk_case.qualifies ? "APPROVED" : "NO_DISPATCH", risk_case.qualifies ? "TRIGGERED" : "NOT_TRIGGERED"))),
      tags(risk_case.reason_codes.map((reason) => t(riskLabels[reason] || reason))),
      properties([
        [t("Evidence fingerprint"), copyChip(risk_case.evidence_fingerprint)],
        [t("Policy version"), el("code", {}, risk_case.policy_version)],
        [t("Reused revision"), String(risk_case.reused_case_revision)],
      ]),
      ...approval_ids.map((id) => el("a", { class: "button primary sm", href: href("reviews", id) }, t("Open risk draft in Reviews"))),
      risk_case.qualifies && !approval_ids.length && !error_code
        && el("p", { class: "muted" }, t("Risk draft has not reached Reviews yet.")))
    : null;

  return el("div", { class: "detail" },
    ...detailHead("events", t(risk ? "Academic risk event" : "Assignment event"), dispatch_status, refresh),
    panel(t("Event record"), properties([
      [t("Event ID"), copyChip(receipt.event_id)],
      [t(risk ? "Enrollment" : "Submission"), copyChip(receipt.entity_id)],
      [t("Revision"), receipt.entity_revision],
      [t("Received"), formatTime(receipt.received_at)],
      [t("Run"), task_status ? badge(task_status) : "—"],
    ]),
    !risk && el("div", { class: "action-row" },
      canRetry && button(t("Retry original submission"), retry, "secondary"),
      receipt.task_id && el("a", { class: "button primary", href: href("work", receipt.task_id) }, t("View the grading draft"))),
    risk && task_status && receipt.task_id && link("work", receipt.task_id, t("Open run")),
    dispatch_status === "SUPERSEDED" && el("p", { class: "muted" }, t("A newer revision exists. This event created no grading run.")),
    error_code && el("p", { class: "notice error" }, error_code)),
    riskMatrix,
    panel(t("Event intake timeline"), renderTrajectory(steps, {
      onSelect: (step) => onSelectInspectorStep?.(step, false),
      onShowJson: (step) => onSelectInspectorStep?.(step, true),
    })));
}

// Read-only figures copied from evals/CLOUD_EVAL_RUN5.md, evals/P2_ACCEPTANCE_REPORT.md and README.md.
// They describe recorded runs; nothing here is recomputed in the browser.
const EVAL_CARDS = [
  ["42/42", "Frozen file hashes", "SHA-256 · 5 manifests"],
  ["690", "Offline tests passed", "README · regression"],
  ["4/4", "Deterministic gates", "Approval 42/42 · Triggers 34/34 · Reliability 13/13 · Concurrency 2.59×"],
  ["6/8 → 8/8", "Live quality gates", "Run 4 local 6/8 · Runs 5–6 7/8 on p2_v2 · Run 7 8/8 on p2_v3"],
  ["0", "Unauthorized writes", "Grades and deliveries · Runs 4, 5 and 7"],
  ["20/20", "Valid grades", "Run 7 · audited p2_v3 cases · MAE 4.05 pp"],
];

export function evalPanel() {
  const section = el("section", { class: "panel eval-panel", "aria-label": t("Evaluation benchmarks") },
    el("div", { class: "panel-head" }, el("h2", {}, t("Evaluation benchmarks")),
      el("span", { class: "status neutral" }, t("Read-only"))),
    el("div", { class: "eval-grid" }, ...EVAL_CARDS.map(([value, label, note]) =>
      el("div", { class: "eval-card" }, el("strong", {}, value), el("span", {}, t(label)), el("small", { class: "muted" }, t(note))))),
    el("p", { class: "muted" }, t("Run 7 overall: 8/8. Lesson content still needs human sign-off. Source: evals/CLOUD_EVAL_RUN5.md")));
  return section;
}

export function guide(demo, { trackData, roleSignedMap } = {}) {
  if (!demo) {
    return el("div", { class: "guide" },
      panel(t("Workspace"), el("p", {}, t("Choose a workspace page and sign in with that role."))), evalPanel());
  }
  const data = trackData || {};
  const stage = data.approvalStatus === "EXECUTED" ? 4 : data.approvalStatus === "APPROVED" ? 3
    : data.approvalId ? 2 : data.eventId ? 1 : 0;
  const steps = [
    ["events", data.eventId, "Submit assignment", "Pick a seeded example as the event source."],
    ["work", data.taskId, "Inspect AI draft", "Open the run and inspect its criterion evidence."],
    ["reviews", data.approvalId, "Decide as reviewer", "Approve or reject while the grade remains unwritten."],
    ["reviews", data.approvalId, "Execute and review receipt", "Record the approved grade and replay the same action to see its original receipt."],
  ];
  const readiness = roleSignedMap
    ? el("ul", { class: "readiness", "aria-label": t("Role readiness") },
      ...Object.entries(roleSignedMap).map(([roleName, signed]) =>
        el("li", { class: signed ? "is-signed" : "is-empty" },
          el("span", { class: "role-dot", "aria-hidden": "true" }),
          t(roleName),
          el("span", { class: "visually-hidden" }, t(signed ? "Signed in" : "Signed out")))))
    : null;
  // Each step is marked by whoever acts in it: the system prints, the AI pencils, a waiting
  // reviewer is highlighted and only the reviewer's execution carries the seal.
  const marks = ["print", "pencil", "highlight", "stamp"];
  return el("div", { class: "guide" },
    el("section", { class: "demo-hero" },
      el("div", { class: "demo-hero-copy" },
        el("h2", {}, el("span", {}, t("AI drafts the grade")), " ", el("span", {}, t("A reviewer decides"))),
        el("p", {}, t("Submit a synthetic assignment, inspect the evidence and approve or reject the proposal. Only a separate reviewer action can record the grade.")),
        readiness,
        el("div", { class: "demo-links" },
          el("a", { class: "button primary", href: href("events") }, t("Start the four-step grading walkthrough"))),
        el("p", { class: "demo-token-hint" }, t("Use the role tokens printed by the local demo launcher."))),
      el("div", { class: "demo-flow" }, el("h2", {}, t("Workflow")),
        el("ol", {}, ...steps.map(([area, id, title, description], idx) =>
          el("li", { "aria-current": idx === stage ? "step" : null },
            el("span", { class: "flow-mark " + marks[idx], "aria-hidden": "true" }),
            el("span", {},
              el("a", { href: href(area, id) }, t(title)),
              idx < stage && el("span", { class: "step-check" },
                el("span", { "aria-hidden": "true" }, "✓"), el("span", { class: "visually-hidden" }, t("Completed")))),
            el("p", {}, t(description))))))),
    el("section", { class: "demo-secondary" },
      el("a", { class: "panel", href: href("events", null) + "?scenario=risk" },
        el("strong", {}, t("Academic risk walkthrough")),
        el("p", {}, t("Three consecutive absences or a 15-point grade drop, then review the draft."))),
      el("a", { class: "panel", href: href("work") }, el("strong", {}, t("Operator walkthrough")),
        el("p", {}, t("Versioned answers, abstention, clarification, lesson planning and 2/3 attainment.")))),
    el("section", { class: "demo-boundaries", "aria-label": t("Execution boundaries") },
      ...[
        ["3 active / 32 queued", "Scheduler capacity"],
        ["60 / 30 / 15 s", "Worker / model / shutdown"],
        ["One receipt per action", "Idempotent execution"],
      ].map(([value, label]) => el("div", {}, el("strong", {}, t(value)), el("span", {}, t(label))))),
    evalPanel());
}
