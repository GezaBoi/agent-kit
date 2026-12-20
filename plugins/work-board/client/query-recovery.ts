import type { QueryClient } from "@tanstack/react-query";
import { boardBusyMessage } from "../shared/board-diagnostics";

const waitingForConnection = "Timed out waiting for connection to send message";

function isConnectionError(error: unknown) {
  if (!(error instanceof Error)) return false;
  if ("code" in error && error.code != null) {
    return error.code === "DAEMON_CONNECTION_LOST"
      || (error.code === "DAEMON_REQUEST_TIMEOUT" && error.message === waitingForConnection);
  }
  // Some client entry points expose a plain Error instead of a daemon error code.
  return /^(Transport closed(?: \(code \d+\))?|Transport not connected(?: \(status: (?:connecting|disconnected)\))?|Connection lost|Paseo host is disconnected: .+)$/
    .test(error.message);
}

export function errorText(error: unknown) {
  if (!(error instanceof Error)) return "The board request failed.";
  const clean = error.message.replace(/\s+requestType=[\w.-]+(?:\s+code=[\w.-]+)?$/, "");
  const message = "userMessage" in error && typeof error.userMessage === "string" ? error.userMessage : clean;
  return (clean !== error.message || message !== clean ? message.replace(/^Request failed: /, "") : message)
    || "The board request failed.";
}

function isTransientReadError(error: unknown) {
  return isConnectionError(error) || (error instanceof Error && (
    ("code" in error && error.code === "DAEMON_REQUEST_TIMEOUT") || errorText(error) === boardBusyMessage
  ));
}

export function boardReadError<TError>(result: { data: unknown; error: TError | null }) {
  // Keep the loaded board usable if its background refresh exhausts the retries.
  return result.data !== undefined && isTransientReadError(result.error) ? null : result.error;
}

export const boardReadRetry = {
  retry: (failureCount: number, error: unknown) => failureCount < 3 && isTransientReadError(error),
  retryDelay: (attempt: number) => 250 * 2 ** attempt,
};

const hostConnections = new WeakMap<QueryClient, Map<string, { online: boolean }>>();

export async function refreshAfterHostReconnect(cache: QueryClient, hostId: string, online: boolean) {
  let connections = hostConnections.get(cache);
  if (!connections) {
    connections = new Map();
    hostConnections.set(cache, connections);
  }
  const previous = connections.get(hostId);
  // Query hooks share a cache and see the same host transition.
  if (previous?.online === online) return;
  const connection = { online };
  connections.set(hostId, connection);
  if (!online || previous?.online !== false) return;

  const queries = cache.getQueryCache().findAll({
    type: "active",
    predicate: (query) => query.meta?.workBoardHostId === hostId
      || (query.meta?.workBoardHostId === null
        && (isConnectionError(query.state.error) || isConnectionError(query.state.fetchFailureReason))),
  });
  await Promise.all(queries.map(async (query) => {
    if (query.state.fetchStatus === "fetching" && query.promise) {
      // TanStack reuses the active promise, even with no cached data. Give a
      // transient failure on that promise one read on the restored connection.
      try {
        await query.promise;
        return;
      } catch (error) {
        if (!isConnectionError(error)) return;
      }
    }
    if (connections.get(hostId) !== connection) return;
    await cache.refetchQueries({
      type: "active",
      predicate: (current) => current === query,
    }, { cancelRefetch: false });
  }));
}
