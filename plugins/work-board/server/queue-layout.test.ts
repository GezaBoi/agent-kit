import assert from "node:assert/strict";
import { register } from "node:module";
import { test } from "node:test";
import type { ReactElement } from "react";

// The Node rehearsal renders the element tree without loading the mobile runtime.
const nativeMock = `
  export const View = "View", Pressable = "Pressable", ScrollView = "ScrollView",
    Text = "Text", TextInput = "TextInput", StyleSheet = { create: (styles) => styles };
`;
const loader = `
  export function resolve(specifier, context, next) {
    if (specifier === "react-native") {
      return { url: ${JSON.stringify("data:text/javascript," + encodeURIComponent(nativeMock))}, shortCircuit: true };
    }
    return next(specifier, context);
  }
`;

test("compact Queue renders one column with numbered choices and disables unavailable options", async () => {
  register("data:text/javascript," + encodeURIComponent(loader));
  const { QueueChoices, QueueLayout } = await import("../client/queue-layout");
  const { Button } = await import("../client/ui");
  const selected: string[] = [];
  const renderChoices = (disabled: boolean) => QueueChoices({
    choices: ["Approve", "Request changes"],
    disabled,
    answer: (choice) => selected.push(choice),
  });
  const choices = renderChoices(false);
  assert.ok(choices);
  const compact = QueueLayout({ compact: true, children: choices });
  assert.equal(compact.type, "View");
  assert.deepEqual(compact.props.style, { width: "100%", maxWidth: 620, alignSelf: "center", gap: 12 });
  assert.equal(compact.props.children, choices);
  type ButtonProps = Parameters<typeof Button>[0];
  const options = choices.props.children as ReactElement<ButtonProps>[];
  assert.deepEqual(options.map((option) => option.type), [Button, Button]);
  assert.deepEqual(options.map(({ props }) => props.label), ["1. Approve", "2. Request changes"]);
  options[1].props.press();
  assert.deepEqual(selected, ["Request changes"]);
  assert.ok((renderChoices(true)!.props.children as ReactElement<ButtonProps>[])
    .every(({ props }) => props.disabled));
});
