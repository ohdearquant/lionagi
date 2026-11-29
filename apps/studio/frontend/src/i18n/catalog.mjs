/** Collect fixed translations explicitly assigned to this locale. */
function fixedFor(code, groups) {
  const fixed = new Map();
  for (const [members, messages] of Object.entries(groups)) {
    if (!members.split(" ").includes(code)) continue;
    for (const [key, value] of Object.entries(messages)) {
      if (typeof value !== "string" || fixed.has(key)) {
        throw new Error(`${code}: invalid or duplicate shared message ${key}`);
      }
      fixed.set(key, value);
    }
  }
  return fixed;
}

function isObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function assertKeys(schema, local, code, path) {
  if (!isObject(local)) throw new Error(`${code}: expected an object at ${path}`);
  for (const name of Object.keys(local)) {
    if (!Object.hasOwn(schema, name)) throw new Error(`${code}: unknown message ${path}${name}`);
  }
}

/** Materialize the complete ICU catalog; only an explicit null follows English edits. */
export function materializeCatalog(english, local, groups, code) {
  const fixed = fixedFor(code, groups);
  function walk(schema, entries, prefix) {
    assertKeys(schema, entries, code, prefix);
    return Object.fromEntries(
      Object.entries(schema).map(([name, source]) => {
        const path = prefix + name;
        const value = Object.hasOwn(entries, name) ? entries[name] : undefined;
        if (isObject(source))
          return [name, walk(source, value === undefined ? {} : value, path + ".")];
        const shared = fixed.get(path);
        fixed.delete(path);
        const text = value === null ? source : value === undefined ? shared : value;
        if (typeof text !== "string")
          throw new Error(`${code}: missing or invalid message ${path}`);
        return [name, text];
      }),
    );
  }
  const result = walk(english, local, "");
  if (fixed.size) throw new Error(`${code}: unknown shared message ${fixed.keys().next().value}`);
  return result;
}

/** Reapply only a translator's changed text, preserving explicit literals and English references. */
export function importCatalog(english, local, groups, code, edited) {
  const current = materializeCatalog(english, local, groups, code);
  function walk(previous, source, input, prefix) {
    assertKeys(previous, input, code, prefix);
    const result = Object.create(null);
    for (const [key, value] of Object.entries(previous)) {
      const path = prefix + key;
      const text = input[key];
      if (isObject(value)) {
        const nested = walk(value, source?.[key], text, path + ".");
        if (Object.keys(nested).length) result[key] = nested;
      } else {
        if (typeof text !== "string")
          throw new Error(`${code}: expected a translation for ${path}`);
        if (text !== value) result[key] = text;
        else if (source && Object.hasOwn(source, key)) result[key] = source[key];
      }
    }
    return result;
  }
  return walk(current, local, edited, "");
}
