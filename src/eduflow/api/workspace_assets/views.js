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

export function el(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
  node.append(...children.filter((child) => child != null && child !== false));
  return node;
}

export function href(area, id) {
  return "#/" + area + (id ? "/" + encodeURIComponent(id) : "");
}

function link(area, id, label) {
  return el("a", { href: href(area, id) }, label);
}

function formatTime(value) {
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

export function signIn(role, connect) {
  const token = el("input", { id: "token", type: "password", required: "", autocomplete: "off",
    spellcheck: "false", maxlength: "4096" });
  const submit = submitButton(t("Sign in"));
  const form = el("form", { class: "stacked" }, el("label", { for: "token" }, t(role) + " · " + t("Credential")), token, submit);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    connect(submit, token.value);
  });
  return el("section", { class: "panel sign-in" },
    el("h2", {}, t(role) + " · " + t("Sign in")),
    el("p", {}, t("Enter the token for this role.")), form);
}

export function workList(rows, { refresh }) {
  return table(t("Recent runs"), [t("Worker"), t("Source"), t("Status"), t("Created")], rows.map((row) => [
    link("work", row.task_id, t(workerNames[row.worker_type])),
    el("span", { class: "identifier" }, row.origin_id),
    badge(row.status), formatTime(row.created_at),
  ]), t("No runs yet. Submit an assignment event to start grading."), refresh);
}

function runRecord(task) {
  const source = task.origin_type === "TRIGGER" ? link("events", task.origin_id, task.origin_id) : task.origin_id;
  return panel(t("Run record"), properties([
    [t("Run ID"), task.task_id], [t("Source"), source], [t("Created"), formatTime(task.created_at)],
    [t("Submission"), task.result?.submission_id], [t("Revision"), task.result?.submission_revision],
  ]));
}

function runOutcome(task) {
  if (task.error_message) return panel(t("Run outcome"), el("p", {}, task.error_message), el("code", {}, task.error_code));
  const result = task.result?.output?.result;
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

export function runDetail({ task, reviews }, { refresh }) {
  return el("div", { class: "detail" }, ...detailHead("work", t(workerNames[task.worker_type]), task.status, refresh),
    runRecord(task), runOutcome(task), runReviews(reviews),
    panel(t("Run history"), el("ol", { class: "record-list" }, ...task.audit_events.map((event) =>
      el("li", {}, badge(event.to_status), el("time", { datetime: event.occurred_at }, formatTime(event.occurred_at)))))));
}

export function reviewList(rows, { refresh }) {
  return table(t("Review inbox"), [t("Proposal"), t("Course"), t("Learner"), t("Status")], rows.map((row) => [
    link("reviews", row.approval_id, t(actionNames[row.action_type])),
    row.course_name || row.course_id, row.learner_name || row.student_id, badge(row.status),
  ]), t("There are no proposals to review."), refresh);
}

function gradingEvidence(input, result) {
  const assessments = new Map((result?.rubric_assessments || []).map((item) => [item.criterion_id, item]));
  return el("div", { class: "detail-grid" },
    panel(t("Submission evidence"), ...Object.entries(input.submission_evidence).map(([reference, content]) =>
      el("div", { class: "evidence-item" }, el("code", {}, reference), el("pre", {}, content)))),
    panel(t("Rubric"), ...input.rubric.criteria.map((criterion) => {
      const assessment = assessments.get(criterion.criterion_id);
      return el("div", { class: "evidence-item" },
        el("div", { class: "criterion" }, el("strong", {}, criterion.criterion_id),
          el("span", {}, assessment ? assessment.score + " / " + criterion.maximum : criterion.maximum + " " + t("points"))),
        el("p", {}, criterion.description),
        assessment && el("p", { class: "muted" }, assessment.explanation),
        assessment && el("code", {}, assessment.evidence_refs.join(", ")));
    })));
}

function reviewActions(approval, actions) {
  if (approval.status === "APPROVED") {
    const label = approval.proposal.action_type === "CHANGE_RECORDED_GRADE" ? t("Record grade") : t("Release simulated message");
    return panel(t("Apply approved proposal"), button(label, (control) => actions.execute(control, approval)));
  }
  if (approval.status !== "PENDING_APPROVAL") return null;
  const reason = el("textarea", { id: "reason", required: "", maxlength: "20000", rows: "3" });
  const submit = submitButton(t("Confirm rejection"), "danger");
  const form = el("form", { class: "stacked" }, el("label", { for: "reason" }, t("Rejection reason")), reason, submit);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    actions.decide(submit, approval, "REJECT", reason.value.trim());
  });
  return panel(t("Review decision"),
    el("p", {}, t("Applying an approved proposal is a separate action.")),
    el("div", { class: "action-row" },
      button(t("Approve proposal"), (control) => actions.decide(control, approval, "APPROVE")),
      el("details", { class: "reject" }, el("summary", {}, t("Reject proposal")), form)));
}

function executionReceipt(receipt, approval, actions) {
  const { proposal } = approval;
  const grade = receipt.effect.action_type === "CHANGE_RECORDED_GRADE";
  return panel(t("Execution receipt"), properties([
    [t("Outcome"), grade ? t("Grade recorded") : t("Simulated message released")],
    grade ? [t("Recorded score"), proposal.payload.proposed_score + " / " + proposal.payload.maximum_score]
      : [t("Delivery ID"), receipt.effect.delivery_id],
    [t("Applied"), formatTime(receipt.executed_at)],
    [t("Action ID"), receipt.action_id], [t("Decision ID"), receipt.decision_id],
  ]), button(t("Replay execution"), (control) => actions.execute(control, approval), "secondary"));
}

