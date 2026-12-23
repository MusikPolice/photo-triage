import { expect, test } from "@playwright/test";

import type { ItemDetails } from "../src/lib/item";
import { activity, mapDetail, mapState, waitUntilProcessed, type MapHook } from "./stack";

test("the map shows one point per embedded fixture", async ({ page, request }) => {
  const done = await waitUntilProcessed(request);
  const clip = done.stages.find((s) => s.stage === "clip");
  expect(clip?.done).toBeGreaterThan(0);

  await page.goto("/");

  await expect.poll(async () => (await mapState(page)).version).toBe(done.layout_version);
  const state = await mapState(page);
  // The first view fits every point.
  expect(state.visible).toHaveLength(clip?.done ?? -1);
  expect(new Set(state.visible).size).toBe(state.visible.length);
  expect(state.zoom).not.toBeNull();
});

test("zoomed in, the map draws thumbnails from the atlas sheets", async ({ page, request }) => {
  const done = await waitUntilProcessed(request);
  // The atlases are drawn after each layout fit.
  await expect
    .poll(async () => (await activity(request)).atlas_version, { timeout: 60_000 })
    .toBe(done.layout_version);
  const sheet = page.waitForResponse(
    (response) => /\/api\/map\/atlases\/\d+\/\d+\.jpg$/.test(response.url()) && response.ok(),
  );

  await page.goto("/");
  await expect.poll(async () => (await mapDetail(page)).atlasVersion).toBe(done.layout_version);
  const before = (await mapState(page)).zoom ?? 0;
  const box = await page.locator(".map canvas").boundingBox();
  if (box === null) throw new Error("No map canvas");
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.wheel(0, -400);

  await expect.poll(async () => (await mapState(page)).zoom ?? 0).toBeGreaterThan(before);
  await expect.poll(async () => (await mapDetail(page)).detail).toBe("thumbnails");
  // The tier-1 library fits on one sheet.
  await expect.poll(async () => (await mapDetail(page)).sheets).toEqual([0]);
  expect((await sheet).headers()["content-type"]).toBe("image/jpeg");
});

test("colouring by Quality shades each point by its composite score", async ({ page, request }) => {
  await waitUntilProcessed(request);
  await page.emulateMedia({ colorScheme: "light" });
  await page.goto("/");
  await expect.poll(async () => (await mapState(page)).visible.length).toBeGreaterThan(0);

  // The best and the worst scored items on the map.
  const scored: { id: number; composite: number }[] = [];
  for (const id of (await mapState(page)).visible) {
    const item = (await (await request.get(`/api/items/${String(id)}`)).json()) as ItemDetails;
    if (item.quality.composite !== null) scored.push({ id, composite: item.quality.composite });
  }
  scored.sort((a, b) => a.composite - b.composite);
  const worst = scored[0];
  const best = scored.at(-1);
  if (worst === undefined || best === undefined || best.composite - worst.composite < 0.1) {
    throw new Error("The fixtures should span a range of scores");
  }

  // The radios are styled labels: click the label, in the panel's Colour group.
  await page.getByRole("group", { name: "Colour" }).getByText("Quality", { exact: true }).click();

  const colourOf = (id: number) =>
    page.evaluate(
      (itemId) =>
        (window as unknown as { __photoTriageMap: MapHook }).__photoTriageMap.colourOf(itemId),
      id,
    );
  await expect
    .poll(() =>
      page.evaluate(
        () => (window as unknown as { __photoTriageMap: MapHook }).__photoTriageMap.colourBy,
      ),
    )
    .toBe("quality");
  const low = await colourOf(worst.id);
  const high = await colourOf(best.id);
  if (low === null || high === null) throw new Error("No colours");
  // On the light theme the ramp darkens toward the best score.
  const lightness = (rgb: [number, number, number]) => rgb[0] + rgb[1] + rgb[2];
  expect(lightness(low)).toBeGreaterThan(lightness(high));
  await expect(page.getByLabel("Legend")).toContainText("Low");
  await expect(page.getByLabel("Legend")).toContainText("High");
});
