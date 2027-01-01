import { describe, expect, it, vi } from "vitest";

import {
  addMachine,
  getMachines,
  machineState,
  revokeMachine,
  type MachineInfo,
} from "../src/lib/machines";

const machine = (fields: Partial<MachineInfo>): MachineInfo => ({
  id: 1,
  name: "Desktop",
  state: "free",
  busy_reason: null,
  gpu: null,
  agent_version: null,
  last_seen_at: "2027-01-01T12:00:00Z",
  photos_per_min: 0,
  ...fields,
});

describe("machineState", () => {
  it.each([
    [{ state: "tagging", photos_per_min: 18 }, "Tagging · 18/min"],
    [{ state: "free" }, "Free"],
    [{ state: "busy", busy_reason: "A game is using the GPU" }, "Busy: A game is using the GPU"],
    [{ state: "busy", photos_per_min: 2.5 }, "Busy · 2.5/min"],
    [{ state: "not seen" }, "Not seen lately"],
    [{ state: "not seen", last_seen_at: null }, "Not connected yet"],
  ] as const)("%j reads %j", (fields, text) => {
    expect(machineState(machine(fields))).toBe(text);
  });
});

describe("the machines client", () => {
  it("lists, adds and revokes", async () => {
    const fetchFn = vi.fn<typeof fetch>(() => Promise.resolve(Response.json({ machines: [] })));
    await getMachines(fetchFn);
    await addMachine("Desktop", fetchFn);
    await revokeMachine(3, fetchFn);
    const [list, add, revoke] = fetchFn.mock.calls;
    expect(list?.[0]).toBe("/api/machines");
    expect(add?.[0]).toBe("/api/machines");
    expect(JSON.parse(add?.[1]?.body as string)).toEqual({ name: "Desktop" });
    expect(revoke?.[0]).toBe("/api/machines/3/revoke");
  });
});
