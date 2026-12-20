import assert from "node:assert/strict";
import { register } from "node:module";
import { test } from "node:test";
import { QueryClient, QueryObserver } from "@tanstack/react-query";
import type { PluginScreenParams, PluginScreenProps } from "@getpaseo/plugin/client";
import type { BoardGoal, BoardItem } from "../shared/board";
import { boardQuestion } from "../shared/board";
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
  export function useWorkspaces() { return []; }
`;
const loader = `
  export function resolve(specifier, context, next) {
    if (specifier === "react-native") {
      return { url: ${JSON.stringify("data:text/javascript," + encodeURIComponent(nativeMock))}, shortCircuit: true };
    }
    if (specifier === "@getpaseo/plugin/client/ui") {
      return {
        url: ${JSON.stringify("data:text/javascript," + encodeURIComponent('export const Icon = "Icon"; export function useToast() {}'))},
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
  const { BoardLinks } = await import("../client/board-links");
  const question = boardQuestion.parse({
    id: "q-review", text: "Approve [the design](design.md)?", choices: ["Accept"], answer: null,
    free_text_allowed: false, asked_by: "agent", asked_at: "2026-01-01T00:00:00Z",
  });
  const target = { scope: { kind: "global" } as const, repositoryKey: "a".repeat(64), deliverable: "work" };
  const background = QuestionSummary({ question, target, hideSummary: true }).props.children[2];
  const link = background.props.children[0][0].props.children;
  assert.equal(link.type, BoardLinks);
  assert.equal(link.props.text, question.text);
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
  assert.equal(button.props.accessibilityLabel, "Review Draft, Active, 0 needs you");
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
