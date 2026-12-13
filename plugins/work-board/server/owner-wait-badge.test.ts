import assert from "node:assert/strict";
import { test } from "node:test";
import { ownerWaitBadge, ownerWaitWorkspace } from "../client/owner-wait-data";

const workspaceId = "workspace";
const now = "2026-12-13T10:00:00Z";

test("the badge shows only its workspace's count with an accessible label", () => {
  const workspaces = [{ workspaceId, count: 2 }, { workspaceId: "other-workspace", count: 8 }];
  assert.deepEqual(ownerWaitBadge(workspaces, workspaceId), {
    label: "2", accessibilityLabel: "2 items waiting on you",
  });
  assert.deepEqual(ownerWaitBadge(workspaces, "other-workspace"), {
    label: "8", accessibilityLabel: "8 items waiting on you",
  });
});

test("zero and missing counts hide the badge", () => {
  assert.equal(ownerWaitBadge([{ workspaceId, count: 0 }], workspaceId), null);
  assert.equal(ownerWaitBadge([], workspaceId), null);
});

test("workspaces being archived and non-Git rows are ineligible", () => {
  assert.equal(ownerWaitWorkspace({ projectKind: "git", id: workspaceId, archivingAt: now }), null);
  assert.equal(ownerWaitWorkspace({ projectKind: "directory", id: workspaceId, archivingAt: null }), null);
  assert.equal(ownerWaitWorkspace({ projectKind: "git", id: workspaceId, archivingAt: null }), workspaceId);
});

test("duplicate counts for the same workspace hide the badge", () => {
  const workspaces = [
    { workspaceId, count: 0 }, { workspaceId, count: 2 }, { workspaceId, count: 3 },
    { workspaceId: "other-workspace", count: 1 },
  ];
  assert.equal(ownerWaitBadge(workspaces, workspaceId), null);
  assert.deepEqual(ownerWaitBadge(workspaces, "other-workspace"), {
    label: "1", accessibilityLabel: "1 item waiting on you",
  });
});
