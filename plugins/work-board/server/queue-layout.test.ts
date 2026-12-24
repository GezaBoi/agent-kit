import assert from "node:assert/strict";
import { register } from "node:module";
import { test } from "node:test";
import { QueryClient, QueryObserver } from "@tanstack/react-query";
import type { PluginScreenParams, PluginScreenProps } from "@getpaseo/plugin/client";
import type { ReactElement } from "react";
import type { BoardGoal, BoardItem, GoalRepository } from "../shared/board";
import { boardQuestion } from "../shared/board";
import type { BoardList, Repository } from "../client/data";
import type { LiveCard } from "../client/live-questions";
import type { GoalAsk } from "../client/goal-data";

// The Node rehearsal renders the element tree without loading the mobile runtime.
const nativeMock = `
  export const View = "View", Pressable = "Pressable", ScrollView = "ScrollView",
    Text = "Text", TextInput = "TextInput", StyleSheet = { create: (styles) => styles };
`;
const pluginMock = `
  export async function openExternalUrl() {}
  export function useRpc() {}
  export function usePaseo() {}
  export function useHosts() { return []; }
  export function useAgent() {}
  export function useAgents() { return []; }
  export function useWorkspace() {}
  export function useWorkspaces() { return []; }
`;
const pluginUiMock = `
  export const Icon = "Icon";
  export function useToast() {}
  export async function copyText() {}
`;
const loader = `
  export function resolve(specifier, context, next) {
    if (specifier === "react-native") {
      return { url: ${JSON.stringify("data:text/javascript," + encodeURIComponent(nativeMock))}, shortCircuit: true };
    }
    if (specifier === "@getpaseo/plugin/client/ui") {
      return {
        url: ${JSON.stringify("data:text/javascript," + encodeURIComponent(pluginUiMock))},
        shortCircuit: true,
      };
    }
    if (specifier === "@getpaseo/plugin/client") {
      return {
        url: ${JSON.stringify("data:text/javascript," + encodeURIComponent(pluginMock))},
        shortCircuit: true,
      };
    }
    return next(specifier, context);
  }
`;

register("data:text/javascript," + encodeURIComponent(loader));

test("compact Queue wraps the numbered answer form in one column", async () => {
  const { QueueBody, QueueLayout } = await import("../client/queue-layout");
  const { Button } = await import("../client/ui");
  const { Choice } = await import("../client/board-links");
  const { createElement } = await import("react");
  const { AnswerForm } = await import("../client/answer-form");
  const question = fixtureQuestion();
  const choices = createElement(AnswerForm, {
    item: fixtureItem(question), question, target: { scope: { kind: "global" }, repositoryKey: "a".repeat(64), deliverable: "work" },
    disabled: false, busy: false, submit: () => assert.fail("Rendered answer form submitted"), queue: true, compact: true,
  });
  const compact = QueueLayout({ compact: true, children: choices });
  assert.equal(compact.type, "View");
  assert.deepEqual(compact.props.style, { width: "100%", maxWidth: 620, alignSelf: "center", gap: 12 });
  assert.equal(compact.props.children, choices);
  assert.equal(QueueBody({ compact: true, index: "Requests", children: choices }).props.style.flexDirection, "column");
  assert.equal(QueueBody({ compact: false, index: "Requests", children: choices }).props.style.flexDirection, "row");
  const first = Choice({ text: "Approve", index: 0, radio: true, selected: false, disabled: true,
    recommended: true, consequence: "Start the rollout", press: () => {} });
  assert.equal(first.type, Button);
  assert.equal(first.props.label, "1. Approve");
  assert.equal(first.props.disabled, true);
  assert.equal(first.props.badge, "Recommended");
  assert.equal(first.props.note, "Start the rollout");
});

test("shared radio exposes checked and unchecked states to native and web accessibility", async () => {
  const { radioAccessibility } = await import("../client/ui");
  for (const [selected, checked] of [[true, true], [false, false], [undefined, false]] as const) {
    assert.deepEqual(radioAccessibility(selected, true), {
      accessibilityRole: "radio",
      accessibilityState: { checked, disabled: true },
      "aria-checked": checked,
    });
  }
});

