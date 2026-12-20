import assert from "node:assert/strict";
import { register } from "node:module";
import { test } from "node:test";
import type { ReactElement } from "react";
import { QueryClient, QueryObserver } from "@tanstack/react-query";
import type { PluginScreenParams, PluginScreenProps } from "@getpaseo/plugin/client";
import type { BoardGoal, BoardItem } from "../shared/board";
import { boardQuestion } from "../shared/board";
import type { Repository } from "../client/data";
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

test("compact Queue renders one column with numbered choices and disables unavailable options", async () => {
  const { QueueBody, QueueChoices, QueueLayout } = await import("../client/queue-layout");
  const { Button } = await import("../client/ui");
  const { Choice } = await import("../client/board-links");
  const selected: number[] = [];
  const renderChoices = (disabled: boolean) => QueueChoices({
    choices: ["Approve", "Request changes"],
    details: [{ recommended: true, consequence: "Start the rollout" }, {}],
    disabled,
    answer: (choice) => selected.push(choice),
  });
  const choices = renderChoices(false);
  assert.ok(choices);
  const compact = QueueLayout({ compact: true, children: choices });
  assert.equal(compact.type, "View");
  assert.deepEqual(compact.props.style, { width: "100%", maxWidth: 620, alignSelf: "center", gap: 12 });
  assert.equal(compact.props.children, choices);
  assert.equal(QueueBody({ compact: true, index: "Requests", children: choices }).props.style.flexDirection, "column");
  assert.equal(QueueBody({ compact: false, index: "Requests", children: choices }).props.style.flexDirection, "row");
  type ChoiceProps = Parameters<typeof Choice>[0];
  const options = choices.props.children as ReactElement<ChoiceProps>[];
  assert.deepEqual(options.map((option) => option.type), [Choice, Choice]);
  const buttons = options.map(({ props }) => Choice(props));
  assert.deepEqual(buttons.map(({ type }) => type), [Button, Button]);
  assert.deepEqual(buttons.map(({ props }) => props.label), ["1. Approve", "2. Request changes"]);
  assert.deepEqual(buttons.map(({ props }) => [props.badge, props.note]), [
    ["Recommended", "Start the rollout"], [undefined, undefined],
  ]);
  buttons[1].props.press();
  assert.deepEqual(selected, [1]);
  assert.ok((renderChoices(true)!.props.children as ReactElement<ChoiceProps>[])
    .every(({ props }) => Choice(props).props.disabled));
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
  assert.equal(button.props.accessibilityLabel, "Review Draft, Active");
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
