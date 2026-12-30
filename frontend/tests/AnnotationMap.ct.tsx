import { test, expect } from "./utils/coverage";
import { AnnotationMapTestWrapper } from "./AnnotationMapTestWrapper";
import {
  CITY_PIN,
  COUNTRY_PIN,
  MAP_TEST_HEIGHT,
} from "./annotationMapFixtures";
import { docScreenshot } from "./utils/docScreenshot";

test("AnnotationMap renders a country pin marker at the country zoom band", async ({
  mount,
  page,
}) => {
  const component = await mount(
    <AnnotationMapTestWrapper
      pins={[COUNTRY_PIN, CITY_PIN]}
      center={[46.6, 2.2]}
      zoom={3}
      height={MAP_TEST_HEIGHT}
    />
  );

  // The map region renders with an accessible label.
  await expect(
    page.getByRole("region", {
      name: "Map of geographic document annotations",
    })
  ).toBeVisible({ timeout: 20000 });

  // At zoom 3 (country band) exactly one marker (France) should be shown.
  const markers = page.locator(".leaflet-marker-icon");
  await expect(markers).toHaveCount(1, { timeout: 20000 });
  await expect(markers.first()).toHaveAttribute("alt", /France/);
  await expect(component).toBeVisible();
});

test("AnnotationMap click on a pin opens the side panel with document links", async ({
  mount,
  page,
}) => {
  let clicked: string | null = null;
  let openedDocId: string | null = null;
  const component = await mount(
    <AnnotationMapTestWrapper
      pins={[COUNTRY_PIN, CITY_PIN]}
      center={[46.6, 2.2]}
      zoom={3}
      height={MAP_TEST_HEIGHT}
      onPinClick={(pin) => {
        clicked = pin.canonicalName;
      }}
      onSelectDocument={(docId) => {
        openedDocId = docId;
      }}
    />
  );

  const marker = page.locator(".leaflet-marker-icon").first();
  await expect(marker).toBeVisible({ timeout: 20000 });
  await marker.click();

  // The side panel (driven by the click) shows the place + document links.
  await expect(component).toContainText("France");
  await expect(component).toContainText("12 documents");
  const docButtons = component.getByRole("button", { name: /Open document/ });
  await expect(docButtons).toHaveCount(2);

  // Capture the map + open side panel for the docs.
  await docScreenshot(page, "maps--annotation-map--pin-panel");

  // The onPinClick callback fired with the selected pin.
  await expect.poll(() => clicked).toBe("France");

  // Activating a sample-document link bubbles the document id to the caller.
  await docButtons.first().click();
  await expect.poll(() => openedDocId).toBe(COUNTRY_PIN.sampleDocumentIds[0]);

  // The Close button dismisses the side panel (assert on the doc links, which
  // only exist inside the panel — marker alt text contains the document count,
  // so a text assertion would false-match the still-present marker).
  await component.getByRole("button", { name: "Close" }).click();
  await expect(docButtons).toHaveCount(0);
});

test("AnnotationMap zoom band selects city pins at high zoom", async ({
  mount,
  page,
}) => {
  await mount(
    <AnnotationMapTestWrapper
      pins={[COUNTRY_PIN, CITY_PIN]}
      center={[48.8566, 2.3522]}
      zoom={8}
      height={MAP_TEST_HEIGHT}
    />
  );

  // At zoom 8 (city band) only the city pin (Paris) should be shown.
  const markers = page.locator(".leaflet-marker-icon");
  await expect(markers).toHaveCount(1, { timeout: 20000 });
  await expect(markers.first()).toHaveAttribute("alt", /Paris/);
});

test("AnnotationMap groups nearby pins into a cluster", async ({
  mount,
  page,
}) => {
  // Two countries a fraction of a degree apart overlap at the country band, so
  // the cluster layer must collapse them into a single counted icon.
  await mount(
    <AnnotationMapTestWrapper
      pins={[
        COUNTRY_PIN,
        {
          ...COUNTRY_PIN,
          canonicalName: "Neighbour",
          lat: COUNTRY_PIN.lat + 0.1,
        },
      ]}
      center={[46.6, 2.2]}
      zoom={3}
      height={MAP_TEST_HEIGHT}
    />
  );

  const cluster = page.locator(".marker-cluster");
  await expect(cluster).toHaveText("2", { timeout: 20000 });
  // Styled by MarkerCluster.Default.css: an unstyled cluster has no fill.
  await expect(cluster).not.toHaveCSS("background-color", "rgba(0, 0, 0, 0)");
});

for (const tiles of [true, false]) {
  test(`AnnotationMap ${
    tiles ? "asks" : "does not ask"
  } OpenStreetMap for tiles when they are ${tiles ? "on" : "off"}`, async ({
    mount,
    page,
  }) => {
    const requested: string[] = [];
    await page.route(/openstreetmap/, (route) => {
      requested.push(route.request().url());
      return route.abort();
    });
    // As the lite server's /env-config.js does before the app loads.
    await page.evaluate((REACT_APP_MAP_TILES) => {
      Object.assign(window, { _env_: { REACT_APP_MAP_TILES } });
    }, tiles);
    await mount(
      <AnnotationMapTestWrapper
        pins={[COUNTRY_PIN, CITY_PIN]}
        center={[46.6, 2.2]}
        zoom={3}
        height={MAP_TEST_HEIGHT}
      />
    );

    // Either way the places are there.
    const markers = page.locator(".leaflet-marker-icon");
    await expect(markers).toHaveCount(1, { timeout: 20000 });
    await expect(markers.first()).toHaveAttribute("alt", /France/);

    // Zooming fetches new tiles.
    await page.getByRole("button", { name: "Zoom in" }).click();
    await expect(page.locator(".leaflet-tile-pane")).toBeAttached();
    if (tiles) {
      await expect.poll(() => requested.length).toBeGreaterThan(0);
    } else {
      await page.waitForTimeout(1000);
      expect(requested).toEqual([]);
      await expect(page.getByText("OpenStreetMap")).toHaveCount(0);
    }
  });
}