function fixtureQuestion() {
  return boardQuestion.parse({
    id: "q-review", text: "Proceed with the rollout?", choices: ["Approve", "Request changes"], answer: null,
    choice_details: [{}, { requires_note: true }], free_text_allowed: true, asked_by: "agent", asked_at: "2026-01-01T00:00:00Z",
  });
}

function fixtureItem(question: ReturnType<typeof fixtureQuestion>) {
  return { repository_key: "a".repeat(64), deliverable: "work", questions: [question], delivery_receipts: [] } as unknown as BoardItem;
}

test("a timeline question keeps its answer available when a cached refresh exhausts retries", async (t) => {
  const { TimelineQuestionContent } = await import("../client/timeline-question");
  const { boardReadRetry } = await import("../client/query-recovery");
  const question = { ...fixtureQuestion(), state: "with_owner" as const };
  const item = { ...fixtureItem(question), owner: "agent", status: "in_progress" as const };
  const data = { repositories: [{ repository_key: item.repository_key, items: [item] }] } as BoardList;
  const busy = new Error("Request failed: The work board is busy. Try again shortly. requestType=plugin.rpc.invoke.request code=handler_error");
  const permanent = new Error("The project board is unreadable.");
  const cache = new QueryClient();
  t.after(() => cache.clear());
  let attempts = 0;
  const observer = new QueryObserver<BoardList, Error>(cache, {
    queryKey: ["timeline-board"],
    ...boardReadRetry,
    retryDelay: () => 0,
    initialData: data,
    queryFn: async () => { attempts++; throw busy; },
  });
  const result = await observer.refetch();
  assert.equal(attempts, 4);
  assert.equal(result.isError, true);

  const props = {
    host: { id: "host" }, agentId: "agent", workspaceId: "workspace",
    item: { data: { repositoryKey: item.repository_key, deliverable: item.deliverable, questionId: question.id } },
  } as Parameters<typeof TimelineQuestionContent>[0];
  const render = (board: Pick<typeof result, "data" | "error" | "isError">, online = true) => {
    const root = TimelineQuestionContent({ ...props, online, board });
    assert.ok(root);
    const body = root.props.children.props.children;
    return Array.isArray(body) ? body : [body];
  };
  const [cached, cachedNotice] = render(result);
  assert.equal(cached.props.canAnswer, true);
  assert.equal(cached.props.readOnly, false);
  assert.ok(!cachedNotice);
  const [initial, initialNotice] = render({ ...result, data: undefined });
  assert.equal(initial, null);
  assert.equal(initialNotice.props.children, "The work board is busy. Try again shortly.");
  const [blocked, blockedNotice] = render({ ...result, error: permanent });
  assert.equal(blocked.props.readOnly, true);
  assert.equal(blockedNotice.props.children, permanent.message);
  const [offline, offlineNotice] = render(result, false);
  assert.equal(offline.props.readOnly, true);
  assert.equal(offlineNotice.props.children, "Reconnect to Work Board to answer.");
});

test("a persisted guided setup consent row stays hidden in chat", async () => {
  const { TimelineQuestionContent } = await import("../client/timeline-question");
  const question = { ...fixtureQuestion(), id: "q-design", state: "with_owner" as const };
  const item = { ...fixtureItem(question), deliverable: "design-enrollment", owner: "agent", status: "in_progress" as const };
  const props = {
    host: { id: "host" }, agentId: "agent", workspaceId: "workspace", orchestrator: true, online: true,
    item: { data: { repositoryKey: item.repository_key, deliverable: item.deliverable, questionId: question.id } },
    board: { data: { repositories: [{ repository_key: item.repository_key, items: [item] }] } as BoardList, error: null },
  } as Parameters<typeof TimelineQuestionContent>[0];
  assert.equal(TimelineQuestionContent(props), null);
});

