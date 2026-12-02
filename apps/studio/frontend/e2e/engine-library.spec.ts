import { expect, test, type Locator, type Page } from "@playwright/test";

// Engine presets and blueprints in the Library, against the seeded daemon.
// The daemon starts with no saved engine presets; every test that creates one
// deletes it again, so the empty-catalog checks hold whatever order runs.

// Must match CATALOG_SKELETON_ROWS in src/routes/library.tsx: the placeholder
// rows the catalog shows while its first fetch is in flight.
const CATALOG_SKELETON_ROWS = 8;
const NO_PRESETS = "No saved engine presets.";

function isPresetList(url: URL): boolean {
  return url.pathname.endsWith("/api/engine-catalog/presets");
}

function catalog(page: Page): Locator {
  return page.getByRole("region", { name: "Library catalog", exact: true });
}

function detail(page: Page): Locator {
  return page.getByRole("region", { name: "Item detail", exact: true });
}

function selection(page: Page): string | null {
  return new URL(page.url()).searchParams.get("sel");
}

/** The blueprint kinds the daemon serves, read from its own catalog route. */
async function blueprintKinds(page: Page): Promise<string[]> {
  return page.evaluate(async () => {
    const response = await fetch("/api/engine-catalog/blueprints");
    if (!response.ok) throw new Error(`blueprint catalog: ${response.status}`);
    const body = (await response.json()) as { items: { kind: string }[] };
    return body.items.map((item) => item.kind);
  });
}

async function createPreset(page: Page, name: string): Promise<string> {
  return page.evaluate(async (presetName) => {
    const response = await fetch("/api/engine-defs/", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        name: presetName,
        kind: "coding",
        options: { test_cmd: "pytest -q" },
      }),
    });
    if (response.status !== 201) throw new Error(`create preset: ${response.status}`);
    return ((await response.json()) as { id: string }).id;
  }, name);
}

async function deletePreset(page: Page, id: string): Promise<void> {
  const status = await page.evaluate(async (presetId) => {
    const response = await fetch(`/api/engine-defs/${encodeURIComponent(presetId)}`, {
      method: "DELETE",
      headers: { "Content-Type": "application/json" },
    });
    return response.status;
  }, id);
  expect(status, `delete preset ${id}`).toBe(200);
}

/** Every engine row the catalog lists, by its selection key, sorted. */
async function engineRowKeys(page: Page): Promise<string[]> {
  const keys = await catalog(page)
    .locator('tr[data-selection^="engine-"]')
    .evaluateAll((rows) => rows.map((row) => row.getAttribute("data-selection") ?? ""));
  return keys.sort();
}

test.beforeEach(async ({ page }) => {
  await page.route("https://analytics.khive.ai/**", (route) =>
    route.fulfill({ status: 200, contentType: "application/javascript", body: "" }),
  );
});

test("the engines address loads the engine catalog and its blueprints", async ({ page }) => {
  // Hold the preset list so the loading state stays on screen until released.
  let release!: () => void;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route(isPresetList, async (route) => {
    await held;
    await route.continue();
  });

  await page.goto("/engines");
  await expect(page).toHaveURL(/\/library\?tab=engine/);
  const list = catalog(page);
  // The placeholder is hidden from assistive technology, so it is found by
  // its shape: one container holding one child per placeholder row.
  const skeleton = list.locator(
    `xpath=.//div[@aria-hidden="true"][count(div)=${CATALOG_SKELETON_ROWS}]`,
  );
  await expect(skeleton).toBeVisible();
  await expect(list.locator("tr[data-selection]")).toHaveCount(0);

  const kinds = await blueprintKinds(page);
  expect(kinds.length).toBeGreaterThan(0);
  release();

  await expect(skeleton).toHaveCount(0);
  await expect(list.locator('tr[data-selection^="engine-blueprint:"]')).toHaveCount(kinds.length);
  for (const kind of kinds) {
    await expect(list.locator(`tr[data-selection="engine-blueprint:${kind}"]`)).toHaveCount(1);
  }
  await expect(list.locator('tr[data-selection^="engine-preset:"]')).toHaveCount(0);
  await expect(list.getByText(NO_PRESETS, { exact: true })).toBeVisible();
});

test("a failed preset list shows the catalog error, and Retry recovers it", async ({ page }) => {
  let failed = 0;
  await page.route(isPresetList, async (route) => {
    if (failed === 0) {
      failed += 1;
      await route.fulfill({
        status: 500,
        contentType: "application/json",
        body: JSON.stringify({ detail: "preset list unavailable" }),
      });
      return;
    }
    await route.continue();
  });

  await page.goto("/library?tab=engine");
  const list = catalog(page);
  const banner = list.getByRole("alert");
  await expect(banner).toContainText("Some catalog sources are unavailable.");
  await expect(banner).toContainText("Engine");
  // The blueprints still loaded, so their rows stay up beside the error, and
  // the catalog does not claim there are no presets while it cannot know.
  await expect(list.locator('tr[data-selection^="engine-blueprint:"]').first()).toBeVisible();
  await expect(list.getByText(NO_PRESETS, { exact: true })).toHaveCount(0);

  await banner.getByRole("button", { name: "Retry", exact: true }).click();
  await expect(banner).toHaveCount(0);
  await expect(list.getByText(NO_PRESETS, { exact: true })).toBeVisible();
  expect(failed).toBe(1);
});

