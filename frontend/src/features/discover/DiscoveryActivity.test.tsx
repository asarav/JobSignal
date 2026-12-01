import { act, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resetDiscoveryStatusForTests } from "../../hooks/useDiscoveryStatus";
import { DiscoveryActivity } from "./DiscoveryActivity";

const mocks = vi.hoisted(() => ({
  getDiscoveryStatus: vi.fn(),
  onEvent: vi.fn(),
}));

vi.mock("../../services/workerClient", () => ({
  workerClient: {
    isPreview: false,
    getDiscoveryStatus: mocks.getDiscoveryStatus,
    onEvent: mocks.onEvent,
  },
}));

beforeEach(() => {
  resetDiscoveryStatusForTests();
  vi.clearAllMocks();
  mocks.onEvent.mockResolvedValue(() => undefined);
});

afterEach(() => {
  resetDiscoveryStatusForTests();
});

describe("DiscoveryActivity status failures", () => {
  it("surfaces a timed-out status poll instead of hiding it", async () => {
    // The live symptom: the worker answered every status request with
    // "worker request timed out" and the shell looked like it was still
    // checking, with nothing on screen explaining why.
    mocks.getDiscoveryStatus.mockRejectedValue(
      new Error("worker request timed out"),
    );

    render(
      <MemoryRouter>
        <DiscoveryActivity />
      </MemoryRouter>,
    );

    expect(
      await screen.findByText(/Status unavailable: worker request timed out/),
    ).toBeTruthy();
  });

  it("clears the failure banner once a poll answers", async () => {
    mocks.getDiscoveryStatus.mockRejectedValueOnce(
      new Error("worker request timed out"),
    );

    render(
      <MemoryRouter>
        <DiscoveryActivity />
      </MemoryRouter>,
    );
    expect(
      await screen.findByText(/Status unavailable: worker request timed out/),
    ).toBeTruthy();

    mocks.getDiscoveryStatus.mockResolvedValue({
      running: false,
      sources: 1,
      enabled_sources: 1,
      postings_found: 3,
    });
    const { refreshDiscoveryStatus } = await import(
      "../../hooks/useDiscoveryStatus"
    );
    await act(async () => {
      await refreshDiscoveryStatus();
    });

    expect(screen.queryByText(/Status unavailable/)).toBeNull();
    expect(await screen.findByText(/Discovery idle · 1 board/)).toBeTruthy();
  });
});