test("the walkthrough renders the full summary and keeps only supported existing links", async () => {
  const { WalkthroughContext } = await import("../client/walkthrough-context");
  const { Copy } = await import("../client/ui");
  const summary = "Every description fits on the card. ".repeat(24).trim();
  const context = {
    questionRevision: "a".repeat(64), contextRevision: 1, publishedAt: "2026-01-01T00:00:00Z",
    publishedBy: { kind: "legacy" as const, raw: "orchestrator" }, summary,
  };
  const target = { scope: { kind: "workspace" as const, workspaceId: "workspace" },
    repositoryKey: "a".repeat(64), deliverable: "work" };
  const root = WalkthroughContext({
    context, target, hostId: "host", exclude: ["https://example.com/preview"],
    text: ["Read [pilot checks](docs/checks.md) or [a preview](https://example.com/preview).",
      "[Unsafe](javascript:alert(1)) and [repeat](docs/checks.md)"],
  });
  const [copy, supporting] = root.props.children;
  assert.equal(copy.type, Copy);
  assert.equal(copy.props.children, summary);
  assert.equal(copy.props.lines, undefined);
  const [link] = supporting.type(supporting.props);
  assert.deepEqual(link.props.parts, [{ text: "pilot checks", path: "docs/checks.md" }]);
  assert.equal(supporting.type(supporting.props).length, 1);
});

test("walkthrough consequences match exact stored options and retain the original answer contract", async () => {
  const { answerControls, answerVersion, emptyAnswerDraft, selectAnswerChoice, walkthroughOptionNote } =
    await import("../client/answer-draft");
  const question = { ...fixtureQuestion(), choices: ["Start with the Pilot ", "Wait for checks", "Skip the pilot"],
    choice_details: [{ consequence: "Open six accounts" }, { consequence: "Finish the audit", requires_note: true }, {}] };
  const optionNotes = [
    { optionId: "Start with the Pilot ", note: "Open access on Monday" },
    { optionId: "Start with the Pilot", note: "Wrong whitespace" },
    { optionId: "wait for checks", note: "Wrong case" },
    { optionId: "Skip the pilot", note: "Revisit next quarter" },
  ];
  assert.equal(walkthroughOptionNote(question, 0), undefined);
  assert.equal(walkthroughOptionNote(question, 0, optionNotes), "Open access on Monday");
  assert.equal(walkthroughOptionNote(question, 1, optionNotes), undefined);
  assert.equal(walkthroughOptionNote(question, 2, optionNotes), "Revisit next quarter");
  const context = {
    questionRevision: "b".repeat(64), contextRevision: 1, publishedAt: "2026-01-01T00:00:00Z",
    publishedBy: { kind: "legacy" as const, raw: "orchestrator" }, summary: "Pilot plan", optionNotes,
  };
  const withContext = { ...question, context };
  assert.equal(answerVersion(question, null), answerVersion(withContext, null));
  const answer = answerControls(withContext, null, selectAnswerChoice(emptyAnswerDraft, 1), false, () => {
    assert.fail("Sent a choice without its required note");
  });
  assert.equal(answer.choice, "Wait for checks");
  assert.equal(answer.canSend, false);
  answer.send();
});

test("walkthrough option notes remain plain text alongside originally linked consequences", async () => {
  const { BoardText, Choice } = await import("../client/board-links");
  const { Button, Copy } = await import("../client/ui");
  const target = { scope: { kind: "global" as const }, repositoryKey: "a".repeat(64), deliverable: "work" };
  const walkthroughNote = "Details https://example.com/note and [note file](docs/note.md).";
  const props = { text: "Open the pilot", target, walkthroughNote, press: () => {}, radio: true };
  const plain = Choice({ ...props, consequence: "Open six accounts" });
  assert.equal(plain.type, Button);
  assert.equal(plain.props.note, `Open six accounts\n${walkthroughNote}`);

  const linked = Choice({ ...props, consequence: "Consult [pilot results](docs/results.md)" });
  const [, original, note, select] = linked.props.children;
  assert.equal(original.type, BoardText);
  assert.deepEqual(BoardText(original.props).props.parts, [
    { text: "Consult " }, { text: "pilot results", path: "docs/results.md" },
  ]);
  assert.equal(note.type, Copy);
  assert.equal(note.props.children, walkthroughNote);
  assert.equal(note.props.lines, undefined);
  assert.equal(select.type, Button);
});

