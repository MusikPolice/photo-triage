import { expect, test } from "@playwright/test";

import { formatTakenAt, itemFromSearch, type ItemDetails, type Neighbours } from "../src/lib/item";
import { activity, mapDetail, mapState, waitUntilProcessed, type MapHook } from "./stack";

test("tapping an item opens it in the lightbox, with its date", async ({
  page,
  request,
  isMobile,
}) => {
  await waitUntilProcessed(request);
  await page.goto("/");
  await expect.poll(async () => (await mapState(page)).visible.length).toBeGreaterThan(0);

  // An item with a date, to tap.
  let target: ItemDetails | null = null;
  for (const id of (await mapState(page)).visible) {
    const item = (await (await request.get(`/api/items/${String(id)}`)).json()) as ItemDetails;
    if (item.taken_at_local !== null && item.media_type === "photo") {
      target = item;
      break;
    }
  }
  if (target === null) throw new Error("No dated photo on the map");
  const id = target.id;
  const at = await page.evaluate(
    (itemId) =>
      (window as unknown as { __photoTriageMap: MapHook }).__photoTriageMap.pagePosition(itemId),
    id,
  );
  if (at === null) throw new Error(`Item ${String(id)} isn't on the map`);

  if (isMobile) await page.touchscreen.tap(at[0], at[1]);
  else await page.mouse.click(at[0], at[1]);

  const lightbox = page.getByRole("dialog");
  await expect(lightbox).toBeVisible();
  // Another item may sit under the same spot: check the one that opened.
  const opened = itemFromSearch(new URL(page.url()).search);
  expect(opened).not.toBeNull();
  const shown = (await (await request.get(`/api/items/${String(opened)}`)).json()) as ItemDetails;
  const date =
    shown.taken_at_local === null
      ? "Unknown date"
      : formatTakenAt(shown.taken_at_local, {
          locale: await page.evaluate(() => navigator.language),
        });
  await expect(lightbox.getByRole("heading", { level: 2 })).toHaveText(date);
  await expect(lightbox.locator(".media img")).toHaveJSProperty("complete", true);
  expect(
    await lightbox.locator(".media img").evaluate((img: HTMLImageElement) => img.naturalWidth),
  ).toBe(shown.width);

  // A reload reopens it; the back button closes it.
  await page.reload();
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.goBack();
  await expect(page.getByRole("dialog")).toBeHidden();
  expect(new URL(page.url()).search).toBe("");
});

const THUMBNAIL_OFFSET_PX = 14;
/** How far apart two items must be for neither thumbnail (48 px on its long side) to
 * reach the point tapped on the other. */
const CLEAR_PX = 48 + THUMBNAIL_OFFSET_PX;

test("tapping a thumbnail opens its item", async ({ page, request, isMobile }) => {
  const done = await waitUntilProcessed(request);
  await expect
    .poll(async () => (await activity(request)).atlas_version, { timeout: 60_000 })
    .toBe(done.layout_version);
  await page.goto("/");
  await expect.poll(async () => (await mapDetail(page)).atlasVersion).toBe(done.layout_version);
  if ((await mapDetail(page)).detail !== "thumbnails") {
    const box = await page.locator(".map canvas").boundingBox();
    if (box === null) throw new Error("No map canvas");
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await page.mouse.wheel(0, -400);
  }
  await expect.poll(async () => (await mapDetail(page)).detail).toBe("thumbnails");
  // Thumbnails are drawn once their sheet has loaded.
  await expect.poll(async () => (await mapDetail(page)).sheets).toEqual([0]);
  await expect.poll(async () => (await mapDetail(page)).loaded).toBe(true);

  // An item whose thumbnail is at least 36 px both ways, to tap off its centre, and
  // that no other item's thumbnail reaches: one drawn over it would take the tap
  // (#241, where the layout put a neighbour there on CI's phone run).
  const visible = (await mapState(page)).visible;
  const positions = await page.evaluate(
    (ids) =>
      ids.map((itemId) =>
        (window as unknown as { __photoTriageMap: MapHook }).__photoTriageMap.pagePosition(itemId),
      ),
    visible,
  );
  const crowded = (index: number): boolean => {
    const here = positions[index];
    if (here === null || here === undefined) return true;
    return positions.some(
      (other, n) =>
        n !== index &&
        other !== null &&
        Math.abs(other[0] - here[0]) < CLEAR_PX &&
        Math.abs(other[1] - here[1]) < CLEAR_PX,
    );
  };
  let id: number | null = null;
  for (const [index, candidate] of visible.entries()) {
    if (crowded(index)) continue;
    const item = (await (
      await request.get(`/api/items/${String(candidate)}`)
    ).json()) as ItemDetails;
    if (item.width !== null && item.height !== null) {
      const ratio = Math.min(item.width, item.height) / Math.max(item.width, item.height);
      if (ratio >= 0.75) {
        id = candidate;
        break;
      }
    }
  }
  if (id === null) throw new Error("No item near 4:3, clear of the others, on the map");
  const at = await page.evaluate(
    (itemId) =>
      (window as unknown as { __photoTriageMap: MapHook }).__photoTriageMap.pagePosition(itemId),
    id,
  );
  if (at === null) throw new Error(`Item ${String(id)} isn't on the map`);
  // Off its centre, within the thumbnail (48 px on its long side) but out of reach
  // of the dot under it, so it's the thumbnail that's tapped.
  const [x, y] = [at[0] + THUMBNAIL_OFFSET_PX, at[1] + THUMBNAIL_OFFSET_PX];
  if (isMobile) await page.touchscreen.tap(x, y);
  else await page.mouse.click(x, y);

  await expect(page.getByRole("dialog")).toBeVisible();
  // A thumbnail's pick is an index into its sheet's points: it must map back to
  // the item tapped.
  expect(itemFromSearch(new URL(page.url()).search)).toBe(id);
});

