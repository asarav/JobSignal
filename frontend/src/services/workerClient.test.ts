import { describe, expect, it } from "vitest";
import { WorkerClient, WorkerError } from "./workerClient";
import type { WorkerBridge } from "./workerBridge";
import type { Envelope } from "../types/generated";

class StubBridge implements WorkerBridge {
  readonly isPreview = false;
  readonly calls: Array<{ method: string; params: Record<string, unknown> }> = [];

  constructor(private readonly response: Envelope) {}

  async request(method: string, params: Record<string, unknown>): Promise<Envelope> {
    this.calls.push({ method, params });
    return this.response;
  }

  async onEvent() {
    return () => undefined;
  }
}

/** Answers each call with the next envelope, repeating the last one. */
class SequenceBridge implements WorkerBridge {
  readonly isPreview = false;
  calls = 0;

  constructor(private readonly responses: Envelope[]) {}

  async request(): Promise<Envelope> {
    const next = this.responses[Math.min(this.calls, this.responses.length - 1)];
    this.calls += 1;
    return next;
  }

  async onEvent() {
    return () => undefined;
  }
}

const ok = (result: unknown): Envelope => ({
  v: 1,
  type: "response",
  id: "1",
  params: {},
  ok: true,
  result: result as Record<string, unknown>,
});

/** The shell's answer until the worker prints `worker.ready`. */
const notReady = (retryable: boolean): Envelope => ({
  v: 1,
  type: "response",
  id: "1",
  params: {},
  ok: false,
  error: {
    code: "internal.unexpected",
    message: "worker is not available",
    retryable,
    details: {},
  },
});

const health = {
  status: "healthy",
  app_version: "0.0.0",
  schema_version: 1,
  protocol_version: 1,
  data_dir: "C:/data/worker",
  disk_usage_bytes: 2048,
  plugin_health: [],
  queue_depth: 0,
};

describe("WorkerClient", () => {
  it("unwraps a successful response", async () => {
    const bridge = new StubBridge(
      ok({
        protocol_version: 1,
        app_version: "0.0.0",
        schema_version: 1,
        plugin_api_version: "1",
        capabilities: ["system.hello"],
      }),
    );
    const client = new WorkerClient(bridge);
    const hello = await client.hello({ protocol_version: 1, ui_version: "test" });
    expect(hello.protocol_version).toBe(1);
    expect(bridge.calls[0].method).toBe("system.hello");
  });

  it("maps worker errors to WorkerError", async () => {
    const bridge = new StubBridge({
      v: 1,
      type: "response",
      id: "2",
      params: {},
      ok: false,
      error: {
        code: "validation.invalid_params",
        message: "bad params",
        retryable: false,
        details: { field: "url" },
      },
    });
    const client = new WorkerClient(bridge);
    await expect(client.health()).rejects.toBeInstanceOf(WorkerError);
    await expect(client.health()).rejects.toMatchObject({
      code: "validation.invalid_params",
      details: { field: "url" },
    });
  });

  it("retries while the worker is still starting", async () => {
    // A cold start answers "not available" first; the same request must then
    // succeed instead of showing that answer on the screen that asked.
    const bridge = new SequenceBridge([notReady(true), ok(health)]);
    const client = new WorkerClient(bridge);
    await expect(client.health()).resolves.toMatchObject({ status: "healthy" });
    expect(bridge.calls).toBe(2);
  });

  it("does not retry a startup that already explained its cause", async () => {
    const bridge = new SequenceBridge([notReady(false), ok(health)]);
    const client = new WorkerClient(bridge);
    await expect(client.health()).rejects.toMatchObject({
      code: "internal.unexpected",
      message: "worker is not available",
    });
    expect(bridge.calls).toBe(1);
  });

  it("surfaces transport failures", async () => {
    const bridge: WorkerBridge = {
      isPreview: false,
      async request() {
        throw new Error("pipe closed");
      },
      async onEvent() {
        return () => undefined;
      },
    };
    const client = new WorkerClient(bridge);
    await expect(client.health()).rejects.toMatchObject({
      code: "transport.unavailable",
    });
  });
});
