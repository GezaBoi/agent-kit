import type { PluginServerContext } from "@getpaseo/plugin/server";
import { registerBoardHandlers } from "./server/handlers";

export default function contribute(server: PluginServerContext) {
  registerBoardHandlers(server);
  return () => {};
}