test("typed walkthrough links resolve inside the visible repository and never interpret references as URLs", async () => {
  const { walkthroughDestination } = await import("../client/walkthrough-context");
  const item = { ...fixtureItem(fixtureQuestion()), global_id: "item-id" };
  const repo = {
    global_id: "repository-id", repository_key: item.repository_key,
    goals: [{ global_id: "goal-id", id: "launch", deliverables: [item] }],
  } as GoalRepository;
  assert.deepEqual(walkthroughDestination(repo, { kind: "project", ref: "repository-id", label: "Project" }), {});
  assert.deepEqual(walkthroughDestination(repo, { kind: "goal", ref: "goal-id", label: "Goal" }), { goalId: "launch" });
  assert.deepEqual(walkthroughDestination(repo, { kind: "deliverable", ref: "item-id", label: "Item" }),
    { goalId: "launch", deliverable: "work" });
  assert.equal(walkthroughDestination(repo, { kind: "attachment", ref: "https://example.com/hidden", label: "Attachment" }), null);
  assert.equal(walkthroughDestination(repo, { kind: "goal", ref: "goal-id", revision: "pinned", label: "Old goal" }), null);
  assert.equal(walkthroughDestination(repo, { kind: "goal", ref: "goal-id", label: "  " }), null);
  assert.equal(walkthroughDestination(repo, { kind: "deliverable", ref: "inaccessible-id", label: "Unavailable" }), null);
});

test("answering in Queue or an older timeline card updates every copy from the shared Board cache", async (t) => {
  const { TimelineQuestionContent } = await import("../client/timeline-question");
  const { boardListOptions, updateBoardItem } = await import("../client/data");
  const cache = new QueryClient();
  t.after(() => cache.clear());
  const scopes = { queue: { kind: "global" }, older: { kind: "workspace", workspaceId: "workspace" } } as const;
  const question = { ...fixtureQuestion(), state: "with_owner" as const };
  const item = { ...fixtureItem(question), owner: "asker", status: "in_progress" as const, updated_at: "2026-01-01T00:00:00Z" };
  const data = { repositories: [{ repository_key: item.repository_key, items: [item] }] } as BoardList;
  const options = boardListOptions("host", async () => data, scopes.older, item.deliverable);
  const queueOptions = boardListOptions("host", async () => data, scopes.queue, undefined, { queue: true });
  const ref = { repositoryKey: item.repository_key, deliverable: item.deliverable, questionId: question.id };
  const current = new QueryObserver(cache, options);
  function render(id: string) {
    const root = TimelineQuestionContent({
      host: { id: "host" }, agentId: "orchestrator", orchestrator: true, workspaceId: "workspace", online: true,
      item: { id, data: ref }, board: current.getCurrentResult(),
    } as unknown as Parameters<typeof TimelineQuestionContent>[0]);
    return root!.props.children.props.children[0].props;
  }
  const copies = ["automatic/work", "walkthrough/first", "walkthrough/second"];

  for (const source of ["older", "queue"] as const) {
    cache.setQueryData(options.queryKey, data);
    cache.setQueryData(queueOptions.queryKey, data);
    current.updateResult();
    assert.ok(copies.every((id) => render(id).canAnswer));
    const sourceKey = source === "older" ? options.queryKey : queueOptions.queryKey;
    const sourceItem = cache.getQueryData<BoardList>(sourceKey)!.repositories[0].items[0];
    updateBoardItem(cache, "host", { ...sourceItem, updated_at: "2026-01-01T00:01:00Z", questions: [{
      ...question, state: "answered", answer: { text: "Approve", by: "owner", at: "2026-01-01T00:01:00Z" },
    }] });
    current.updateResult();
    for (const id of copies) {
      const card = render(id);
      assert.equal(card.canAnswer, false, `${source} → ${id}`);
      assert.equal(card.question.answer?.text, "Approve");
    }
  }
});

