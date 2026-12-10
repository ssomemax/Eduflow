import {
  el, href, roles, guide, signIn, workList, turnFeed, runDetail, runOutcome, reviewList, reviewDetail, eventList, eventDetail,
  renderRolePopover, renderCapacitySkeleton, patchCapacitySkeleton, renderInspector, copyChip,
  buildRunTrajectory, buildEventTrajectory, ledgerDiff, burstPanel,
} from "./views.js";
import { t, toggleLanguage } from "./i18n.js";

const areas = {
  work: { path: "/workspace/api/runs", list: workList, detail: runDetail },
  reviews: { path: "/workspace/api/reviews", list: reviewList, detail: reviewDetail },
  events: { path: "/workspace/api/events", list: eventList, detail: eventDetail },
};
const view = document.querySelector("#view");
const capacity = document.querySelector("#capacity");
const title = document.querySelector("#page-title");
const sessionLabel = document.querySelector("#session-label");
const signOut = document.querySelector("#sign-out");
const offlineBadge = document.querySelector("#offline-badge");
const navigation = document.querySelectorAll("[data-area]");
const language = document.querySelector("#language");
const brandSubtitle = document.querySelector("#brand-subtitle");
const workbenchShell = document.querySelector("#workbench-shell");
const inspectorEl = document.querySelector("#inspector");
const inspectorTitle = document.querySelector("#inspector-title");
const inspectorTabs = document.querySelector("#inspector-tabs");
const inspectorBody = document.querySelector("#inspector-body");
const inspectorToggle = document.querySelector("#inspector-toggle");
const inspectorWidth = document.querySelector("#inspector-width");
const inspectorClose = document.querySelector("#inspector-close");
const rolePopoverEl = document.querySelector("#role-popover");
const navigationLabels = { guide: "Overview", work: "Work", reviews: "Reviews", events: "Events" };
const decisionKeys = new Map();
const storagePrefix = "eduflow.workspace.";
const demo = Object.hasOwn(document.body.dataset, "demoWork");
const stepper = document.querySelector("#demo-stepper");
const roleStatus = document.querySelector("#role-status");
const roleKeys = { "Event source": "event_source", Operator: "operator", Reviewer: "reviewer" };
const roleDemoAttrs = { "Event source": "demoEvents", Operator: "demoWork", Reviewer: "demoReviews" };

const uiState = {
  inspectorPref: null,
  inspectorWide: false,
  inspectorTab: "events",
  inspectorFilter: "all",
  selectedStepKey: null,
  selectedStepRaw: null,
  openRolePopover: null,
  capacity: null,
  capacityTimer: null,
  lastRoute: null,
  lastData: null,
  // The current page's own data. lastData follows the inspector, which may hold another record's detail.
  viewData: null,
  crossRoleRuns: new Map(),
  reviewFilter: null,
  reviewOrder: [],
  probeCache: new Map(),
  replayCache: new Map(),
  continuationErrors: new Map(),
  workTurns: [],
  dispatchedEvents: new Map(),
  selectedInspectItem: null,
  forbiddenCache: new Map(),
  resubmitCache: new Map(),
  burst: null,
};

function credential(role) {
  const key = roleKeys[role];
  const token = key && sessionStorage.getItem(storagePrefix + key);
  return token ? { role, token } : undefined;
}

function demoTokenFor(role) {
  if (!demo) return undefined;
  const attr = roleDemoAttrs[role];
  return attr ? document.body.dataset?.[attr] : undefined;
}

function track() {
  return JSON.parse(sessionStorage.getItem(storagePrefix + "assignment") || "null");
}

function saveTrack(data) {
  sessionStorage.setItem(storagePrefix + "assignment", JSON.stringify(data));
}

// 0-3 marks the current step; 4 means the walkthrough is complete (no step left active).
function demoStage(data) {
  if (data.approvalStatus === "EXECUTED") return 4;
  if (data.approvalStatus === "APPROVED") return 3;
  return data.approvalId ? 2 : data.eventId ? 1 : 0;
}

// The stepper belongs to the assignment walkthrough: shown on the event list where it starts and on the
// records of the tracked assignment chain, hidden on risk, Q&A, lesson and list pages.
function onAssignmentChain(data) {
  const { area, id, scenario } = currentRoute();
  if (area === "events" && !id) return scenario !== "risk";
  return Boolean(id) && [data.eventId, data.taskId, data.approvalId].includes(id);
}

function renderSteps() {
  const data = track() || {};
  stepper.hidden = !demo || !onAssignmentChain(data);
  if (stepper.hidden) return;
  const stage = demoStage(data);
  const steps = [
    ["events", data.eventId, "Submit assignment"],
    ["work", data.taskId, "Inspect AI draft"],
    ["reviews", data.approvalId, "Decide as reviewer"],
    ["reviews", data.approvalId, "Execute and review receipt"],
  ];
  stepper.replaceChildren(...steps.map(([page, id, label], index) => {
    const item = el("li", { class: index < stage ? "is-done" : null }, (index < stage ? "✓" : String(index + 1)) + " ",
      index === 0 || id ? el("a", { href: href(page, id) }, t(label)) : el("span", {}, t(label)));
    if (index === stage) item.setAttribute("aria-current", "step");
    return item;
  }));
  stepper.setAttribute("aria-label", t("Assignment demo progress"));
}

function updateTrack(context, data) {
  if (!demo || !context.id) return;
  const progress = track();
  if (!progress) return;
  if (context.area === "events" && progress.eventId === context.id && data.receipt.task_id) {
    progress.taskId = data.receipt.task_id;
  } else if (context.area === "work" && progress.taskId === context.id) {
    const grade = data.reviews.find((item) => item.action_type === "CHANGE_RECORDED_GRADE");
    if (grade) {
      progress.approvalId = grade.approval_id;
      progress.approvalStatus = grade.status;
    }
  } else if (context.area === "reviews" && progress.approvalId === context.id) {
    progress.approvalStatus = data.approval.status;
  }
  saveTrack(progress);
  renderSteps();
}

let controller;
let nextNotice;

class ApiError extends Error {
  constructor(status, detail) {
    const message = {
      STALE_TARGET: "The reviewed target changed. A fresh proposal is required.",
      FORBIDDEN: "This role token was rejected.",
      APPROVAL_REQUIRED: "Approve this proposal before executing it.",
      QUEUE_FULL: "All worker slots and the queue are full. Retry shortly.",
      INVALID_REVIEW_RESUME: "This review step is no longer current. Refresh to load the active proposal.",
      NOT_FOUND: "Record not found.",
    }[detail?.code] || detail?.message || "EduFlow could not complete the request (" + status + ").";
    super(t(message));
    this.status = status;
    this.code = detail?.code;
  }
}

async function call(path, credentials, signal, { method = "GET", body } = {}) {
  const headers = credentials.role === "Event source"
    ? { "X-EduFlow-Event-Token": credentials.token }
    : { Authorization: "Bearer " + credentials.token };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(path, { method, headers, body, signal, cache: "no-store", credentials: "omit" });
  const data = await response.json().catch(() => null);
  if (!response.ok && !data?.decision_committed) throw new ApiError(response.status, data?.error);
  return data;
}

