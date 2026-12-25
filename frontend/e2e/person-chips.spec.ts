/* Person chips on the map (plan §6.4 "Filters"), and people in the lightbox. A group
 * of faces is named through the API first, after the project, since the desktop and
 * phone runs share the stack. */
import { expect, test, type APIRequestContext, type Page } from "@playwright/test";

import type { ClusterPage } from "../src/lib/people";
import { highlightedIds, mapState, pagePosition, waitUntilProcessed } from "./stack";

/** Name a group of one face, and return the person's items. */
async function namePerson(request: APIRequestContext, name: string): Promise<number[]> {
  const page = (await (
    await request.get("/api/faces/clusters?limit=200&faces=1")
  ).json()) as ClusterPage;
  const card = page.clusters.find((c) => c.size === 1);
  if (card === undefined) throw new Error("No group of one face left to name");
  const named = await request.post(`/api/faces/clusters/${String(card.id)}/name`, {
    data: { name },
  });
  expect(named.ok()).toBe(true);
  const person = ((await named.json()) as { person_id: number }).person_id;
  const items = await request.get(`/api/people/items?ids=${String(person)}`);
  return ((await items.json()) as { item_ids: number[] }).item_ids;
}

async function openMap(page: Page): Promise<void> {
  await page.goto("/");
  await expect.poll(async () => (await mapState(page)).visible.length).toBeGreaterThan(0);
}

test("choosing a person's chip lights just their items, and removing it lights all", async ({
  page,
  request,
}, info) => {
  await waitUntilProcessed(request);
  const name = `Chip ${info.project.name}`;
  const items = await namePerson(request, name);
  expect(items.length).toBeGreaterThan(0);
  await openMap(page);

  await page.getByRole("combobox", { name: "Add a person" }).selectOption({ label: name });

  const chip = page.getByRole("button", { name: `Remove ${name}` });
  await expect(chip).toBeVisible();
  await expect
    .poll(async () => [...(await highlightedIds(page))].sort())
    .toEqual([...items].sort());

  await chip.click();
  await expect(chip).toBeHidden();
  await expect.poll(() => highlightedIds(page)).toEqual([]);
});

test("a person in the lightbox opens their chip on the map", async ({ page, request }, info) => {
  await waitUntilProcessed(request);
  const name = `Lightbox ${info.project.name}`;
  const [item] = await namePerson(request, name);
  if (item === undefined) throw new Error("The person has no items");
  await openMap(page);
  await page.goto(`/?item=${String(item)}`);
  await expect(page.getByRole("dialog")).toBeVisible();
  await expect.poll(() => pagePosition(page, item)).not.toBeNull();

  const people = page.getByRole("region", { name: "People" });
  await people.getByRole("button", { name }).click();

  await expect(page.getByRole("dialog")).toBeHidden();
  await expect(page.getByRole("button", { name: `Remove ${name}` })).toBeVisible();
  await expect.poll(() => highlightedIds(page)).toEqual([item]);
});