test("selection sends nothing until a valid draft is explicitly sent in its focused form", async () => {
  const { answerControls, emptyAnswerDraft, selectAnswerChoice } = await import("../client/answer-draft");
  const { answerFormKey } = await import("../client/web-keyboard");
  const question = fixtureQuestion();
  let draft = emptyAnswerDraft;
  const sends: unknown[][] = [];
  const controls = (disabled = false) => answerControls(question, null, draft, disabled, (...args) => sends.push(args));
  const select = (index: number) => { draft = selectAnswerChoice(draft, index); };
  let prevented = 0;
  const key = (key: string, focused: boolean, editing = false, modifier?: "ctrlKey" | "metaKey") => {
    answerFormKey({
      key, keyCode: 0, isComposing: false, defaultPrevented: false, repeat: false,
      ctrlKey: modifier === "ctrlKey", metaKey: modifier === "metaKey", altKey: false, shiftKey: false,
      preventDefault: () => { prevented++; },
    }, focused, editing, select, controls().canSend ? controls().send : undefined);
  };
  select(0);
  key("2", true);
  assert.equal(draft.selected, 1);
  assert.equal(controls().canSend, false);
  key("1", true, true);
  assert.equal(draft.selected, 1);
  draft = { ...draft, note: "Run the checks first" };
  key("Enter", false, false, "metaKey");
  key("Enter", false, true, "ctrlKey");
  key("Enter", true);
  assert.deepEqual(sends, []);
  assert.equal(prevented, 0);
  key("Enter", true, true, "ctrlKey");
  assert.deepEqual(sends, [["Request changes", undefined, "Run the checks first"]]);
  assert.equal(prevented, 1);
  controls(true).send();
  assert.equal(sends.length, 1);
  controls().send();
  assert.equal(sends.length, 2);
});

test("Queue draft identity restores choice, Other text and note only for the same question version", async () => {
  const { answerDraftKey, emptyAnswerDraft } = await import("../client/answer-draft");
  const question = fixtureQuestion();
  const item = fixtureItem(question);
  const draft = { selected: "other", text: "Use the backup", note: "Confirm the schedule" };
  const key = (host = "host", row = item, request = question) => answerDraftKey(host, row, request);
  const drafts = new Map([[key(), draft]]);
  for (const otherKey of [
    key("different-host"), key("host", { ...item, repository_key: "b".repeat(64) }),
    key("host", { ...item, deliverable: "another" }), key("host", item, { ...question, id: "q-another" }),
    key("host", item, { ...question, text: "Proceed without the backup?" }),
    key("host", item, { ...question, choices: [...question.choices].reverse() }),
  ]) assert.equal(drafts.get(otherKey) ?? emptyAnswerDraft, emptyAnswerDraft);
  assert.deepEqual(drafts.get(key("host", { ...item, updated_at: "2026-01-02T00:00:00Z" })), draft);
});

test("historical answer without a receipt shows only the saved status", async () => {
  const { DeliveryStatus } = await import("../client/actions");
  const question = { ...fixtureQuestion(), answer: { text: "Approve", by: "owner", at: "2026-01-01T00:00:00Z" } };
  const status = DeliveryStatus({ item: fixtureItem(question), questionId: question.id });
  assert.ok(status);
  assert.deepEqual(status.props.children[0].props.children, ["Saved to the board", " · No delivery receipt"]);
  assert.deepEqual(status.props.children[1], []);
});

