import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import { IconCheck } from "./icons";

it("keeps a named glyph decorative by default and forwards overrides to the SVG", () => {
  const host = document.createElement("div");
  host.innerHTML = renderToStaticMarkup(<IconCheck />);
  const normal = host.querySelector("svg")!;
  expect(normal.getAttribute("width")).toBe("16");
  expect(normal.getAttribute("height")).toBe("16");
  expect(normal.getAttribute("aria-hidden")).toBe("true");

  host.innerHTML = renderToStaticMarkup(
    <IconCheck size={24} width={31} strokeWidth={2} aria-hidden={false} aria-label="Done">
      <title>Caller child</title>
    </IconCheck>,
  );
  const custom = host.querySelector("svg")!;
  expect(custom.getAttribute("width")).toBe("31");
  expect(custom.getAttribute("height")).toBe("24");
  expect(custom.getAttribute("stroke-width")).toBe("2");
  expect(custom.getAttribute("aria-hidden")).toBe("false");
  expect(custom.getAttribute("aria-label")).toBe("Done");
  expect(custom.innerHTML).toBe(normal.innerHTML);
  expect(custom.querySelector("path")?.getAttribute("d")).toBe("M5 12.5l4.5 4.5L19 7");
});
