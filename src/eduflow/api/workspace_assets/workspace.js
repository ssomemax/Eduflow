import {
  el, href, roles, guide, signIn, workList, runDetail, reviewList, reviewDetail, eventList, eventDetail,
} from "./views.js";
import { t, toggleLanguage } from "./i18n.js";

const areas = {
  work: { path: "/workspace/api/runs", list: workList, detail: runDetail },
  reviews: { path: "/workspace/api/reviews", list: reviewList, detail: reviewDetail },
  events: { path: "/workspace/api/events", list: eventList, detail: eventDetail },
};
const view = document.querySelector("#view");
const title = document.querySelector("#page-title");
const sessionLabel = document.querySelector("#session-label");
const signOut = document.querySelector("#sign-out");
const navigation = document.querySelectorAll("[data-area]");
const language = document.querySelector("#language");
const brandSubtitle = document.querySelector("#brand-subtitle");
const navigationLabels = { guide: "Overview", work: "Work", reviews: "Reviews", events: "Events" };
const decisionKeys = new Map();
let session;
let controller;
let nextNotice;

class ApiError extends Error {
  constructor(status, detail) {
    const message = {
      STALE_TARGET: "The reviewed target changed. A fresh proposal is required.",
      FORBIDDEN: "This role token was rejected.",
    }[detail?.code] || detail?.message || "EduFlow could not complete the request (" + status + ").";
    super(t(message));
    this.status = status;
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
  const [name, encoded] = location.hash.replace(/^#\//, "").split("/");
  const area = Object.hasOwn(areas, name) ? name : "guide";
  try {
    return { area, id: encoded ? decodeURIComponent(encoded) : null };
  } catch {
    return { area, id: null };
  }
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
  const role = roles[area];
  sessionLabel.textContent = role && session?.role === role ? t(role) : "";
  signOut.hidden = !session;
  for (const link of navigation) {
    link.textContent = t(navigationLabels[link.dataset.area]);
    if (link.dataset.area === area) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
}

function feedback(context, message, error = false) {
  context.notice.textContent = t(message);
  context.notice.className = error ? "notice error" : "notice";
  context.notice.hidden = false;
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
    language.disabled = false;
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
    decisionKeys.clear();
    session = candidate;
    open();
  });
}

async function fetchView(context) {
  const { area, id, credentials, signal } = context;
  if (area === "events" && !id) {
    const [rows, examples] = await Promise.all([
      call(areas.events.path, credentials, signal),
      call("/workspace/api/examples", credentials, signal),
    ]);
    return { rows, examples };
  }
  const base = area === "events" && id ? "/triggers/events" : areas[area].path;
  return call(base + (id ? "/" + encodeURIComponent(id) : ""), credentials, signal);
}

async function submitAssignment(context, text) {
  let body;
  try {
    body = JSON.parse(text);
  } catch {
    throw new Error(t("Enter a valid JSON assignment event."));
  }
  const { receipt, dispatch_scheduled } = await call("/triggers/assignment-submissions", context.credentials,
    context.signal, { method: "POST", body: JSON.stringify(body) });
  if (context.signal.aborted) return;
  let message = "Assignment event accepted.";
  if (receipt.disposition === "SUPERSEDED") message = "Superseded event saved to history.";
  else if (!dispatch_scheduled) message = "Existing event returned. No new run was scheduled.";
  go("events", receipt.event_id, message);
}

async function decideProposal(context, approval, decision, reason) {
  if (decision === "REJECT" && !reason) throw new Error(t("Enter a reason for rejecting this proposal."));
  const intent = JSON.stringify([approval.approval_id, decision, reason]);
  if (!decisionKeys.has(intent)) decisionKeys.set(intent, crypto.randomUUID());
  const result = await call("/approvals/" + encodeURIComponent(approval.approval_id) + "/decision",
    context.credentials, context.signal, { method: "POST", body: JSON.stringify({
      action_id: approval.action_id, idempotency_key: decisionKeys.get(intent), decision, reason,
    }) });
  if (context.signal.aborted) return;
  if (result.continuation_error) open("Decision saved. The review continuation needs attention.");
  else open(decision === "APPROVE" ? "Proposal approved." : "Proposal rejected.");
}

async function executeProposal(context, approval) {
  await call("/actions/" + encodeURIComponent(approval.action_id) + "/execute",
    context.credentials, context.signal, { method: "POST" });
  if (!context.signal.aborted) {
    open(approval.status === "EXECUTED" ? "Original execution receipt returned."
      : "Action applied. The execution receipt is available.");
  }
}

function actions(context) {
  return {
    refresh: () => open(),
    submitEvent: (control, text) => perform(context, control, () => submitAssignment(context, text)),
    decide: (control, approval, decision, reason) => perform(context, control,
      () => decideProposal(context, approval, decision, reason)),
    execute: (control, approval) => perform(context, control, () => executeProposal(context, approval)),
  };
}

function inProgress(context, data) {
  const active = (state) => state === "QUEUED" || state === "RUNNING";
  if (context.area === "work") return context.id ? active(data.task.status) : data.some((row) => active(row.status));
  if (context.area === "events" && context.id) return active(data.task_status) || data.dispatch_status === "CLAIMED";
  return false;
}

function show(context, data) {
  const screen = areas[context.area];
  const build = context.id ? screen.detail : screen.list;
  context.content.replaceChildren(build(data, actions(context)));
}

function monitor(context, previous) {
  if (!inProgress(context, previous)) return;
  window.setTimeout(async () => {
    if (context.signal.aborted) return;
    try {
      const data = await fetchView(context);
      if (context.signal.aborted) return;
      if (JSON.stringify(previous) !== JSON.stringify(data)) show(context, data);
      monitor(context, data);
    } catch (error) {
      if (!context.signal.aborted) feedback(context, error.message, true);
    }
  }, 1200);
}

async function open(message) {
  controller?.abort();
  controller = new AbortController();
  const route = currentRoute();
  const context = {
    ...route, credentials: session, signal: controller.signal, busy: false,
    notice: el("p", { role: "status", hidden: "" }),
    content: el("div", { class: "detail" }),
  };
  renderShell(route.area);
  view.replaceChildren(context.notice, context.content);
  if (message) feedback(context, message);
  if (route.area === "guide") {
    context.content.replaceChildren(guide());
    return;
  }
  if (session?.role !== roles[route.area]) {
    context.content.replaceChildren(signIn(roles[route.area], (control, token) => connect(context, control, token)));
    return;
  }
  context.content.replaceChildren(el("p", { class: "muted", role: "status" }, t("Loading…")));
  try {
    const data = await fetchView(context);
    if (context.signal.aborted) return;
    show(context, data);
    monitor(context, data);
  } catch (error) {
    if (context.signal.aborted) return;
    if (error.status === 403) {
      session = undefined;
      decisionKeys.clear();
      open(error.message);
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
  session = undefined;
  decisionKeys.clear();
  open();
});
window.addEventListener("hashchange", () => {
  const message = nextNotice;
  nextNotice = undefined;
  open(message);
});
open();
