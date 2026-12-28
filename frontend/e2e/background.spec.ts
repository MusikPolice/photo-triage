/* Background faces hidden from the People page (#238). The fake face model's faces
 * are all large in their photos, so nothing is hidden on the E2E stack: the spec
 * hides two cards itself (`page.route`), as the cards endpoint would, and passes the
 * request for every card through. The rule itself is test_background_faces.py's. */
import { expect, test } from "@playwright/test";

import type { ClusterPage } from "../src/lib/people";
import { waitUntilProcessed } from "./stack";

test("hidden background faces are counted, and Show background faces lists them", async ({
  page,
  request,
}) => {
  await waitUntilProcessed(request);
  await page.route("**/api/faces/clusters?*", async (route) => {
    const response = await route.fetch();
    const body = (await response.json()) as ClusterPage;
    if (new URL(route.request().url()).searchParams.get("background") === "true") {
      return route.fulfill({ response, json: body });
    }
    // The last two cards are background faces.
    return route.fulfill({
      response,
      json: { ...body, clusters: body.clusters.slice(0, -2), total: body.total - 2, hidden: 2 },
    });
  });

  await page.goto("/people");
  const left = page.getByText(/groups? of faces to name/);
  await expect(page.getByText("2 groups of background faces hidden")).toBeVisible();
  const before = Number(((await left.textContent()) ?? "").trim().split(" ")[0]);

  await page.getByRole("button", { name: "Show background faces" }).click();

  await expect(page.getByRole("button", { name: "Hide background faces" })).toBeVisible();
  await expect(page.getByText(/of background faces hidden/)).toBeHidden();
  await expect
    .poll(async () => Number(((await left.textContent()) ?? "").trim().split(" ")[0]))
    .toBe(before + 2);

  await page.getByRole("button", { name: "Hide background faces" }).click();
  await expect(page.getByText("2 groups of background faces hidden")).toBeVisible();
});