function proposalSummary(proposal, courseName, learnerName) {
  const isGrade = proposal.action_type === "CHANGE_RECORDED_GRADE";
  return panel(isGrade ? t("Proposed grade") : t("Message draft"),
    isGrade ? el("p", { class: "score" }, proposal.payload.proposed_score + " / " + proposal.payload.maximum_score)
      : el("p", { class: "message-body" }, proposal.payload.body),
    properties([
      [t("Course"), courseName || proposal.target.course_id], [t("Learner"), learnerName || proposal.target.student_id],
      [t("Run"), link("work", proposal.origin_id, t("Open run"))],
      [t("Submission revision"), proposal.preconditions.submission_revision],
      [t("Rubric version"), proposal.preconditions.rubric_version],
    ]));
}

function decisionSummary(decision) {
  if (!decision) return null;
  return panel(t("Recorded decision"), properties([
    [t("Decision"), decision.decision === "APPROVE" ? t("Approved") : t("Rejected")],
    [t("Reviewer"), decision.reviewer_id], [t("Decided"), formatTime(decision.decided_at)],
    ...(decision.reason ? [[t("Reason"), decision.reason]] : []),
  ]));
}

export function reviewDetail({ approval, grading_input, grading_result, decision, receipt, course_name, learner_name }, actions) {
  const { proposal } = approval;
  return el("div", { class: "detail" },
    ...detailHead("reviews", t(actionNames[proposal.action_type]), approval.status, actions.refresh),
    proposalSummary(proposal, course_name, learner_name),
    grading_input && gradingEvidence(grading_input, grading_result),
    decisionSummary(decision), reviewActions(approval, actions), receipt && executionReceipt(receipt, approval, actions));
}

function eventForm(examples, submitEvent) {
  const input = el("textarea", { id: "event-json", rows: "8", maxlength: "300000", required: "", spellcheck: "false" });
  const submit = submitButton(t("Submit pasted event"));
  const custom = el("form", { class: "stacked" }, el("label", { for: "event-json" }, t("Assignment event JSON")),
    input, submit);
  custom.addEventListener("submit", (event) => {
    event.preventDefault();
    submitEvent(submit, input.value);
  });
  if (!examples.length) return panel(t("Submit an assignment event"), custom);
  const select = el("select", { id: "example-event" }, ...examples.map((example, index) =>
    el("option", { value: String(index) }, t(example.label))));
  const send = submitButton(t("Submit event"));
  const form = el("form", { class: "event-form" },
    el("div", {}, el("label", { for: "example-event" }, t("Demo assignment")), select), send);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    submitEvent(send, JSON.stringify(examples[Number(select.value)].body));
  });
  return panel(t("Submit an assignment event"), form,
    el("details", { class: "custom-event" }, el("summary", {}, t("Paste an event")), custom));
}

export function eventList({ rows, examples }, { refresh, submitEvent }) {
  return el("div", { class: "detail" }, eventForm(examples, submitEvent),
    table(t("Recent assignment events"), [t("Event"), t("Submission"), t("Revision"), t("Intake"), t("Received")],
      rows.map((row) => [link("events", row.event_id, row.event_id), row.entity_id,
        row.entity_revision, badge(row.disposition), formatTime(row.received_at)]),
      t("There are no assignment events yet."), refresh));
}

export function eventDetail({ receipt, dispatch_status, task_status, error_code }, { refresh }) {
  return el("div", { class: "detail" }, ...detailHead("events", t("Assignment event"), dispatch_status, refresh),
    panel(t("Event record"), properties([
      [t("Event ID"), receipt.event_id], [t("Submission"), receipt.entity_id], [t("Revision"), receipt.entity_revision],
      [t("Received"), formatTime(receipt.received_at)], [t("Grading run"), task_status && badge(task_status)],
    ]),
    task_status && link("work", receipt.task_id, t("Open grading run")),
    dispatch_status === "SUPERSEDED" && el("p", { class: "muted" }, t("A newer revision exists. This event created no grading run.")),
    error_code && el("p", { class: "muted" }, error_code)));
}

export function guide() {
  const steps = [
    ["events", "Submit assignment", "Pick a seeded example as the event source."],
    ["work", "Inspect AI draft", "Open the run and inspect its criterion evidence."],
    ["reviews", "Decide as reviewer", "Approve or reject while the grade remains unwritten."],
    ["reviews", "Execute and review receipt", "Record the approved grade and replay the same action to see its original receipt."],
  ];
  return el("div", { class: "guide" },
    el("section", { class: "demo-hero" },
      el("div", { class: "demo-hero-copy" },
        el("h2", {}, el("span", {}, t("AI drafts the grade")), " ", el("span", {}, t("A reviewer decides"))),
        el("p", {}, t("Submit a synthetic assignment, inspect the evidence and approve or reject the proposal. Only a separate reviewer action can record the grade.")),
        el("div", { class: "demo-links" },
          el("a", { class: "button primary", href: href("events") }, t("Start with an assignment")),
          el("a", { class: "button hero-secondary", href: href("reviews") }, t("Open review inbox"))),
        el("p", { class: "demo-token-hint" }, t("Use the role tokens printed by the local demo launcher."))),
      el("div", { class: "demo-flow" }, el("h2", {}, t("Workflow")),
        el("ol", {}, ...steps.map(([area, title, description]) =>
          el("li", {}, el("a", { href: href(area) }, t(title)), el("p", {}, t(description))))))),
    el("section", { class: "demo-boundaries", "aria-label": t("Execution boundaries") },
      ...[
        ["3 active / 32 queued", "Scheduler capacity"],
        ["60 / 30 / 15 s", "Worker / model / shutdown"],
        ["One receipt per action", "Idempotent execution"],
      ].map(([value, label]) => el("div", {}, el("strong", {}, t(value)), el("span", {}, t(label))))));
}
