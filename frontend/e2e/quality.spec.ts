import { expect, test, type APIRequestContext, type Page } from "@playwright/test";

import type { components } from "../src/lib/api-types";
import type { ItemDetails } from "../src/lib/item";
import type { QualityNext } from "../src/lib/quality";
import { waitUntilProcessed } from "./stack";

type WriteLog = components["schemas"]["WriteLog"];
type TrashPage = components["schemas"]["TrashPage"];

/** The item the page shows, from its picture's or video's address. */
async function shownId(page: Page): Promise<number> {
  const src = await page.locator(".media img, .media video").first().getAttribute("src");
  const id = /\/api\/items\/(\d+)\//.exec(src ?? "")?.[1];
  if (id === undefined) throw new Error(`No item shown (src ${String(src)})`);
  return Number(id);
}

async function trashedIds(request: APIRequestContext): Promise<number[]> {
  const trash = (await (await request.get("/api/trash")).json()) as TrashPage;
  return trash.items.map((i) => i.id);
}

/** Each project reviews the worst item, and leaves it as it found it: both decisions
 * are undone, so the item is back in the queue for the next. */
test("a flagged item kept, deleted, and each undone", async ({ page, request, isMobile }) => {
  await waitUntilProcessed(request);
  await page.goto("/");
  await page.getByRole("link", { name: "Quality" }).click();
  await expect(page.getByRole("heading", { name: "Quality" })).toBeVisible();
  await expect(page.getByText(/\d+ left to review/)).toBeVisible();

  const shown = page.getByRole("article");
  await expect(shown).toBeVisible();
  const id = await shownId(page);
  const item = (await (await request.get(`/api/items/${String(id)}`)).json()) as ItemDetails;
  const name = item.path.split("/").at(-1) ?? item.path;
  await expect(shown).toHaveAccessibleName(name);
  // Why it's flagged, as the API words it.
  expect(item.quality.reasons.length).toBeGreaterThan(0);
  const reasons = page.getByRole("list", { name: "Why it's flagged" }).getByRole("listitem");
  await expect(reasons).toHaveText(
    item.quality.reasons.map((r) => r.charAt(0).toUpperCase() + r.slice(1)),
  );
  const thisItem = page.getByRole("article", { name, exact: true });

  // Keep: the next item comes up, and the marker write is queued.
  await page.getByRole("button", { name: "Keep", exact: true }).click();
  await expect(page.getByRole("status")).toContainText(`Kept ${name}.`);
  await expect(thisItem).toBeHidden();
  const log = (await (await request.get("/api/metadata-writes")).json()) as WriteLog;
  const marker = log.items.find((w) => w.item_id === id);
  expect(marker?.fields).toEqual({ reviewed: expect.arrayContaining(["quality"]) as unknown });

  // Undo brings it back, as the worst.
  await page.getByRole("button", { name: "Undo" }).click();
  await expect(page.getByRole("status")).toContainText(`Brought back ${name}.`);
  await expect(thisItem).toBeVisible();

  // Delete moves it to the trash; Undo restores it. By keyboard on a desktop.
  if (isMobile) await page.getByRole("button", { name: "Delete", exact: true }).click();
  else await page.keyboard.press("d");
  await expect(page.getByRole("status")).toContainText(`Moved ${name} to the trash.`);
  await expect(thisItem).toBeHidden();
  expect(await trashedIds(request)).toContain(id);

  if (isMobile) await page.getByRole("button", { name: "Undo" }).click();
  else await page.keyboard.press("u");
  await expect(page.getByRole("status")).toContainText(`Brought back ${name}.`);
  await expect(thisItem).toBeVisible();
  expect(await trashedIds(request)).not.toContain(id);

  // Leaving lets the item go, for the next project.
  await page.getByRole("link", { name: "photo-triage" }).click();
  await expect(page.getByRole("heading", { name: "Quality" })).toBeHidden();
});

