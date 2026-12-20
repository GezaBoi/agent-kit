import type { PluginServerContext } from "@getpaseo/plugin/server";
import { registerBoardHandlers } from "./server/handlers";
import { connectLocalDaemon } from "./server/local-daemon";
import { registerMirrorSync } from "./server/mirror-sync";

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
  return registerMirrorSync(server);
}