test("Queue and followed-up question headlines keep link actions beside navigation", async () => {
  const { QueueRequestRow } = await import("../client/queue-layout");
  const { FollowedUpHeading } = await import("../client/actions");
  const { BoardText, itemFileTarget } = await import("../client/board-links");
  const headline = "Review [the guide](https://preview.example.test/guide) and [the draft](draft.md)";
  const question = boardQuestion.parse({
    id: "q-review", text: headline, choices: ["Accept"], answer: null, free_text_allowed: false,
    asked_by: "agent", asked_at: "2026-01-01T00:00:00Z",
  });
  const item = { repository_key: "a".repeat(64), deliverable: "draft", title: "Draft" } as BoardItem;
  const colors = { foreground: "#fff", surface2: "#222" } as PluginScreenProps["theme"]["colors"];
  const opened: string[] = [];
  const render = (text: string) => QueueRequestRow({
    card: { kind: "question", item, question: { ...question, text }, key: question.id, since: question.asked_at,
      repo: { repository_key: item.repository_key, project: "Fixture" } as Repository },
    project: { label: "Fixture", key: item.repository_key }, active: false, compact: true, disabled: false,
    select: (key) => opened.push(key), colors,
  });
  const [queueHeadline, queueButton] = render(headline).props.children;
  assert.equal(queueHeadline.type, BoardText);
  assert.deepEqual(queueHeadline.props, { heading: "item", text: headline, target: itemFileTarget(item) });
  assert.equal(queueButton.type, "Pressable");
  assert.equal(queueButton.props.accessibilityLabel, "Select request · Fixture, Review the guide and the draft");
  queueButton.props.onPress();
  assert.deepEqual(opened, [question.id]);
  const plain = render("Review the draft");
  assert.equal(plain.type, "Pressable");
  assert.equal(plain.props.accessibilityLabel, "Fixture, Review the draft");
  assert.equal(plain.props.children[1].props.children[0].props.selectable, true);

  const target = itemFileTarget(item, { kind: "workspace", workspaceId: "fixture-workspace" });
  let toggles = 0;
  const toggle = () => { toggles++; };
  const [historyHeadline, historyButton] = FollowedUpHeading({ headline, target, expanded: false, toggle }).props.children;
  assert.equal(historyHeadline.type, BoardText);
  assert.deepEqual(historyHeadline.props, { heading: "item", text: headline, target });
  assert.equal(historyButton.props.accessibilityLabel, "Show followed-up question · Review the guide and the draft");
  historyButton.props.press();
  assert.equal(toggles, 1);
  const [expandedHeadline, expandedButton] = FollowedUpHeading({ headline, target, expanded: true, toggle }).props.children;
  assert.equal(expandedHeadline, false);
  assert.equal(expandedButton.props.accessibilityLabel, "Hide followed-up question · Review the guide and the draft");
  const [, plainHistory] = FollowedUpHeading({ headline: "Review the draft", target, expanded: false, toggle }).props.children;
  assert.equal(plainHistory.props.label, "Review the draft · Followed up");
  assert.equal(plainHistory.props.selectable, true);
});

test("form-null live questions keep web and file actions while approvals remain navigation rows", async () => {
  const { QueueRequestRow } = await import("../client/queue-layout");
  const { BoardText } = await import("../client/board-links");
  const title = "Review [the guide](https://preview.example.test/guide) and [the draft](draft.md)";
  const card: LiveCard = {
    kind: "live", hostId: "fixture-host", agentId: "fixture-agent", requestId: "fixture-request", requestKind: "question",
    key: "request", agent: "Fixture agent", title, form: null,
  };
  const colors = { foreground: "#fff", surface2: "#222" } as PluginScreenProps["theme"]["colors"];
  const render = (request: LiveCard) => QueueRequestRow({
    card: request, project: { label: "Fixture", key: "fixture" }, active: false, compact: true, disabled: false,
    select: () => {}, colors,
  });
  const [headline, button] = render(card).props.children;
  assert.equal(headline.type, BoardText);
  assert.deepEqual(headline.props.target, { agentId: card.agentId, requestId: card.requestId });
  assert.equal(headline.props.text, title);
  assert.equal(button.props.accessibilityLabel, "Select request · Fixture, Review the guide and the draft");
  for (const requestKind of ["tool", "plan"] as const) {
    const approval = render({ ...card, requestKind });
    assert.equal(approval.type, "Pressable");
    assert.equal(approval.props.accessibilityLabel, "Fixture, Review the guide and the draft");
    assert.equal(approval.props.children[1].props.children[0].props.selectable, false);
  }
});

test("Later navigation has a plain title while non-navigable titles keep their file links", async () => {
  const { LaterRow } = await import("../client/later");
  const { BoardLinks } = await import("../client/board-links");
  const theme = { colors: { foreground: "#fff", foregroundMuted: "#ddd", surface1: "#111" } } as PluginScreenProps["theme"];
  const row = { key: "work", title: "Review [Draft](draft.md)", headline: "Question", details: "", parts: [], label: "Later", at: "" };
  let opens = 0;
  const navigable = LaterRow({ row: { ...row, open: () => { opens++; } }, theme });
  const button = navigable.props.children[0];
  assert.equal(button.type, "Pressable");
  assert.deepEqual(button.props.children.props.children, ["Review Draft", " ›"]);
  button.props.onPress();
  assert.equal(opens, 1);
  const standalone = LaterRow({ row, theme }).props.children[0];
  assert.equal(standalone.props.children.type, BoardLinks);
  assert.equal(standalone.props.children.props.text, row.title);
});

