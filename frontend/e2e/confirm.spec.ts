/* The confirmation queue's page (plan §6.9 step 4): answer, then undo. The fake face
 * model's vectors are random, so recognition never finds a borderline face in the
 * E2E stack: the queue's endpoints are answered here instead (`page.route`), over
 * real faces, whose crops load. The backend's side is in test_confirm.py. */
import { expect, test, type Page, type Route } from "@playwright/test";

import type { ClusterPage } from "../src/lib/people";
import { waitUntilProcessed } from "./stack";

interface Asked {
  face: number;
  name: string;
}

/** Answer the queue's requests from a list of faces to ask about. */
async function fakeQueue(page: Page, asked: Asked[]): Promise<void> {
  const answered = new Map<number, number>(); // answer id -> face
  let nextId = 1;
  const waiting = () => asked.filter((a) => ![...answered.values()].includes(a.face));
  const json = (route: Route, body: unknown) => route.fulfill({ json: body });
  await page.route("**/api/faces/confirm/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    if (path.endsWith("/count")) return json(route, { count: waiting().length });
    if (path.endsWith("/next")) {
      const [first] = waiting();
      return json(route, {
        item:
          first === undefined
            ? null
            : {
                face_id: first.face,
                person: { id: 1, name: first.name },
                similarity: 0.35,
                person_face_ids: [],
              },
        lease_expires_at: null,
        remaining: waiting().length,
      });
    }
    if (path.endsWith("/answer")) {
      const face = Number(path.split("/").at(-2));
      answered.set(nextId, face);
      const body = route.request().postDataJSON() as { name?: string };
      return json(route, {
        confirmation_id: nextId++,
        named: body.name === undefined ? null : { id: 2, name: body.name },
      });
    }
    if (path.endsWith("/undo")) {
      const id = Number(path.split("/").at(-2));
      const face = answered.get(id);
      answered.delete(id);
      return json(route, { face_id: face });
    }
    return route.fulfill({ status: 204 });
  });
}

test("answering moves on to the next face, and undo brings it back", async ({ page, request }) => {
  await waitUntilProcessed(request);
  const cards = (await (
    await request.get("/api/faces/clusters?limit=2&faces=1")
  ).json()) as ClusterPage;
  const [first, second] = cards.clusters.map((c) => c.face_ids[0] ?? 0);
  if (first === undefined || second === undefined) throw new Error("Too few faces");
  await fakeQueue(page, [
    { face: first, name: "Alex Fake" },
    { face: second, name: "Bo Fake" },
  ]);

  await page.goto("/people");
  await page.getByRole("link", { name: "2 faces to confirm" }).click();
  await expect(page.getByRole("heading", { name: "Is this Alex Fake?" })).toBeVisible();
  await expect(page.getByRole("img", { name: "The face asked about" })).toHaveJSProperty(
    "complete",
    true,
  );

  await page.getByRole("button", { name: /^Yes/ }).click();

  await expect(page.getByRole("status")).toContainText("Named Alex Fake.");
  await expect(page.getByRole("heading", { name: "Is this Bo Fake?" })).toBeVisible();
  await expect(page.getByText("1 face to confirm")).toBeVisible();

  await page.getByRole("status").getByRole("button", { name: "Undo" }).click();

  await expect(page.getByRole("status")).toContainText("Undone.");
  await expect(page.getByRole("heading", { name: "Is this Alex Fake?" })).toBeVisible();
  await expect(page.getByText("2 faces to confirm")).toBeVisible();
});

test("No, it's… names who the face is instead, and undo takes it back", async ({
  page,
  request,
}, info) => {
  // #233.
  await waitUntilProcessed(request);
  const cards = (await (
    await request.get("/api/faces/clusters?limit=2&faces=1")
  ).json()) as ClusterPage;
  const [first, second] = cards.clusters.map((c) => c.face_ids[0] ?? 0);
  if (first === undefined || second === undefined) throw new Error("Too few faces");
  await fakeQueue(page, [
    { face: first, name: "Alex Fake" },
    { face: second, name: "Bo Fake" },
  ]);

  await page.goto("/people/confirm");
  await expect(page.getByRole("heading", { name: "Is this Alex Fake?" })).toBeVisible();
  if (info.project.name === "desktop") await page.keyboard.press("o");
  else await page.getByRole("button", { name: /^No, it's/ }).click();
  const field = page.getByRole("combobox", { name: "Who is it?" });
  await expect(field).toBeFocused();
  // Typing o in the field is a letter, not the shortcut.
  await field.fill("Cleo Fake");
  await page.getByRole("button", { name: "Name", exact: true }).click();

  await expect(page.getByRole("status")).toContainText("Not Alex Fake: named Cleo Fake.");
  await expect(page.getByRole("heading", { name: "Is this Bo Fake?" })).toBeVisible();

  await page.getByRole("status").getByRole("button", { name: "Undo" }).click();

  await expect(page.getByRole("status")).toContainText("Undone.");
  await expect(page.getByRole("heading", { name: "Is this Alex Fake?" })).toBeVisible();
});