test("opening a similar item moves the lightbox and the map to it", async ({ page, request }) => {
  await waitUntilProcessed(request);
  await page.goto("/");
  await expect.poll(async () => (await mapState(page)).visible.length).toBeGreaterThan(0);
  const [first] = (await mapState(page)).visible;
  if (first === undefined) throw new Error("Nothing on the map");
  await page.goto(`/?item=${String(first)}`);

  const lightbox = page.getByRole("dialog");
  const strip = lightbox.getByRole("region", { name: "Similar" });
  const neighbours = (await (
    await request.get(`/api/items/${String(first)}/neighbours?limit=12`)
  ).json()) as Neighbours;
  const [next] = neighbours.items;
  if (next === undefined) throw new Error(`Item ${String(first)} has no neighbours`);
  await strip.getByRole("button", { name: `Similar ${next.media_type} 1`, exact: true }).click();

  // The lightbox shows it, at its own URL.
  await expect.poll(() => itemFromSearch(new URL(page.url()).search)).toBe(next.id);
  const shown = (await (await request.get(`/api/items/${String(next.id)}`)).json()) as ItemDetails;
  await expect(lightbox).toHaveAccessibleName(shown.path.split("/").at(-1) ?? "");

  // The map, behind it, flies to it: it ends up at the centre.
  const box = await page.locator(".map canvas").boundingBox();
  if (box === null) throw new Error("No map canvas");
  const centre = [box.x + box.width / 2, box.y + box.height / 2];
  await expect
    .poll(async () => {
      const at = await page.evaluate(
        (itemId) =>
          (window as unknown as { __photoTriageMap: MapHook }).__photoTriageMap.pagePosition(
            itemId,
          ),
        next.id,
      );
      return at === null
        ? Infinity
        : Math.hypot(at[0] - (centre[0] ?? 0), at[1] - (centre[1] ?? 0));
    })
    .toBeLessThan(1);
});

test("the lightbox lists the item's tags, from the file and added since", async ({
  page,
  request,
}) => {
  await waitUntilProcessed(request);
  await page.goto("/");
  await expect.poll(async () => (await mapState(page)).visible.length).toBeGreaterThan(0);
  let target: ItemDetails | null = null;
  for (const id of (await mapState(page)).visible) {
    const item = (await (await request.get(`/api/items/${String(id)}`)).json()) as ItemDetails;
    if (item.path === "metadata/keywords.jpg") {
      target = item;
      break;
    }
  }
  if (target === null) throw new Error("metadata/keywords.jpg isn't on the map");
  expect(target.tags.length).toBeGreaterThan(0);
  const id = target.id;
  const change = (action: "add" | "remove") =>
    request.post("/api/tags", { data: { item_ids: [id], tag: "e2e tag", action } });

  await page.goto(`/?item=${String(id)}`);
  const tags = page.getByRole("dialog").getByRole("region", { name: "Tags" });
  await expect(tags.getByRole("listitem")).toHaveText(target.tags);

  expect((await change("add")).ok()).toBe(true);
  try {
    await page.reload();
    await expect(tags.getByRole("listitem").filter({ hasText: "e2e tag" })).toBeVisible();
  } finally {
    expect((await change("remove")).ok()).toBe(true);
  }
});
