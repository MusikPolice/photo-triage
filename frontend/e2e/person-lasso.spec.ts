/* Assigning a person from the lasso (plan §6.4 "Lasso select → bulk actions"),
 * desktop only. It runs after the People specs, since it names faces they'd count. */
import { expect, test } from "@playwright/test";

import type { ClusterPage, PersonSummary } from "../src/lib/people";
import { lassoBelowPanels, mapState, waitUntilProcessed } from "./stack";

test("lassoed items are assigned a person, and the count says how many", async ({
  page,
  request,
  isMobile,
}) => {
  test.skip(isMobile, "The lasso is for desktop");
  await waitUntilProcessed(request);
  // Someone to assign: a group of faces named through the API.
  const cards = (await (
    await request.get("/api/faces/clusters?limit=200&faces=1")
  ).json()) as ClusterPage;
  const card = cards.clusters.find((c) => c.size === 1);
  if (card === undefined) throw new Error("No group of one face left to name");
  const name = "Lassoed Person";
  const named = await request.post(`/api/faces/clusters/${String(card.id)}/name`, {
    data: { name },
  });
  const personId = ((await named.json()) as { person_id: number }).person_id;
  const before = (
    (await (await request.get(`/api/people/${String(personId)}`)).json()) as PersonSummary
  ).face_count;

  await page.goto("/");
  await expect.poll(async () => (await mapState(page)).visible.length).toBeGreaterThan(0);
  const inside = await lassoBelowPanels(page);
  const bar = page.getByRole("toolbar", { name: "Selection" });
  await bar.getByRole("combobox", { name: "Assign to a person" }).selectOption({ label: name });

  const status = bar.getByRole("status");
  await expect(status).toContainText(`Assigned ${name} to`);
  const text = (await status.textContent()) ?? "";
  const assigned = Number(/to (\d+) items?\./.exec(text)?.[1]);
  const skipped = Number(/(\d+) skipped/.exec(text)?.[1] ?? "0");
  expect(assigned + skipped).toBe(inside.length);
  expect(assigned).toBeGreaterThan(0);
  const after = (
    (await (await request.get(`/api/people/${String(personId)}`)).json()) as PersonSummary
  ).face_count;
  // At least those: the assignment queues recognition, which can give the person
  // more faces like them (the fake model's video frames are identical) meanwhile.
  expect(after - before).toBeGreaterThanOrEqual(assigned);
});
