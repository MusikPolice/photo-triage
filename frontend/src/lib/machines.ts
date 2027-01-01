/** Other machines that take tagging work from the NUC (plan §6.6, #277): adding one
 * with a key, listing them, and revoking one. */

import { getJson, postJson } from "./api";
import type { components } from "./api-types";
import { formatRate } from "./format";

export type MachineInfo = components["schemas"]["MachineInfo"];
export type Machines = components["schemas"]["Machines"];
export type MachineAdded = components["schemas"]["MachineAdded"];

export function getMachines(fetchFn: typeof fetch = fetch): Promise<Machines> {
  return getJson<Machines>("/machines", fetchFn);
}

export function addMachine(name: string, fetchFn: typeof fetch = fetch): Promise<MachineAdded> {
  return postJson<MachineAdded>("/machines", fetchFn, { name });
}

export function revokeMachine(id: number, fetchFn: typeof fetch = fetch): Promise<Machines> {
  return postJson<Machines>(`/machines/${String(id)}/revoke`, fetchFn);
}

/** What a machine is doing, for people: "Tagging · 18/min", "Busy: A game is using
 * the GPU", "Free", or "Not seen lately". */
export function machineState(machine: MachineInfo): string {
  const pace = machine.photos_per_min > 0 ? ` · ${formatRate(machine.photos_per_min)}` : "";
  switch (machine.state) {
    case "tagging":
      return `Tagging${pace}`;
    case "free":
      return `Free${pace}`;
    case "busy":
      return `Busy${machine.busy_reason ? `: ${machine.busy_reason}` : ""}${pace}`;
    case "not seen":
      return machine.last_seen_at === null ? "Not connected yet" : "Not seen lately";
  }
}
