import english from "../messages/en.json";
import fixed from "../messages/shared/fixed.json";
import { materializeCatalog } from "./catalog.mjs";

const sources = import.meta.glob("../messages/*.json", { eager: true, import: "default" });
const cache = new Map<string, typeof english>([["en", english]]);

export function messagesForLocale(code: string): typeof english {
  const cached = cache.get(code);
  if (cached) return cached;
  const source = sources[`../messages/${code}.json`];
  if (!source) throw new Error(`Missing Studio catalog for ${code}`);
  const messages = materializeCatalog(english, source, fixed, code) as typeof english;
  cache.set(code, messages);
  return messages;
}