test("expanded Board requests retain linked evidence even with the summary hidden", async () => {
  const { QuestionSummary } = await import("../client/question-details");
  const { BoardText } = await import("../client/board-links");
  const question = boardQuestion.parse({
    id: "q-review", text: "Approve [the design](design.md)?", choices: ["Accept"], answer: null,
    free_text_allowed: false, asked_by: "agent", asked_at: "2026-01-01T00:00:00Z",
  });
  const target = { scope: { kind: "global" } as const, repositoryKey: "a".repeat(64), deliverable: "work" };
  const background = QuestionSummary({ question, target, hideSummary: true }).props.children[2];
  const link = background.props.children[0][0];
  assert.equal(link.type, BoardText);
  assert.equal(link.props.text, question.text);
  assert.deepEqual(link.props.target, target);
});

test("structured question previews prefer tailnet and identify distinct copy destinations", async () => {
  const { QuestionPreviewLinks } = await import("../client/question-details");
  const { PreviewBoardLink } = await import("../client/board-links");
  const preview = {
    tailnet_url: "https://preview.fixture.ts.net:19843",
    local_url: "http://127.0.0.1:19843",
  };
  const reviewUrl = preview.local_url + "/review#board";
  const links = QuestionPreviewLinks({ preview, reviewUrl }).props.children as ReactElement[];
  assert.ok(links.every((link) => link.type === PreviewBoardLink));
  assert.deepEqual(links.map((link) => link.props), [
    { label: "Tailnet preview", url: preview.tailnet_url },
    { label: "Design review", url: reviewUrl },
    { label: "Local preview", url: preview.local_url },
  ]);
  const localLink = PreviewBoardLink({ label: "Design review", url: reviewUrl });
  assert.deepEqual(localLink?.props.parts, [{ text: "Design review", href: reviewUrl }]);
  assert.equal(localLink?.props.copyLabel, "Design review");
  const tailnetLink = PreviewBoardLink({ label: "Tailnet preview", url: preview.tailnet_url });
  assert.deepEqual(tailnetLink?.props.parts, [{ text: "Open tailnet preview", href: preview.tailnet_url }]);
  assert.equal(QuestionPreviewLinks({ preview, reviewUrl: preview.tailnet_url }).props.children[1], false);
});

test("expanded standalone Board waits retain their linked evidence", async () => {
  const { StandaloneWait } = await import("../client/owner-wait-action");
  const { BoardLinks } = await import("../client/board-links");
  const ask = {
    item: { repository_key: "a".repeat(64), deliverable: "work" },
    text: "[Review the design](design.md)", since: "2026-01-01T00:00:00Z", aged: false,
  } as GoalAsk;
  const surface = StandaloneWait({ ask, target: null, scope: { kind: "global" }, now: 0, hideSummary: true });
  const link = surface.props.children[1].props.children[0].props.children;
  assert.equal(link.type, BoardLinks);
  assert.equal(link.props.text, ask.text);
});

