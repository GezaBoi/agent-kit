import { useState } from "react";
import { View } from "react-native";
import type { WorkBoardVersions } from "../shared/versions";
import { QueueDisclosure } from "./queue-layout";
import { Copy, styles } from "./ui";

export function PaseoVersionNotice({ report }: { report?: WorkBoardVersions }) {
  const warnings = report?.paseo.flatMap(({ component, version, minimum, status }) => {
    if (status !== "older" || !version || !minimum) return [];
    const name = component === "cli" ? "Paseo CLI" : "Paseo desktop";
    return [`${name} ${version} is below Work Board’s minimum ${minimum}.`];
  });
  return warnings?.length ? <Copy tone="warning">{warnings.join("\n")}</Copy> : null;
}

export function KitVersions({ report }: { report?: WorkBoardVersions }) {
  const [expanded, setExpanded] = useState(false);
  if (!report) return null;
  const behind = report.projects.filter(({ mode, comparison }) => mode === "shared" && comparison === "older").length;
  const summary = behind ? `${behind} ${behind === 1 ? "project" : "projects"} behind` : undefined;

  return <QueueDisclosure label="Kit versions" summary={summary} expanded={expanded}
    press={() => setExpanded(!expanded)} minimumSize={48}>
    <Copy tone="muted">Machine agent-kit {report.machine_version}</Copy>
    {report.projects.map(({ project, mode, version, comparison }, index) => (
      <View style={styles.split} key={`${project}/${mode}/${index}`}>
        <Copy>{project} · {mode === "shared" ? "Shared" : "Private"}</Copy>
        <Copy tone="muted">{version ?? "Version unavailable"}
          {mode === "shared" && comparison === "older" ? " · Behind machine" : ""}</Copy>
      </View>
    ))}
  </QueueDisclosure>;
}
