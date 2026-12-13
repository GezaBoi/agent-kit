import assert from "node:assert/strict";
import { test } from "node:test";
import { ownerWaitBadge, ownerWaitProject } from "../client/owner-wait-data";

const projectId = "project";
const now = "2026-12-13T10:00:00Z";

test("the badge shows only its project's count with an accessible label", () => {
  const projects = [{ projectId, count: 2 }, { projectId: "other-project", count: 8 }];
  assert.deepEqual(ownerWaitBadge(projects, projectId), {
    label: "2", accessibilityLabel: "2 items waiting on you",
  });
});

test("zero and missing counts hide the badge", () => {
  assert.equal(ownerWaitBadge([{ projectId, count: 0 }], projectId), null);
  assert.equal(ownerWaitBadge([], projectId), null);
});

test("workspaces being archived and non-Git rows are ineligible", () => {
  assert.equal(ownerWaitProject({ projectKind: "git", projectId, archivingAt: now }), null);
  assert.equal(ownerWaitProject({ projectKind: "directory", projectId, archivingAt: null }), null);
  assert.equal(ownerWaitProject({ projectKind: "git", projectId, archivingAt: null }), projectId);
});

test("an ambiguous repository mapping hides the badge", () => {
  assert.equal(ownerWaitBadge([{ projectId, count: 1 }, { projectId, count: 2 }], projectId), null);
});