test("Goal overview title links are siblings of the goal navigation control", async () => {
  const { GoalRow } = await import("../client/goals-sidebar");
  const { BoardLinks } = await import("../client/board-links");
  const stamp = "2026-01-01T00:00:00Z";
  const goal: BoardGoal = {
    id: "review", title: "Review [Draft](draft.md)", implicit: false, status: "active",
    created_at: stamp, updated_at: stamp, done_at: null, steps: [], remaining_steps: [],
    activation_at: null, idle_hours: null, deliverables: [], owner_waits: [], wait_since: null,
    closure: null, prior_closures: [], parked: null,
  };
  const theme = { colors: { foreground: "#fff", foregroundMuted: "#ddd", surface1: "#111" } } as PluginScreenProps["theme"];
  const scope = { kind: "global" } as const;
  const repositoryKey = "a".repeat(64);
  const opened: PluginScreenParams[] = [];
  const props = { theme, scope, repo: { repository_key: repositoryKey }, asks: [],
    open: (params: PluginScreenParams) => opened.push(params) };
  const [title, button] = GoalRow({ ...props, goal }).props.children;
  const rowText = title.props.children;
  const titleLink = rowText.type(rowText.props).props.children;
  assert.equal(titleLink.type, BoardLinks);
  assert.equal(titleLink.props.text, goal.title);
  assert.deepEqual(titleLink.props.target, { scope, repositoryKey, goalId: goal.id });
  assert.equal(button.type, "Pressable");
  assert.equal(button.props.accessibilityLabel, "Review Draft, Working");
  assert.equal(button.props.children[0].props.children[0], false);
  button.props.onPress();
  assert.deepEqual(opened, [{ repositoryKey, goalId: goal.id }]);

  const [plainTitle, plainButton] = GoalRow({ ...props, goal: { ...goal, title: "Review Draft" } }).props.children;
  assert.equal(plainTitle, false);
  assert.equal(plainButton.props.children[0].props.children[0].props.text, "Review Draft");
});

test("Queue observers share a global board read across workspace mount and remount", async (t) => {
  const { boardListOptions } = await import("../client/data");
  const cache = new QueryClient();
  t.after(() => cache.clear());
  let reads = 0;
  let finish: (() => void) | undefined;
  const response = new Promise<void>((resolve) => { finish = resolve; });
  const options = boardListOptions("fixture-host", async ({ queue }) => {
    assert.equal(queue, true);
    reads++;
    await response;
    return { repositories: [] };
  }, { kind: "global" }, undefined, { queue: true });
  const history = boardListOptions("fixture-host", async () => {
    assert.fail("Collapsed history started a full Board read");
  }, { kind: "global" }, undefined, { enabled: false });
  const unsubscribeHistory = new QueryObserver(cache, history).subscribe(() => {});
  t.after(unsubscribeHistory);
  assert.notDeepEqual(options.queryKey, history.queryKey);
  const mount = () => new QueryObserver(cache, options).subscribe(() => {});
  const listeners = Array.from({ length: 10 }, mount);
  const loaded = cache.fetchQuery(options);
  finish!();
  await loaded;
  listeners.forEach((unsubscribe) => unsubscribe());
  const again = mount();
  assert.equal(reads, 1);
  again();
});

test("Next evidence follows checkpoint changes with an unchanged item revision", async (t) => {
  const { currentNextFinding, nextEvidenceOptions } = await import("../client/data");
  const cache = new QueryClient();
  t.after(() => cache.clear());
  const saved = {
    ...fixtureItem(fixtureQuestion()),
    updated_at: "2026-01-01T00:00:00Z",
    next: "Wait for the release",
    next_updated_at: "2026-01-01T00:00:00Z",
  };
  const target = { scope: { kind: "global" } as const, repositoryKey: saved.repository_key, deliverable: saved.deliverable };
  const previous = {
    item: saved,
    next_finding: { code: "next_already_released" as const, next_updated_at: saved.next_updated_at },
  };
  const priorOptions = nextEvidenceOptions("fixture-host", async () => previous, target, saved);
  await cache.fetchQuery(priorOptions);
  assert.equal(currentNextFinding(saved, cache.getQueryData(priorOptions.queryKey)), previous.next_finding);

  for (const checkpoint of [
    { ...saved, next: "Verify the installed version" },
    { ...saved, next_updated_at: "2026-01-02T00:00:00Z" },
    { ...saved, next_updated_at: undefined },
  ]) {
    const refreshed = {
      item: checkpoint,
      next_finding: { code: "next_stale" as const, next_updated_at: checkpoint.next_updated_at ?? saved.updated_at },
    };
    const options = nextEvidenceOptions("fixture-host", async () => refreshed, target, checkpoint);
    assert.equal(currentNextFinding(checkpoint, previous), undefined);
    assert.equal(cache.getQueryData(options.queryKey), undefined);
    assert.equal(currentNextFinding(checkpoint, await cache.fetchQuery(options)), refreshed.next_finding);
  }
});
