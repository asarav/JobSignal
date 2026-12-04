import { act, render } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Envelope } from "../types/generated";

/**
 * Drives the real store and bootstrap hook against a stub bridge, so the
 * handshake is the production one: only the transport is replaced.
 */
const harness = vi.hoisted(() => ({
  calls: [] as Array<{ method: string; params: Record<string, unknown> }>,
  handlers: [] as Array<(event: Envelope) => void>,
}));

vi.mock("../services/workerBridge", () => {
  const bridge = {
    isPreview: false,
    async request(method: string, params: Record<string, unknown>): Promise<Envelope> {
      harness.calls.push({ method, params });
      const result =
        method === "system.hello"
          ? {
              protocol_version: 1,
              app_version: "0.0.0",
              schema_version: 1,
              plugin_api_version: "1",
              capabilities: ["system.hello", "system.health"],
            }
          : {
              status: "healthy",
              app_version: "0.0.0",
              schema_version: 1,
              protocol_version: 1,
              data_dir: "C:/data/worker",
              disk_usage_bytes: 2048,
              plugin_health: [],
              queue_depth: 0,
            };
      return {
        v: 1,
        type: "response",
        id: "stub",
        params: {},
        ok: true,
        result: result as Record<string, unknown>,
      };
    },
    async onEvent(handler: (event: Envelope) => void) {
      harness.handlers.push(handler);
      return () => {
        harness.handlers = harness.handlers.filter((entry) => entry !== handler);
      };
    },
  };
  return {
    defaultBridge: bridge,
    PreviewBridge: bridge,
    TauriBridge: bridge,
    isTauriRuntime: () => false,
  };
});

const { useWorkerStore } = await import("../stores/workerStore");
const { useWorkerBootstrap } = await import("./useWorkerBootstrap");

function Probe() {
  useWorkerBootstrap();
  return null;
}

/** Lets the pending promise chain inside `refresh` settle. */
async function flush(): Promise<void> {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
  });
}

describe("useWorkerBootstrap", () => {
  beforeEach(() => {
    harness.calls.length = 0;
    harness.handlers = [];
    useWorkerStore.setState({
      status: "idle",
      hello: null,
      health: null,
      error: null,
      isPreview: false,
    });
  });

  it("performs the handshake once on mount and stores both answers", async () => {
    render(<Probe />);
    await flush();

    expect(harness.calls.map((call) => call.method)).toEqual([
      "system.hello",
      "system.health",
    ]);
    expect(useWorkerStore.getState().status).toBe("ready");
    expect(useWorkerStore.getState().error).toBeNull();
  });

  it("retries the handshake when the worker reports ready", async () => {
    useWorkerStore.setState({ status: "error", error: "internal.unexpected: locked" });
    render(<Probe />);
    await flush();
    expect(harness.calls).toHaveLength(0);

    await act(async () => {
      for (const handler of harness.handlers) {
        handler({
          v: 1,
          type: "event",
          params: {},
          topic: "worker.ready",
          seq: 1,
          ts: "2026-12-03T00:30:49Z",
        } as Envelope);
      }
    });
    await flush();

    expect(harness.calls.map((call) => call.method)).toEqual([
      "system.hello",
      "system.health",
    ]);
    expect(useWorkerStore.getState().status).toBe("ready");
    expect(useWorkerStore.getState().error).toBeNull();
  });
});
