import type { PluginServerContext } from "@getpaseo/plugin/server";
import { registerBoardHandlers } from "./server/handlers";
import { connectLocalDaemon } from "./server/local-daemon";
import { registerMirrorSync } from "./server/mirror-sync";
import { registerQuestionTimeline } from "./server/question-timeline";

export default function contribute(server: PluginServerContext) {
  registerBoardHandlers(server, async serverId => {
    try {
      const daemon = await connectLocalDaemon();
      try {
        return daemon.serverId === serverId && daemon.durable;
      } finally {
        await daemon.close();
      }
    } catch {
      return false;
    }
  });
  const stopTimeline = registerQuestionTimeline(server);
  const stopMirror = registerMirrorSync(server);
  return () => {
    stopTimeline();
    stopMirror();
  };
}