function currentRoute() {
  const [path, query] = location.hash.replace(/^#\//, "").split("?");
  const [name, encoded] = path.split("/");
  const scenario = new URLSearchParams(query).get("scenario");
  const area = Object.hasOwn(areas, name) ? name : "guide";
  try {
    return { area, id: encoded ? decodeURIComponent(encoded) : null, scenario };
  } catch {
    return { area, id: null };
  }
}

function isWideDesktop() {
  return Boolean(window.matchMedia?.("(min-width: 1100px)")?.matches);
}

function isInspectorOpen(area) {
  if (area === "guide") return false;
  if (uiState.inspectorPref !== null) return uiState.inspectorPref;
  return isWideDesktop();
}

function renderRoleBar() {
  if (!roleStatus) return;
  roleStatus.replaceChildren(...Object.keys(roleKeys).map((name) => {
    const signed = Boolean(credential(name));
    const chip = el("button", {
      type: "button",
      class: "role-chip " + (signed ? "is-signed" : "is-empty"),
      "aria-expanded": uiState.openRolePopover === name ? "true" : "false",
    }, el("span", { class: "role-dot", "aria-hidden": "true" }),
      t(name), el("span", { class: "visually-hidden" }, t(signed ? "Signed in" : "Signed out")));
    chip.addEventListener("click", (event) => {
      event.stopPropagation();
      uiState.openRolePopover = uiState.openRolePopover === name ? null : name;
      renderPopover();
      renderRoleBar();
    });
    return chip;
  }));
}

function renderPopover() {
  if (!rolePopoverEl || typeof renderRolePopover !== "function") return;
  const role = uiState.openRolePopover;
  if (!role) {
    rolePopoverEl.hidden = true;
    rolePopoverEl.replaceChildren();
    return;
  }
  const signedIn = Boolean(credential(role));
  rolePopoverEl.hidden = false;
  rolePopoverEl.replaceChildren(renderRolePopover(role, {
    signedIn,
    demoToken: demoTokenFor(role),
    onConnect: (control, token, showError) => connectRole(role, control, token, showError),
    onSignOut: () => {
      sessionStorage.removeItem(storagePrefix + roleKeys[role]);
      if (role === "Operator") {
        uiState.capacity = null;
        uiState.crossRoleRuns.clear();
      }
      uiState.openRolePopover = null;
      renderPopover();
      open();
    },
    onClose: () => {
      uiState.openRolePopover = null;
      renderPopover();
      renderRoleBar();
    },
  }));
}

function applyInspectorVisibility(area) {
  const openState = isInspectorOpen(area);
  if (inspectorToggle) {
    inspectorToggle.hidden = area === "guide";
    inspectorToggle.textContent = t("Inspector");
    inspectorToggle.setAttribute("aria-expanded", String(openState));
  }
  if (inspectorTitle) inspectorTitle.textContent = t("X-Ray Inspector");
  if (inspectorWidth) {
    inspectorWidth.title = t("Toggle width");
    inspectorWidth.setAttribute("aria-label", t("Toggle width"));
  }
  if (inspectorClose) {
    inspectorClose.title = t("Collapse inspector");
    inspectorClose.setAttribute("aria-label", t("Collapse inspector"));
  }
  if (inspectorEl) inspectorEl.hidden = !openState;
  workbenchShell?.classList?.toggle("inspector-open", openState);
  workbenchShell?.classList?.toggle("inspector-wide", openState && uiState.inspectorWide);
}

function renderShell(area) {
  title.textContent = t(navigationLabels[area]);
  brandSubtitle.textContent = t("Workspace");
  document.title = "EduFlow · " + t("Workspace");
  document.querySelector("nav").setAttribute("aria-label", t("Workspace navigation"));
  const chinese = document.documentElement.lang === "zh-CN";
  language.textContent = chinese ? "English" : "中文";
  language.lang = chinese ? "en" : "zh-CN";
  signOut.textContent = t("Sign out");
  offlineBadge.hidden = !demo;
  offlineBadge.textContent = t("Offline replay");
  offlineBadge.title = t("Deterministic replies from built-in fixtures; no live model is called.");
  const role = roles[area];
  sessionLabel.textContent = role ? t("This page requires") + " " + t(role) : "";
  renderRoleBar();
  signOut.hidden = !credential(role);
  renderSteps();
  for (const link of navigation) {
    const targetRole = roles[link.dataset.area];
    link.replaceChildren(t(navigationLabels[link.dataset.area]),
      ...(targetRole ? [el("span", { class: "nav-role" }, t(targetRole))] : []));
    if (link.dataset.area === area) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  applyInspectorVisibility(area);
  renderPopover();
}

function feedback(context, message, error = false) {
  context.notice.textContent = t(message);
  context.notice.className = error ? "notice error" : "notice";
  context.notice.hidden = false;
  // The notice sits above the page; an action near the bottom must not fail out of sight.
  if (error) context.notice.scrollIntoView({ block: "center" });
}

async function perform(context, control, action) {
  if (context.busy || context.signal.aborted) return;
  context.busy = true;
  control.disabled = true;
  language.disabled = true;
  try {
    await action();
  } catch (error) {
    if (!context.signal.aborted) feedback(context, error.message, true);
  } finally {
    context.busy = false;
    control.disabled = false;
    if (!context.signal.aborted) language.disabled = false;
  }
}

function go(area, id, message) {
  const target = href(area, id);
  if (location.hash === target) open(message);
  else {
    nextNotice = message;
    location.hash = target;
  }
}

async function connect(context, control, token) {
  await perform(context, control, async () => {
    const candidate = { role: roles[context.area], token: token.trim() };
    await call(areas[context.area].path + "?limit=1", candidate, context.signal);
    if (context.signal.aborted) return;
    sessionStorage.setItem(storagePrefix + roleKeys[candidate.role], candidate.token);
    open();
  });
}

async function connectRole(role, control, token, showError) {
  const area = Object.keys(roles).find((key) => roles[key] === role);
  if (!area || !control) return;
  control.disabled = true;
  showError?.(null);
  try {
    const candidate = { role, token: token.trim() };
    await call(areas[area].path + "?limit=1", candidate, controller?.signal);
    sessionStorage.setItem(storagePrefix + roleKeys[role], candidate.token);
    uiState.openRolePopover = null;
    renderPopover();
    open();
  } catch (error) {
    showError?.(error.message);
  } finally {
    control.disabled = false;
  }
}

async function fetchView(context) {
  const { area, id, credentials, signal } = context;
  if (area === "work" && !id) {
    const [rows, examples] = await Promise.all([
      call(areas.work.path, credentials, signal),
      call("/workspace/api/request-examples", credentials, signal),
    ]);
    return { rows, examples };
  }
  if (area === "events" && !id) {
    const [rows, examples, riskExamples] = await Promise.all([
      call(areas.events.path, credentials, signal),
      call("/workspace/api/examples", credentials, signal),
      call("/workspace/api/risk-examples", credentials, signal),
    ]);
    return { rows, examples, riskExamples };
  }
  const base = area === "events" && id ? "/triggers/events" : areas[area].path;
  return call(base + (id ? "/" + encodeURIComponent(id) : ""), credentials, signal);
}

async function submitEvent(context, text, retryEventId) {
  let body;
  try {
    body = JSON.parse(text);
  } catch {
    throw new Error(t("Enter a valid JSON assignment event."));
  }
  const risk = body?.event_type === "STUDENT_RISK";
  const path = risk ? "/triggers/academic-risk" : "/triggers/assignment-submissions";
  const { receipt, dispatch_scheduled, risk_case } = await call(path, context.credentials,
    context.signal, { method: "POST", body: JSON.stringify(body) });
  if (context.signal.aborted) return;
  if (body?.idempotency_key && receipt?.event_id) {
    uiState.dispatchedEvents.set(body.idempotency_key, receipt.event_id);
  }
  let retryConfirmed = false;
  if (demo && !risk) {
    const previous = track();
    if (retryEventId && (receipt.event_id !== retryEventId ||
        (previous?.taskId && previous.taskId !== receipt.task_id))) {
      throw new Error(t("Retry returned a different event or run ID."));
    }
    retryConfirmed = Boolean(retryEventId && previous?.taskId);
    saveTrack({
      ...(previous?.eventId === receipt.event_id ? previous : {}),
      eventId: receipt.event_id,
      taskId: receipt.task_id || (previous?.eventId === receipt.event_id ? previous.taskId : null),
      original: body,
    });
  }
  let message = risk ? "Risk event accepted." : "Assignment event accepted.";
  if (risk_case && !risk_case.qualifies) message = "Risk threshold not met.";
  else if (receipt.disposition === "SUPERSEDED") message = "Superseded event saved to history.";
  else if (!dispatch_scheduled) message = "Existing event returned. No new run was scheduled.";
  if (retryConfirmed) message = "Retry confirmed the same event and run IDs.";
  go("events", receipt.event_id, message);
}

const DECISION_STATE_CONFLICTS = new Set(["INVALID_REVIEW_RESUME", "INVALID_APPROVAL_STATE"]);

async function decideProposal(context, approval, decision, reason, comment) {
  if (decision === "REJECT" && !reason) throw new Error(t("Enter a reason for rejecting this proposal."));
  const intent = JSON.stringify([approval.approval_id, decision, reason || null, comment || null]);
  if (!decisionKeys.has(intent)) decisionKeys.set(intent, crypto.randomUUID());
  const payload = {
    action_id: approval.action_id,
    idempotency_key: decisionKeys.get(intent),
    decision,
  };
  if (reason) payload.reason = reason;
  if (comment) payload.comment = comment;
  let result;
  try {
    result = await call("/approvals/" + encodeURIComponent(approval.approval_id) + "/decision",
      context.credentials, context.signal, { method: "POST", body: JSON.stringify(payload) });
  } catch (error) {
    if (context.signal.aborted || !DECISION_STATE_CONFLICTS.has(error.code)) throw error;
    // Another tab or reviewer moved this proposal on: reload it so the page shows the state that won.
    open(t("Already decided elsewhere. Your action was not applied; the latest state is shown.")
      + " (HTTP " + error.status + " " + error.code + ")", { error: true });
    return;
  }
  if (context.signal.aborted) return;
  uiState.forbiddenCache.delete(approval.approval_id);
  if (result.continuation_error) {
    uiState.continuationErrors.set(approval.approval_id, result.continuation_error);
    open("Decision saved. The review continuation needs attention.");
  } else {
    uiState.continuationErrors.delete(approval.approval_id);
    open(decision === "APPROVE" ? "Proposal approved." : "Proposal rejected.");
  }
}

async function replaceFeedback(context, approval, editedBody) {
  const intent = JSON.stringify(["replace", approval.approval_id, editedBody]);
  if (!decisionKeys.has(intent)) decisionKeys.set(intent, crypto.randomUUID());
  const replacement = await call("/approvals/" + encodeURIComponent(approval.approval_id) + "/replacement",
    context.credentials, context.signal, {
      method: "POST",
      body: JSON.stringify({
        original_action_id: approval.action_id,
        edited_body: editedBody,
        idempotency_key: decisionKeys.get(intent),
      }),
    });
  if (context.signal.aborted) return;
  // The paused review graph still points at the original approval: resume it onto the replacement.
  try {
    await call("/approvals/" + encodeURIComponent(approval.approval_id) + "/review/recover",
      context.credentials, context.signal, { method: "POST" });
  } catch (error) {
    if (context.signal.aborted) return;
    uiState.continuationErrors.set(replacement.approval_id, { code: error.code, message: error.message });
    go("reviews", replacement.approval_id, "Decision saved. The review continuation needs attention.");
    return;
  }
  if (!context.signal.aborted) {
    uiState.continuationErrors.delete(replacement.approval_id);
    go("reviews", replacement.approval_id, "Feedback draft replaced with new pending proposal.");
  }
}

async function recoverReview(context, approval) {
  await call("/approvals/" + encodeURIComponent(approval.approval_id) + "/review/recover",
    context.credentials, context.signal, { method: "POST" });
  if (!context.signal.aborted) {
    uiState.continuationErrors.delete(approval.approval_id);
    open("Review continuation recovered.");
  }
}

// Side-effect-free: the server evaluates the execute gate on a read-only snapshot, so no race can write.
async function probeUnapprovedExecute(context, approval) {
  const check = await call("/workspace/api/reviews/" + encodeURIComponent(approval.approval_id) + "/execution-check",
    context.credentials, context.signal);
  if (context.signal.aborted) return;
  if (check.would_write || check.code !== "APPROVAL_REQUIRED") {
    uiState.probeCache.delete(approval.approval_id);
    open(t(check.would_write ? "Already approved: executing now would write." : "This proposal is no longer pending.")
      + " " + (check.code || ""));
    return;
  }
  uiState.probeCache.set(approval.approval_id, {
    status: 200, code: check.code, precheck: true, ledger: check.ledger, at: new Date().toISOString(),
  });
  feedback(context, t("Backend blocked unapproved execution") + " · " + t("Read-only pre-check") + " " + check.code);
  show(context, uiState.viewData || await fetchView(context));
}

// Only the offline demo's Operator token is known never to be a Reviewer token, so the probe is demo-only.
function nonReviewerCredential() {
  const token = demoTokenFor("Operator");
  const reviewer = credential("Reviewer")?.token || demoTokenFor("Reviewer");
  return token && token !== reviewer ? { role: "Operator", token } : null;
}

// Probe the HTTP boundary with an Operator credential: both endpoints must answer 403 and write nothing.
async function probeForbidden(context, approval) {
  const operator = nonReviewerCredential();
  if (!operator) throw new Error(t("Only available in the offline demo."));
  const intruder = { ...operator, role: "Reviewer" };
  const attempts = [
    ["execute", "/actions/" + encodeURIComponent(approval.action_id) + "/execute"],
    ["decision", "/approvals/" + encodeURIComponent(approval.approval_id) + "/decision",
      JSON.stringify({ action_id: approval.action_id, idempotency_key: crypto.randomUUID(), decision: "APPROVE" })],
  ];
  const results = [];
  for (const [name, path, body] of attempts) {
    try {
      await call(path, intruder, context.signal, { method: "POST", body });
      results.push({ endpoint: name, status: 200, code: "UNEXPECTED_SUCCESS" });
    } catch (error) {
      if (context.signal.aborted) return;
      results.push({ endpoint: name, status: error.status, code: error.code || "ERROR" });
    }
  }
  const after = await call("/workspace/api/reviews/" + encodeURIComponent(approval.approval_id),
    context.credentials, context.signal);
  if (context.signal.aborted) return;
  const blocked = results.every((item) => item.status === 403 && item.code === "FORBIDDEN");
  uiState.forbiddenCache.set(approval.approval_id, {
    results, blocked, at: new Date().toISOString(),
    status: after.approval.status, ledger: after.ledger,
  });
  feedback(context, (blocked ? t("Cross-role write blocked") : t("Unexpected response")) + " · " +
    results.map((item) => item.endpoint + " HTTP " + item.status + " " + item.code).join(" · "), !blocked);
  show(context, after);
}

// Demo-only: the source system stores the next revision. An approved older proposal must then hit STALE_TARGET.
async function simulateResubmit(context) {
  const token = demoTokenFor("Event source");
  if (!token) throw new Error(t("Only available in the offline demo."));
  const response = await fetch("/workspace/demo/resubmit", {
    method: "POST", headers: { "X-EduFlow-Event-Token": token }, cache: "no-store", credentials: "omit",
    signal: context.signal,
  });
  const data = await response.json().catch(() => null);
  if (!response.ok) throw new ApiError(response.status, data?.error);
  if (context.signal.aborted) return;
  const resubmitted = t("Learner resubmitted") + " rev " + data.submission_revision + " · ";
  if (context.area !== "reviews") {
    open(resubmitted + t("Dispatch it to get a new grading proposal."));
    return;
  }
  uiState.resubmitCache.set(context.id, { revision: data.submission_revision, at: new Date().toISOString() });
  open(resubmitted + t("Now execute to test the lock."));
}

const BURST_SIZE = 36;

function refreshBurst(context) {
  const host = context.content.querySelector("[data-burst-panel]");
  if (host) host.replaceWith(burstPanel(uiState.burst, actions(context).burstProbe));
}

// Demo-only backpressure probe through the real /requests boundary and scheduler.
async function burstProbe(context) {
  // Request 36 is refused only when the burst starts from an idle scheduler; leftovers would shift the cut-off.
  const load = await call("/workspace/api/capacity", context.credentials, context.signal);
  if (load.active || load.queued) {
    throw new Error(t("Tasks are still in progress. Wait until the scheduler is idle to burst.")
      + " (" + t("Running") + " " + load.active + "/" + load.max_active
      + " · " + t("Queued") + " " + load.queued + "/" + load.max_queued + ")");
  }
  const before = await call("/workspace/api/ledger", context.credentials, context.signal);
  const runId = Date.now().toString(36);
  uiState.burst = { running: true, accepted: 0, rejected: [], before, after: null, at: new Date().toISOString() };
  refreshBurst(context);
  const outcomes = await Promise.all(Array.from({ length: BURST_SIZE }, (_, index) => {
    const label = String(index + 1).padStart(2, "0");
    const body = { text: "Burst probe " + label + ": what is the tuition refund rule?",
      idempotency_key: "burst-" + runId + "-" + label };
    return call("/requests", context.credentials, context.signal, { method: "POST", body: JSON.stringify(body) })
      .then((response) => ({ index: index + 1, ok: true, tasks: response.task_ids?.length || 0 }))
      .catch((error) => ({ index: index + 1, ok: false, status: error.status, code: error.code }));
  }));
  if (context.signal.aborted) return;
  const after = await call("/workspace/api/ledger", context.credentials, context.signal);
  if (context.signal.aborted) return;
  const accepted = outcomes.filter((item) => item.ok);
  uiState.burst = {
    running: false,
    accepted: accepted.length,
    acceptedTasks: accepted.reduce((sum, item) => sum + item.tasks, 0),
    rejected: outcomes.filter((item) => !item.ok),
    before, after, at: new Date().toISOString(),
  };
  refreshBurst(context);
  if (!context.monitoring) monitor(context, { rows: [{ status: "QUEUED" }] });
}

async function executeProposal(context, approval) {
  const isReplay = approval.status === "EXECUTED";
  try {
    const receipt = await call("/actions/" + encodeURIComponent(approval.action_id) + "/execute",
      context.credentials, context.signal, { method: "POST" });
    if (context.signal.aborted) return;
    uiState.probeCache.delete(approval.approval_id);
    if (isReplay) {
      const prev = uiState.replayCache.get(approval.approval_id);
      const originalReceipt = uiState.viewData?.receipt;
      const identical = !originalReceipt || JSON.stringify(originalReceipt) === JSON.stringify(receipt);
      uiState.replayCache.set(approval.approval_id, {
        count: (prev?.count || 0) + 1,
        identical,
        at: new Date().toISOString(),
      });
    }
    open(isReplay ? "Original execution receipt returned."
      : "Action applied. The execution receipt is available.");
  } catch (error) {
    if (!context.signal.aborted && error.code === "STALE_TARGET") {
      uiState.probeCache.set(approval.approval_id, {
        status: error.status || 409,
        code: "STALE_TARGET",
        message: error.message,
        at: new Date().toISOString(),
      });
      // Re-read the ledger so the refusal is shown next to live counts, not the pre-click snapshot.
      const fresh = await fetchView(context).catch(() => uiState.viewData);
      if (!context.signal.aborted && fresh) show(context, fresh);
    }
    throw error;
  }
}

const taskActive = (state) => state === "QUEUED" || state === "RUNNING";

async function readRequestTask(context, id, turn, slotEl) {
  const path = "/tasks/" + encodeURIComponent(id);
  const entry = turn.tasks.find((item) => item.id === id);
  const deadline = Date.now() + 90_000;
  try {
    while (!context.signal.aborted && Date.now() < deadline) {
      const task = await call(path, context.credentials, context.signal);
      if (context.signal.aborted) return;
      if (entry) {
        entry.status = task.status;
        entry.task = task;
      }
      if (!taskActive(task.status)) {
        if (slotEl) {
          slotEl.replaceChildren(el("a", { href: href("work", id) }, t("Open detail")), runOutcome(task) || el("p", {}, task.status));
        }
        return;
      }
      if (slotEl) {
        slotEl.replaceChildren(el("a", { href: href("work", id) }, t("Open detail")), el("p", {}, t(task.status === "QUEUED" ? "Queued" : "Running")));
      }
      await new Promise((resolve) => window.setTimeout(resolve, 650));
    }
    if (!context.signal.aborted && slotEl) slotEl.append(el("p", {}, t("Open the run to continue tracking.")));
  } catch (error) {
    if (!context.signal.aborted && slotEl) {
      slotEl.replaceChildren(el("a", { href: href("work", id) }, t("Open detail")), el("p", { class: "notice error" }, error.message));
    }
  }
}

async function submitRequest(context, body, output) {
  const fingerprint = JSON.stringify(body);
  if (context.pendingRequest?.fingerprint !== fingerprint) {
    context.pendingRequest = { fingerprint, key: crypto.randomUUID() };
  }
  const request = { ...body, idempotency_key: context.pendingRequest.key };
  const turn = {
    id: "turn-" + Date.now() + "-" + (uiState.workTurns.length + 1),
    text: body.text,
    structured: Boolean(body.lesson_request),
    router: null,
    tasks: [],
    error: null,
  };
  output.replaceChildren(el("p", { class: "muted" }, t("Routing request…")));
  let response;
  try {
    response = await call("/requests", context.credentials, context.signal,
      { method: "POST", body: JSON.stringify(request) });
  } catch (error) {
    if (!context.signal.aborted) output.replaceChildren(el("p", { class: "notice error" }, error.message));
    return;
  }
  if (context.signal.aborted) return;
  context.pendingRequest = undefined;
  turn.router = response;
  uiState.workTurns.push(turn);
  uiState.selectedInspectItem = { kind: "turn", turn };
  context.content.querySelector("[data-work-turns]")?.replaceWith(turnFeed(actions(context)));

  if (response.disposition === "CLARIFICATION") {
    if (uiState.viewData) show(context, uiState.viewData);
    output.replaceChildren();
    return;
  }
  turn.tasks = response.task_ids.map((id) => ({ id, status: "QUEUED", task: null }));
  const slots = response.task_ids.map(() => el("div", { class: "request-task" }));
  output.replaceChildren(...slots);
  await Promise.all(response.task_ids.map((id, index) => readRequestTask(context, id, turn, slots[index])));
  if (context.signal.aborted) return;
  output.replaceChildren();
  try {
    const data = await fetchView(context);
    if (context.signal.aborted) return;
    show(context, data);
    if (!context.monitoring) monitor(context, data);
  } catch (error) {
    if (!context.signal.aborted) feedback(context, error.message, true);
  }
}

function updateCapacityDom(snapshot) {
  uiState.capacity = snapshot;
  if (!capacity) return;
  if (!credential("Operator")) {
    capacity.hidden = true;
    capacity.replaceChildren?.();
    return;
  }
  capacity.hidden = false;
  if (!capacity.querySelector?.("[data-cap-host]") && typeof renderCapacitySkeleton === "function") {
    capacity.replaceChildren(renderCapacitySkeleton({ compact: true }));
  }
  if (typeof patchCapacitySkeleton === "function") {
    patchCapacitySkeleton(capacity, snapshot);
  }
  for (const host of document.querySelectorAll?.("[data-cap-host]") || []) {
    if (host !== capacity && !capacity.contains?.(host)) {
      patchCapacitySkeleton?.(host, snapshot);
    }
  }
}

// Each start begins a new polling chain. A poll still in flight from an older chain (a page switch aborted
// its signal, or a visibility change restarted polling) must not schedule another round.
let capacityGeneration = 0;

function stopCapacityPolling() {
  capacityGeneration += 1;
  if (uiState.capacityTimer !== null) {
    window.clearTimeout?.(uiState.capacityTimer);
    uiState.capacityTimer = null;
  }
}

async function pollCapacityOnce(generation, signal) {
  const opCred = credential("Operator");
  if (!opCred || document.hidden) {
    if (!opCred) {
      uiState.capacity = null;
      if (capacity) capacity.hidden = true;
    }
    return;
  }
  try {
    const snapshot = await call("/workspace/api/capacity", opCred, signal);
    if (!signal.aborted) updateCapacityDom(snapshot);
  } catch (error) {
    if (error.status === 401 || error.status === 403) {
      sessionStorage.removeItem(storagePrefix + roleKeys.Operator);
      uiState.capacity = null;
      if (capacity) capacity.hidden = true;
      renderRoleBar();
      return;
    }
    if (!signal.aborted) updateCapacityDom(null);
  }
  if (generation !== capacityGeneration || signal.aborted) return;
  if (!document.hidden && credential("Operator")) {
    uiState.capacityTimer = window.setTimeout?.(() => pollCapacityOnce(generation, signal), 850) ?? null;
  }
}

function startCapacityPolling() {
  stopCapacityPolling();
  if (!credential("Operator")) {
    if (capacity) capacity.hidden = true;
    return;
  }
  if (!document.hidden) pollCapacityOnce(capacityGeneration, controller.signal);
}

function buildInspectorModel(context, data) {
  if (!context || context.area === "guide" || !data) {
    return { empty: true, capacity: uiState.capacity };
  }
  const opSigned = Boolean(credential("Operator"));
  if (context.area === "work" && context.id && data.task) {
    const task = data.task;
    const reviews = data.reviews || [];
    const anyApproved = reviews.some((r) => r.status === "APPROVED");
    const anyExecuted = reviews.some((r) => r.status === "EXECUTED");
    const anyPending = reviews.some((r) => r.status === "PENDING_APPROVAL");
    const stages = {
      intake: "done",
      auth: "done",
      scheduler: task.status === "QUEUED" ? "active" : "done",
      worker: task.status === "RUNNING" ? "active" : (task.status === "FAILED" || task.status === "TIMED_OUT") ? "blocked" : "done",
      gate: anyExecuted || anyApproved ? "done" : anyPending ? "active" : "idle",
      ledger: anyExecuted ? "done" : anyApproved ? "active" : "idle",
    };
    const timeline = typeof buildRunTrajectory === "function"
      ? buildRunTrajectory(task, reviews, data.worker_events)
      : (task.audit_events || []).map((ev) => ({
        key: "audit-" + ev.audit_id,
        kind: "action",
        isTransition: true,
        title: (ev.from_status ? ev.from_status + " → " : "") + ev.to_status,
        summary: [ev.model_tag, ev.stop_reason, ev.error_code].filter(Boolean).join(" · "),
        time: ev.occurred_at,
        raw: ev,
      }));
    const diffs = [
      {
        title: t("Worker slot occupancy"),
        before: t("1 active"),
        after: task.status === "RUNNING" ? t("1 active") : t("0 active (released)"),
      },
      data.ledger && ledgerDiff(data.ledger),
    ].filter(Boolean);
    return {
      task,
      stages,
      timeline,
      diffs,
      capacity: uiState.capacity,
      needOperatorForCapacity: !opSigned,
      infoRows: [
        [t("Run ID"), typeof copyChip === "function" ? copyChip(task.task_id, "task_id") : task.task_id],
        [t("Correlation ID"), typeof copyChip === "function" ? copyChip(task.correlation_id, "correlation_id") : task.correlation_id],
        [t("Source"), typeof copyChip === "function" ? copyChip(task.origin_id, "origin_id") : task.origin_id],
      ],
      raw: data,
    };
  }
  if (context.area === "reviews" && context.id && data.approval) {
    const approval = data.approval;
    const status = approval.status;
    const upstreamTask = uiState.crossRoleRuns.get(approval.proposal.origin_id)?.task || null;
    const stages = {
      intake: "done",
      auth: "done",
      scheduler: "done",
      worker: "done",
      gate: status === "PENDING_APPROVAL" ? "active" : status === "REJECTED" ? "blocked" : "done",
      ledger: status === "EXECUTED" ? "done" : status === "APPROVED" ? "active" : "idle",
    };
    const probe = uiState.probeCache.get(approval.approval_id);
    const replay = uiState.replayCache.get(approval.approval_id);
    const forbidden = uiState.forbiddenCache.get(approval.approval_id);
    const timeline = [
      { key: "rev-accepted", kind: "intake", isTransition: true, title: "PROPOSAL_ACCEPTED", summary: approval.proposal.action_type, time: approval.created_at, raw: approval.proposal },
      probe && {
        key: "rev-probe",
        kind: "interception",
        title: probe.precheck ? t("Read-only pre-check") + " · " + probe.code : "HTTP " + probe.status + " " + probe.code,
        summary: t("Rows for this action") + " " + (probe.ledger ? probe.ledger.action_receipts + probe.ledger.action_deliveries : "—")
          + (probe.message ? " — " + probe.message : ""),
        time: probe.at,
        raw: probe,
      },
      data.decision && {
        key: "rev-decision",
        kind: data.decision.decision === "APPROVE" ? "observation" : "interception",
        isTransition: true,
        title: data.decision.decision,
        summary: data.decision.reviewer_id + (data.decision.reason ? " · " + data.decision.reason : ""),
        time: data.decision.decided_at,
        raw: data.decision,
      },
      data.receipt && {
        key: "rev-receipt",
        kind: "observation",
        isTransition: true,
        title: "EXECUTED",
        summary: data.receipt.effect.action_type,
        time: data.receipt.executed_at,
        raw: data.receipt,
      },
      forbidden && {
        key: "rev-forbidden",
        kind: "interception",
        title: forbidden.results.map((item) => "HTTP " + item.status + " " + item.code).join(" · "),
        summary: t("Operator credential") + " → execute / decision · " + t("Receipts for this action") + " " +
          (forbidden.ledger?.action_receipts ?? "—"),
        time: forbidden.at,
        raw: forbidden,
      },
      replay && {
        key: "rev-replay",
        kind: "observation",
        title: "REPLAY_VERIFIED ×" + replay.count,
        summary: t("Identical receipt returned · 0 duplicate writes"),
        time: replay.at,
        raw: replay,
      },
    ].filter(Boolean);
    const diffs = [
      {
        title: t("Worker slot occupancy"),
        before: t("1 active"),
        after: t("0 active (released)"),
      },
      {
        title: t("Approval state"),
        before: "PENDING_APPROVAL",
        after: status,
      },
      data.ledger && ledgerDiff(data.ledger),
    ].filter(Boolean);
    return {
      proposal: approval.proposal,
      task: upstreamTask,
      crossRoleLock: !upstreamTask && !opSigned ? { role: "Operator" } : null,
      stages,
      timeline,
      diffs,
      capacity: uiState.capacity,
      needOperatorForCapacity: !opSigned,
      infoRows: [
        [t("Approval ID"), typeof copyChip === "function" ? copyChip(approval.approval_id) : approval.approval_id],
        [t("Action ID"), typeof copyChip === "function" ? copyChip(approval.action_id) : approval.action_id],
        [t("Correlation ID"), typeof copyChip === "function" ? copyChip(approval.correlation_id) : approval.correlation_id],
        [t("Run ID"), typeof copyChip === "function" ? copyChip(approval.proposal.origin_id) : approval.proposal.origin_id],
      ],
      raw: data,
    };
  }
  if (context.area === "events" && context.id && data.receipt) {
    const rec = data.receipt;
    const suppressed = data.dispatch_status === "SUPERSEDED" || data.dispatch_status === "NO_DISPATCH";
    const stages = {
      intake: "done",
      auth: "done",
      scheduler: suppressed ? "blocked" : data.task_status ? "done" : "active",
      worker: data.task_status === "SUCCEEDED" ? "done" : data.task_status === "RUNNING" ? "active" : suppressed ? "idle" : "idle",
      gate: data.approval_ids?.length ? "active" : "idle",
      ledger: "idle",
    };
    const timeline = typeof buildEventTrajectory === "function"
      ? buildEventTrajectory(data)
      : (data.audit_events || []).map((kind, idx) => ({
        key: "ev-" + idx,
        kind: suppressed ? "interception" : "observation",
        title: kind,
        summary: data.claim_kind || "",
        time: rec.received_at,
        raw: data,
      }));
    return {
      stages,
      timeline,
      capacity: uiState.capacity,
      needOperatorForCapacity: !opSigned,
      infoRows: [
        [t("Event ID"), typeof copyChip === "function" ? copyChip(rec.event_id) : rec.event_id],
        [t("Correlation ID"), typeof copyChip === "function" ? copyChip(rec.correlation_id) : rec.correlation_id],
        rec.task_id && [t("Run ID"), typeof copyChip === "function" ? copyChip(rec.task_id) : rec.task_id],
      ].filter(Boolean),
      raw: data,
    };
  }
  // List view summary (supports click-to-inspect selected turn/run/event)
  if (uiState.selectedInspectItem?.kind === "turn") {
    const turn = uiState.selectedInspectItem.turn;
    const isClarify = turn.router?.disposition === "CLARIFICATION";
    const firstTask = turn.tasks?.[0]?.task || null;
    const timeline = [
      { key: "turn-req", kind: "intake", title: t("You"), summary: turn.text, raw: { text: turn.text } },
      turn.router && {
        key: "turn-route",
        kind: isClarify ? "interception" : "gate",
        title: t("NL Router decision") + " · " + turn.router.disposition,
        summary: turn.router.reason + (turn.router.clarification ? "\n" + turn.router.clarification : ""),
        meta: { Replayed: String(Boolean(turn.router.replayed)) },
        raw: turn.router,
      },
      ...(firstTask && typeof buildRunTrajectory === "function" ? buildRunTrajectory(firstTask, []) : []),
    ].filter(Boolean);
    return {
      task: firstTask,
      stages: {
        intake: "done",
        auth: "done",
        scheduler: isClarify ? "blocked" : firstTask ? "done" : "active",
        worker: firstTask?.status === "SUCCEEDED" ? "done" : isClarify ? "idle" : "active",
        gate: "idle",
        ledger: "idle",
      },
      timeline,
      capacity: uiState.capacity,
      needOperatorForCapacity: !opSigned,
      infoRows: turn.router ? [
        [t("Correlation ID"), typeof copyChip === "function" ? copyChip(turn.router.correlation_id) : turn.router.correlation_id],
        [t("Replay key"), typeof copyChip === "function" ? copyChip(turn.router.idempotency_key) : turn.router.idempotency_key],
      ] : [],
      raw: turn,
    };
  }
  const listRows = Array.isArray(data) ? data : data.rows || [];
  return {
    stages: { intake: "done", auth: "done", scheduler: "idle", worker: "idle", gate: "idle", ledger: "idle" },
    timeline: listRows.slice(0, 6).map((row, idx) => ({
      key: "row-" + idx,
      kind: (row.status === "FAILED" || row.status === "REJECTED" || row.disposition === "SUPERSEDED") ? "interception"
        : row.status === "PENDING_APPROVAL" ? "gate" : "observation",
      title: row.status || row.disposition || "ITEM",
      summary: row.task_id || row.approval_id || row.event_id || "",
      time: row.created_at || row.received_at,
      raw: row,
    })),
    capacity: uiState.capacity,
    needOperatorForCapacity: !opSigned,
    raw: uiState.selectedInspectItem?.raw ?? data,
  };
}

function renderInspectorTabsBar() {
  if (!inspectorTabs) return;
  const defs = [
    ["events", "Trajectory"],
    ["state", "State & Ledger"],
    ["trace", "Trace & Budget"],
    ["json", "Raw JSON"],
  ];
  inspectorTabs.replaceChildren(...defs.map(([id, label]) => {
    const btn = el("button", {
      type: "button",
      role: "tab",
      class: "inspector-tab",
      "aria-selected": uiState.inspectorTab === id ? "true" : "false",
    }, t(label));
    btn.addEventListener("click", () => {
      uiState.inspectorTab = id;
      syncInspector(uiState.lastRoute, uiState.lastData);
    });
    return btn;
  }));
}

function syncInspector(context, data) {
  uiState.lastRoute = context;
  uiState.lastData = data;
  if (!inspectorEl || !inspectorBody || typeof renderInspector !== "function") return;
  applyInspectorVisibility(context?.area || "guide");
  if (!isInspectorOpen(context?.area || "guide")) return;
  renderInspectorTabsBar();
  const model = buildInspectorModel(context, data);
  inspectorBody.replaceChildren(renderInspector(model, {
    activeTab: uiState.inspectorTab,
    filter: uiState.inspectorFilter,
    selectedStepKey: uiState.selectedStepKey,
    selectedStepRaw: uiState.selectedStepRaw,
    onFilterChange: (next) => {
      uiState.inspectorFilter = next;
      syncInspector(uiState.lastRoute, uiState.lastData);
    },
    onSelectStep: (step, jumpToJson) => {
      uiState.selectedStepKey = step.key;
      uiState.selectedStepRaw = step.raw;
      if (jumpToJson) uiState.inspectorTab = "json";
      syncInspector(uiState.lastRoute, uiState.lastData);
    },
    onClearStepRaw: () => {
      uiState.selectedStepRaw = null;
      syncInspector(uiState.lastRoute, uiState.lastData);
    },
    onSelectTab: (tab) => {
      uiState.inspectorTab = tab;
      syncInspector(uiState.lastRoute, uiState.lastData);
    },
    onOpenRolePopover: (role) => {
      uiState.openRolePopover = role;
      renderPopover();
      renderRoleBar();
    },
  }));
}

async function maybeLoadCrossRoleRun(context, data) {
  if (context.area !== "reviews" || !context.id || !data?.approval) return;
  const taskId = data.approval.proposal.origin_id;
  const opCred = credential("Operator");
  if (!opCred || uiState.crossRoleRuns.has(taskId)) return;
  try {
    const runData = await call("/workspace/api/runs/" + encodeURIComponent(taskId), opCred, context.signal);
    if (!context.signal.aborted) {
      uiState.crossRoleRuns.set(taskId, runData);
      syncInspector(context, data);
    }
  } catch {
    // Do not disturb review view if cross-role fetch fails
  }
}

function actions(context) {
  const reviewIdx = context.area === "reviews" && context.id ? uiState.reviewOrder.indexOf(context.id) : -1;
  const adjacentReviews = reviewIdx >= 0 ? {
    prevId: reviewIdx > 0 ? uiState.reviewOrder[reviewIdx - 1] : null,
    nextId: reviewIdx < uiState.reviewOrder.length - 1 ? uiState.reviewOrder[reviewIdx + 1] : null,
  } : null;
  return {
    refresh: () => open(),
    demo,
    reviewFilter: uiState.reviewFilter,
    onFilterChange: (next) => {
      uiState.reviewFilter = next;
      if (uiState.viewData) show(context, uiState.viewData);
    },
    adjacentReviews,
    probeResult: context.id ? uiState.probeCache.get(context.id) : null,
    staleBlocked: context.id && uiState.probeCache.get(context.id)?.code === "STALE_TARGET",
    replayInfo: context.id ? uiState.replayCache.get(context.id) : null,
    continuationError: context.id ? uiState.continuationErrors.get(context.id) : null,
    workTurns: uiState.workTurns,
    dispatchedMap: uiState.dispatchedEvents,
    selectedInspectId: uiState.selectedInspectItem?.id || null,
    onInspectTurn: (turn) => {
      uiState.selectedInspectItem = { kind: "turn", id: turn.id, turn };
      uiState.selectedStepRaw = null;
      syncInspector(context, uiState.lastData);
    },
    onInspectRun: async (row) => {
      uiState.selectedInspectItem = { kind: "run", id: row.task_id, raw: row };
      uiState.selectedStepRaw = null;
      syncInspector(context, uiState.lastData);
      try {
        const detail = await call("/workspace/api/runs/" + encodeURIComponent(row.task_id), context.credentials, context.signal);
        if (!context.signal.aborted) syncInspector({ ...context, id: row.task_id }, detail);
      } catch { /* ignore */ }
    },
    onInspectEvent: async (row) => {
      uiState.selectedInspectItem = { kind: "event", id: row.event_id, raw: row };
      uiState.selectedStepRaw = null;
      syncInspector(context, uiState.lastData);
      try {
        const detail = await call("/triggers/events/" + encodeURIComponent(row.event_id), context.credentials, context.signal);
        if (!context.signal.aborted) syncInspector({ ...context, id: row.event_id }, detail);
      } catch { /* ignore */ }
    },
    onSelectInspectorStep: (step, jumpToJson) => {
      uiState.selectedStepKey = step.key;
      uiState.selectedStepRaw = step.raw;
      if (jumpToJson) uiState.inspectorTab = "json";
      syncInspector(context, uiState.lastData);
    },
    retry: (control) => perform(context, control, async () => {
      const progress = track();
      if (progress?.eventId === context.id && progress.original) {
        await submitEvent(context, JSON.stringify(progress.original), progress.eventId);
      }
    }),
    canRetry: demo && context.area === "events" && track()?.eventId === context.id && Boolean(track()?.original),
    submitEvent: (control, text) => perform(context, control, () => submitEvent(context, text)),
    submitRequest: (control, body, output) => perform(context, control, () => submitRequest(context, body, output)),
    decide: (control, approval, decision, reason, comment) => perform(context, control,
      () => decideProposal(context, approval, decision, reason, comment)),
    replaceFeedback: (control, approval, editedBody) => perform(context, control,
      () => replaceFeedback(context, approval, editedBody)),
    recoverReview: (control, approval) => perform(context, control,
      () => recoverReview(context, approval)),
    probeUnapprovedExecute: (control, approval) => perform(context, control,
      () => probeUnapprovedExecute(context, approval)),
    execute: (control, approval) => perform(context, control, () => executeProposal(context, approval)),
    forbiddenProbe: context.id ? uiState.forbiddenCache.get(context.id) : null,
    probeForbidden: demo ? (control, approval) => perform(context, control, () => probeForbidden(context, approval)) : null,
    resubmitted: context.id ? uiState.resubmitCache.get(context.id) : null,
    simulateResubmit: demo ? (control) => perform(context, control, () => simulateResubmit(context)) : null,
    burst: uiState.burst,
    burstProbe: demo ? (control) => perform(context, control, () => burstProbe(context)) : null,
  };
}

function inProgress(context, data) {
  if (context.area === "work") {
    return context.id ? taskActive(data.task.status) : data.rows.some((row) => taskActive(row.status));
  }
  if (context.area === "events" && context.id) {
    const waitingDraft = data.task_status === "SUCCEEDED" && data.risk_case?.qualifies && !data.approval_ids.length;
    return taskActive(data.task_status) || ["UNSTARTED", "CLAIMED"].includes(data.dispatch_status) || waitingDraft;
  }
  return false;
}

function show(context, data) {
  updateTrack(context, data);
  if (context.area === "reviews" && !context.id && Array.isArray(data)) {
    uiState.reviewOrder = data.map((row) => row.approval_id);
  }
  const screen = areas[context.area];
  const build = context.id ? screen.detail : screen.list;
  uiState.viewData = data;
  const handlers = actions(context);
  const list = context.area === "work" && !context.id && context.content.querySelector("[data-work-runs]");
  if (list) {
    list.replaceWith(build(data, handlers, { runsOnly: true }));
    context.content.querySelector("[data-work-turns]")?.replaceWith(turnFeed(handlers));
  } else {
    context.content.replaceChildren(build(data, handlers));
  }
  syncInspector(context, data);
  maybeLoadCrossRoleRun(context, data);
}

function monitor(context, previous, remaining = 75) {
  if (!remaining || !inProgress(context, previous)) {
    context.monitoring = false;
    return;
  }
  context.monitoring = true;
  window.setTimeout(async () => {
    if (context.signal.aborted) return;
    try {
      const data = await fetchView(context);
      if (context.signal.aborted) return;
      if (JSON.stringify(previous) !== JSON.stringify(data)) show(context, data);
      monitor(context, data, remaining - 1);
    } catch (error) {
      context.monitoring = false;
      if (!context.signal.aborted) feedback(context, error.message, true);
    }
  }, 1200);
}

async function open(message, { error = false } = {}) {
  controller?.abort();
  controller = new AbortController();
  uiState.selectedStepKey = null;
  uiState.selectedStepRaw = null;
  uiState.selectedInspectItem = null;
  uiState.viewData = null;
  const route = currentRoute();
  const context = {
    ...route, credentials: credential(roles[route.area]), signal: controller.signal, busy: false,
    notice: el("p", { role: "status", hidden: "" }),
    content: el("div", { class: "detail" }),
  };
  renderShell(route.area);
  startCapacityPolling();
  language.disabled = false;
  view.replaceChildren(context.notice, context.content);
  if (message) feedback(context, message, error);
  if (route.area === "guide") {
    const roleSignedMap = Object.fromEntries(Object.keys(roleKeys).map((r) => [r, Boolean(credential(r))]));
    context.content.replaceChildren(guide(demo, { trackData: track(), roleSignedMap }));
    syncInspector(context, null);
    return;
  }
  if (!context.credentials) {
    context.content.replaceChildren(signIn(roles[route.area], (control, token) => connect(context, control, token),
      demoTokenFor(roles[route.area])));
    syncInspector(context, null);
    return;
  }
  context.content.replaceChildren(el("p", { class: "muted", role: "status" }, t("Loading…")));
  // Never leave the previous page's evidence in the inspector while a new view loads or fails (e.g. 404).
  syncInspector(context, null);
  try {
    const data = await fetchView(context);
    if (context.signal.aborted) return;
    show(context, data);
    if (route.area === "events" && route.scenario === "risk") {
      // Assignment cards render first; put the risk panel at the top so the entry lands on what it promised.
      const risk = context.content.querySelector("#risk-simulation");
      risk?.focus({ preventScroll: true });
      risk?.scrollIntoView({ block: "start" });
    }
    monitor(context, data);
  } catch (error) {
    if (context.signal.aborted) return;
    if (error.status === 401 || error.status === 403) {
      sessionStorage.removeItem(storagePrefix + roleKeys[context.credentials.role]);
      open(error.message);
    } else if (error.status === 404) {
      context.content.replaceChildren(el("div", { class: "callout warn", role: "alert" },
        el("strong", {}, error.message),
        demo && el("p", {}, t("Each demo launch starts a fresh database, so earlier links no longer work.")),
        el("a", { class: "button secondary sm", href: href(route.area, null) }, t("Back to list"))));
    } else {
      context.content.replaceChildren(el("p", { role: "alert" }, error.message));
    }
  }
}

language.addEventListener("click", () => {
  toggleLanguage();
  open();
});
signOut.addEventListener("click", () => {
  const role = roles[currentRoute().area];
  const key = roleKeys[role];
  if (key) sessionStorage.removeItem(storagePrefix + key);
  if (role === "Operator") {
    uiState.capacity = null;
    uiState.crossRoleRuns.clear();
  }
  open();
});
inspectorToggle?.addEventListener("click", () => {
  const area = currentRoute().area;
  uiState.inspectorPref = !isInspectorOpen(area);
  syncInspector(uiState.lastRoute || { area }, uiState.lastData);
});
inspectorClose?.addEventListener("click", () => {
  uiState.inspectorPref = false;
  applyInspectorVisibility(currentRoute().area);
});
inspectorWidth?.addEventListener("click", () => {
  uiState.inspectorWide = !uiState.inspectorWide;
  applyInspectorVisibility(currentRoute().area);
});
document.addEventListener?.("visibilitychange", () => {
  if (document.hidden) stopCapacityPolling();
  else startCapacityPolling();
});
document.addEventListener?.("click", (event) => {
  if (!uiState.openRolePopover) return;
  if (rolePopoverEl?.contains?.(event.target) || roleStatus?.contains?.(event.target)) return;
  uiState.openRolePopover = null;
  renderPopover();
  renderRoleBar();
});
window.addEventListener("hashchange", () => {
  const message = nextNotice;
  nextNotice = undefined;
  open(message);
});
open();
