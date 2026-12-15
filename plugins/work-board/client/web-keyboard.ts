type SubmitKeyEvent = {
  nativeEvent: {
    key: string;
    metaKey?: boolean;
    ctrlKey?: boolean;
    repeat?: boolean;
    isComposing?: boolean;
    keyCode?: number;
  };
  preventDefault: () => void;
};

export function submitOnModifiedEnter(event: SubmitKeyEvent, submit?: () => void) {
  const { key, metaKey, ctrlKey, repeat, isComposing, keyCode } = event.nativeEvent;
  // Match React Native Web's composition guard, including the IME key code.
  if (isComposing || keyCode === 229) return;
  if (!submit || key !== "Enter" || !(metaKey || ctrlKey)) return;
  event.preventDefault();
  if (!repeat) submit();
}

export function submitShortcutLabel() {
  return "Cmd/Ctrl+Enter";
}
