type SubmitKeyEvent = {
  nativeEvent: {
    key: string;
    metaKey?: boolean;
    ctrlKey?: boolean;
    repeat?: boolean;
    isComposing?: boolean;
  };
  preventDefault: () => void;
};

export function submitOnModifiedEnter(event: SubmitKeyEvent, submit?: () => void) {
  const { key, metaKey, ctrlKey, repeat, isComposing } = event.nativeEvent;
  if (!submit || key !== "Enter" || !(metaKey || ctrlKey) || isComposing) return;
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
