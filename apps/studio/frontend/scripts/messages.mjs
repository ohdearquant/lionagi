import { mkdtempSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { importCatalog, materializeCatalog } from "../src/i18n/catalog.mjs";

const [action, code, input] = process.argv.slice(2);
if (
  !/^(?:[a-z]{2}|pt-BR)$/.test(code ?? "") ||
  !((action === "export" && !input) || (action === "import" && input))
) {
  throw new Error("Usage: npm run --silent messages -- export LOCALE | import LOCALE FILE");
}
const dir = new URL("../src/messages/", import.meta.url);
const path = fileURLToPath(new URL(code + ".json", dir));
const read = (name) => JSON.parse(readFileSync(name, "utf8"));
const encode = (data) => JSON.stringify(data, null, 2) + "\n";
const english = read(new URL("en.json", dir));
const local = read(path);
const fixed = read(new URL("shared/fixed.json", dir));
if (action === "export") {
  process.stdout.write(encode(materializeCatalog(english, local, fixed, code)));
} else {
  const result = importCatalog(english, local, fixed, code, read(input));
  const temporary = mkdtempSync(path + ".");
  try {
    writeFileSync(temporary + "/messages.json", encode(result));
    renameSync(temporary + "/messages.json", path);
  } finally {
    rmSync(temporary, { recursive: true, force: true });
  }
}
