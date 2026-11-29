import { execFileSync } from "node:child_process";
import { copyFileSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { importCatalog, materializeCatalog } from "./catalog.mjs";
import fixed from "../messages/shared/fixed.json";
import { LOCALES } from "./locales";

const english = {
  panel: { title: "New title", button: "Send", n: "{count, plural, one {One} other {#}}" },
};
const groups = { "de fr": { "panel.title": "Old title", "panel.button": "Post" } };
const french = { panel: { button: "Post", n: null } };

describe("Studio translation sources", () => {
  it("distinguishes a shared literal, a translator's equal literal and a live English reference", () => {
    const changedEnglish = { panel: { title: "Renamed", button: "Changed", n: "{count}" } };
    const changedGroups = { "de fr": { "panel.title": "Fixed", "panel.button": "Dispatch" } };
    expect(materializeCatalog(changedEnglish, french, changedGroups, "fr")).toEqual({
      panel: { title: "Fixed", button: "Post", n: "{count}" },
    });
    expect(() => materializeCatalog(english, french, groups, "es")).toThrow("panel.title");
  });

  it("round-trips complete catalogs and pins an edited translation even when it matches English", () => {
    const current = materializeCatalog(english, french, groups, "fr");
    expect(importCatalog(english, french, groups, "fr", current)).toEqual(french);
    const edited = { panel: { ...current.panel, title: english.panel.title } };
    const result = importCatalog(english, french, groups, "fr", edited);
    expect(result).toEqual({ panel: { ...french.panel, title: "New title" } });
    expect(materializeCatalog(english, result, groups, "fr")).toEqual(edited);
  });

  it("rejects missing, misspelled, ambiguous and malformed messages", () => {
    expect(() => materializeCatalog(english, { panel: {} }, groups, "fr")).toThrow("panel.n");
    expect(() => materializeCatalog(english, { typo: "wrong" }, groups, "fr")).toThrow("typo");
    expect(() =>
      materializeCatalog(english, french, { fr: { typo: "x" }, ...groups }, "fr"),
    ).toThrow("typo");
    expect(() =>
      materializeCatalog(english, french, { fr: { "panel.title": "x" }, ...groups }, "fr"),
    ).toThrow("duplicate");
    expect(() => importCatalog(english, french, groups, "fr", { panel: { title: "ok" } })).toThrow(
      "panel.button",
    );
  });

  it("names supported non-English members exactly once in each shared group", () => {
    const codes = new Set(LOCALES.map((l) => l.code).filter((c) => c !== "en"));
    for (const members of Object.keys(fixed)) {
      const names = members.split(" ");
      expect(new Set(names).size).toBe(names.length);
      for (const name of names) expect(codes.has(name)).toBe(true);
    }
  });
});

it("exports and reimports a translator's complete JSON file through the CLI", () => {
  const dir = mkdtempSync(join(tmpdir(), "studio-locale-"));
  const fixture = (name: string, value: unknown) =>
    writeFileSync(join(dir, "src/messages", name), JSON.stringify(value));
  const cli = (...args: string[]) =>
    execFileSync(process.execPath, [join(dir, "scripts/messages.mjs"), ...args], {
      encoding: "utf8",
    });
  try {
    for (const part of ["scripts", "src/i18n", "src/messages/shared"])
      mkdirSync(join(dir, part), { recursive: true });
    copyFileSync(join(__dirname, "../../scripts/messages.mjs"), join(dir, "scripts/messages.mjs"));
    copyFileSync(join(__dirname, "catalog.mjs"), join(dir, "src/i18n/catalog.mjs"));
    fixture("en.json", english);
    fixture("fr.json", french);
    fixture("shared/fixed.json", groups);
    const exported = JSON.parse(cli("export", "fr"));
    expect(exported.panel.title).toBe("Old title");
    exported.panel.title = "Titre";
    const edited = join(dir, "translated.json");
    writeFileSync(edited, JSON.stringify(exported));
    cli("import", "fr", edited);
    expect(JSON.parse(cli("export", "fr"))).toEqual(exported);
    expect(JSON.parse(readFileSync(join(dir, "src/messages/fr.json"), "utf8"))).toEqual({
      panel: { ...french.panel, title: "Titre" },
    });
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