test("an empty queue says so", async ({ page }) => {
  // The stack's fixtures are flagged, so the queue is emptied here.
  const empty: QualityNext = { item: null, lease_expires_at: null, remaining: 0 };
  await page.route("**/api/quality/next", (route) => route.fulfill({ json: empty }));
  await page.goto("/quality");
  await expect(page.getByText("Nothing to review")).toBeVisible();
  await expect(page.getByText(/left to review/)).toBeHidden();
});

test("a flagged video plays in place", async ({ page, request }) => {
  await waitUntilProcessed(request);
  let video: ItemDetails | null = null;
  for (let id = 1; id <= 100 && video === null; id++) {
    const response = await request.get(`/api/items/${String(id)}`);
    if (!response.ok()) continue;
    const item = (await response.json()) as ItemDetails;
    if (item.path === "video/clip.mp4") video = item;
  }
  if (video === null) throw new Error("video/clip.mp4 isn't in the library");
  // Whether the fixture video is flagged depends on its scores: it's put first here.
  const next: QualityNext = {
    item: {
      id: video.id,
      media_type: "video",
      path: video.path,
      width: video.width,
      height: video.height,
      taken_at_local: video.taken_at_local,
      damaged: false,
      thumbnail_url: `/api/items/${String(video.id)}/thumbnail?size=400`,
      view_url: `/api/items/${String(video.id)}/view`,
      quality: { ...video.quality, flagged: true, reasons: ["blurry"] },
    },
    lease_expires_at: null,
    remaining: 1,
  };
  await page.route("**/api/quality/next", (route) => route.fulfill({ json: next }));
  await page.goto("/quality");

  const player = page.locator(".media video");
  await expect(player).toBeVisible();
  await expect(player).toHaveAttribute("controls", "");
  await player.evaluate((v: HTMLVideoElement) => {
    v.muted = true;
    return v.play();
  });
  await expect
    .poll(() => player.evaluate((v: HTMLVideoElement) => v.currentTime))
    .toBeGreaterThan(0);
  expect(new URL(page.url()).pathname).toBe("/quality");
});

/** The count the page shows: "N left to review", or 0 for an empty queue. */
async function leftToReview(page: Page): Promise<number> {
  const left = page.getByText(/\d+ left to review/);
  const empty = page.getByText("Nothing to review");
  await expect(left.or(empty)).toBeVisible();
  if (await empty.isVisible()) return 0;
  return Number(/(\d+)/.exec(await left.innerText())?.[1]);
}

async function previewed(page: Page): Promise<number> {
  const count = page.getByRole("region", { name: "Preview" }).getByText(/would be flagged/);
  await expect(count).toBeVisible();
  return Number(/(\d+)/.exec(await count.innerText())?.[1]);
}

test("the Tune panel previews a threshold, and Save and Reset change the queue", async ({
  page,
  request,
}) => {
  await waitUntilProcessed(request);
  try {
    await page.goto("/quality");
    const before = await leftToReview(page);
    expect(before).toBeGreaterThan(0);
    await page.getByText("Tune", { exact: true }).click();
    await expect.poll(() => previewed(page)).toBe(before);

    // Flag only what's damaged: nothing scores below 0, nor is junk above 1.
    await page.getByLabel("Quality below").fill("0");
    await page.getByLabel("Junk above").fill("1");
    await expect.poll(() => previewed(page)).toBeLessThan(before);
    const strict = await previewed(page);
    await expect(page.getByText(/\d+ left to review/)).toHaveText(
      `${String(before)} left to review`,
    );

    await page.getByRole("button", { name: "Save" }).click();
    await expect(page.getByText("Saved by anonymous.")).toBeVisible();
    await expect.poll(() => leftToReview(page)).toBe(strict);

    await page.getByRole("button", { name: "Reset" }).click();
    await expect(page.getByText("Using the defaults from the environment.")).toBeVisible();
    await expect.poll(() => leftToReview(page)).toBe(before);
  } finally {
    // The specs after this one see the defaults, pass or fail.
    expect((await request.delete("/api/quality/settings")).ok()).toBe(true);
  }
});