test("a new preset is listed once per tab and a blueprint stays read-only", async ({ page }) => {
  test.setTimeout(45_000);
  const name = `e2e-engine-${Date.now().toString(36)}`;
  let id: string | undefined;
  try {
    await page.goto("/library?tab=engine");
    const list = catalog(page);
    await expect(list.locator('tr[data-selection^="engine-blueprint:"]').first()).toBeVisible();
    const kinds = await blueprintKinds(page);
    expect(kinds).toContain("coding");

    await list.getByRole("button", { name: "+ New engine preset", exact: true }).click();
    const pane = detail(page);
    await expect(
      pane.getByRole("heading", { name: "New engine preset", exact: true }),
    ).toBeVisible();
    await pane.getByLabel("Preset name").fill(name);
    await pane.getByLabel("Blueprint").selectOption("coding");
    await pane.getByLabel("test_cmd").fill("pytest -q");
    const created = page.waitForResponse(
      (response) =>
        response.request().method() === "POST" &&
        new URL(response.url()).pathname.endsWith("/api/engine-defs/"),
    );
    await pane.getByRole("button", { name: "Save", exact: true }).click();
    const response = await created;
    expect(response.status()).toBe(201);
    id = ((await response.json()) as { id: string }).id;
    const presetKey = `engine-preset:${id}`;

    // Saving opens the new preset.
    await expect.poll(() => selection(page)).toBe(presetKey);
    await expect(pane.getByRole("heading", { name, exact: true })).toBeVisible();
    await expect(pane.getByText("Preset \u00b7 coding", { exact: true })).toBeVisible();
    await expect(pane.getByRole("button", { name: "Edit", exact: true })).toBeVisible();

    // Engine tab: one row per blueprint kind and one for the preset.
    await page.goto("/library?tab=engine");
    await expect(list.locator(`tr[data-selection="${presetKey}"]`)).toHaveCount(1);
    const engineTab = await engineRowKeys(page);
    expect(engineTab).toEqual(
      [...kinds.map((kind) => `engine-blueprint:${kind}`), presetKey].sort(),
    );

    // All tab: the same engine rows, each still listed once.
    await page
      .getByRole("navigation", { name: "Library tabs", exact: true })
      .getByRole("link", { name: "All", exact: true })
      .click();
    await expect.poll(() => new URL(page.url()).searchParams.get("tab")).toBeNull();
    await expect(list.locator(`tr[data-selection="${presetKey}"]`)).toHaveCount(1);
    expect(await engineRowKeys(page)).toEqual(engineTab);

    // A blueprint describes an engine; it has nothing to edit.
    const sel = new URLSearchParams({ tab: "engine", sel: "engine-blueprint:coding" });
    await page.goto(`/library?${sel}`);
    await expect(
      pane.getByRole("heading", { name: "Blueprint \u00b7 coding", exact: true }),
    ).toBeVisible();
    await expect(pane.getByRole("button", { name: "Edit", exact: true })).toHaveCount(0);
    await expect(pane.locator("input, select, textarea")).toHaveCount(0);
  } finally {
    if (id !== undefined) await deletePreset(page, id);
  }
});

test.describe("narrow engine catalog", () => {
  test.use({ viewport: { width: 390, height: 844 } });

  test("the keyboard opens a preset and Back returns focus to its row", async ({ page }) => {
    test.setTimeout(30_000);
    await page.goto("/library?tab=engine");
    const name = `e2e-engine-keys-${Date.now().toString(36)}`;
    const id = await createPreset(page, name);
    try {
      await page.goto("/library?tab=engine");
      const operatorToggle = page.getByRole("button", { name: "Operator (\u2318J)", exact: true });
      if ((await operatorToggle.getAttribute("aria-pressed")) === "true") {
        await page
          .getByRole("complementary", { name: "Operator conversation", exact: true })
          .getByRole("button", { name: "Close Operator", exact: true })
          .click();
        await expect(operatorToggle).toHaveAttribute("aria-pressed", "false");
      }

      const list = catalog(page);
      const presetKey = `engine-preset:${id}`;
      const row = list.locator(`tr[data-selection="${presetKey}"]`);
      await expect(row).toHaveCount(1);

      // Reach the row from the catalog toolbar with Tab alone.
      await list.getByRole("button", { name: "+ New engine preset", exact: true }).focus();
      for (let step = 0; step < 12; step += 1) {
        if (await row.evaluate((element) => element === document.activeElement)) break;
        await page.keyboard.press("Tab");
      }
      await expect(row).toBeFocused();

      // Enter opens the preset in place of the catalog and focuses Back.
      await page.keyboard.press("Enter");
      await expect.poll(() => selection(page)).toBe(presetKey);
      await expect(detail(page).getByRole("heading", { name, exact: true })).toBeVisible();
      const back = page.locator("[data-engine-back]");
      await expect(back).toBeFocused();

      // Back returns to the catalog with focus on the row that was opened.
      await page.keyboard.press("Enter");
      await expect.poll(() => selection(page)).toBeNull();
      await expect(row).toBeFocused();
    } finally {
      await deletePreset(page, id);
    }
  });
});
