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
  if (typeof navigator === "undefined") return null;
  const mac = /^Mac/i.test(navigator.platform);
  const touchPoints = (navigator as { maxTouchPoints?: number }).maxTouchPoints ?? 0;
  if (/Android|iPhone|iPad|iPod/i.test(navigator.userAgent) || (mac && touchPoints > 1)) return null;
  return mac ? "⌘↩" : "Ctrl+Enter";
}
