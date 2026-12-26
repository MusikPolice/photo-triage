/* Helpers for the end-to-end tests: the stack's API, read as the page reads it. */
import { expect, test, type APIRequestContext, type Page } from "@playwright/test";

import type { Activity } from "../src/lib/api";
import { insidePolygon, type Vertex } from "../src/lib/lasso";

/** How long the worker may take over the tier-1 fixtures, layout included. */
export const PROCESSED_TIMEOUT_MS = 180_000;

export async function activity(request: APIRequestContext): Promise<Activity> {
  const response = await request.get("/api/activity");
  expect(response.ok()).toBe(true);
  return (await response.json()) as Activity;
}

/** Whether every stage has no work left, and the layout has been fitted. */
export function processed(current: Activity): boolean {
  const idle = current.stages.every((s) => s.pending + s.running + s.errored === 0);
  return idle && current.layout_version !== null;
}

/** Wait until the worker has processed the library, and return the activity then.
 * Whichever spec runs first on a fresh stack waits for all of it, so the wait is
 * added to that test's time limit. */
export async function waitUntilProcessed(request: APIRequestContext): Promise<Activity> {
  test.setTimeout(test.info().timeout + PROCESSED_TIMEOUT_MS);
  await expect
    .poll(async () => processed(await activity(request)), {
      timeout: PROCESSED_TIMEOUT_MS,
      intervals: [1000],
    })
    .toBe(true);
  return activity(request);
}

/** The map's test hook (LibraryMap.svelte, dev-reference §3). */
export interface MapHook {
  version: number | null;
  colourBy: string;
  /** An item's dot colour by the colour-by overlay, before dimming. */
  colourOf(itemId: number): [number, number, number] | null;
  zoom: number | null;
  atlasVersion: number | null;
  detail: "dots" | "thumbnails";
  sheets: number[];
  loaded: boolean;
  visibleIds(): number[];
  highlightedIds(): number[];
  lassoAvailable: boolean;
  selectedIds(): number[];
  pagePosition(itemId: number): [number, number] | null;
}

/** The items a search highlights on the map, best first. */
export async function highlightedIds(page: Page): Promise<number[]> {
  return page.evaluate(() => {
    const hook = (window as unknown as { __photoTriageMap?: MapHook }).__photoTriageMap;
    return hook === undefined ? [] : hook.highlightedIds();
  });
}

/** Where an item is on the page, or null if it isn't on the map. */
export async function pagePosition(page: Page, itemId: number): Promise<[number, number] | null> {
  return page.evaluate(
    (id) => (window as unknown as { __photoTriageMap: MapHook }).__photoTriageMap.pagePosition(id),
    itemId,
  );
}

/** How the map is drawn: dots or thumbnails, from which atlas sheets, and whether
 * every layer has what it draws (a sheet's image loads after its layer is made). */
export async function mapDetail(page: Page): Promise<{
  atlasVersion: number | null;
  detail: string | null;
  sheets: number[];
  loaded: boolean;
}> {
  return page.evaluate(() => {
    const hook = (window as unknown as { __photoTriageMap?: MapHook }).__photoTriageMap;
    if (hook === undefined) return { atlasVersion: null, detail: null, sheets: [], loaded: false };
    return {
      atlasVersion: hook.atlasVersion,
      detail: hook.detail,
      sheets: hook.sheets,
      loaded: hook.loaded,
    };
  });
}

export async function mapState(
  page: Page,
): Promise<{ version: number | null; zoom: number | null; visible: number[] }> {
  return page.evaluate(() => {
    const hook = (window as unknown as { __photoTriageMap?: MapHook }).__photoTriageMap;
    if (hook === undefined) return { version: null, zoom: null, visible: [] };
    return { version: hook.version, zoom: hook.zoom, visible: hook.visibleIds() };
  });
}

/** Lasso the map below the panels, as a concave outline with a notch cut into its
 * top, and return what the hook's positions say it holds. */
export async function lassoBelowPanels(page: Page): Promise<number[]> {
  await page.getByRole("button", { name: "Lasso" }).click();
  await expect(page.getByRole("button", { name: "Lasso" })).toHaveAttribute("aria-pressed", "true");
  const map = await page.locator(".map").boundingBox();
  const panel = await page.locator(".panel").boundingBox();
  if (map === null || panel === null) throw new Error("No map");
  const [left, right] = [map.x + 10, map.x + map.width - 10];
  const top = panel.y + panel.height + 10;
  const bottom = map.y + map.height - 10;
  const middle = (left + right) / 2;
  const outline: Vertex[] = [
    [left, top],
    [middle - 40, top],
    [middle, (top + bottom) / 2],
    [middle + 40, top],
    [right, top],
    [right, bottom],
    [left, bottom],
  ];

  const inside: number[] = [];
  for (const id of (await mapState(page)).visible) {
    const at = await pagePosition(page, id);
    if (at !== null && insidePolygon(at[0], at[1], outline)) inside.push(id);
  }
  expect(inside.length).toBeGreaterThan(0);

  const [start, ...rest] = outline;
  if (start === undefined) throw new Error("No outline");
  await page.mouse.move(...start);
  await page.mouse.down();
  for (const [x, y] of [...rest, start]) await page.mouse.move(x, y, { steps: 8 });
  await page.mouse.up();
  return inside.sort((a, b) => a - b);
}
