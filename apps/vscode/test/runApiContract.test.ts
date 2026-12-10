import { readFileSync } from "node:fs";
import ts from "typescript";
import { expect, it } from "vitest";

it("pins the current editor Run identity and status fields", () => {
  const declarationFile = new URL("../src/api/types.ts", import.meta.url);
  const source = ts.createSourceFile(
    "types.ts",
    readFileSync(declarationFile, "utf8"),
    ts.ScriptTarget.Latest,
    true,
  );
  const declaration = source.statements.find(
    (node): node is ts.InterfaceDeclaration =>
      ts.isInterfaceDeclaration(node) && node.name.text === "Run",
  );
  expect(declaration).toBeDefined();
  const fields = new Map(
    declaration!.members
      .filter(ts.isPropertySignature)
      .map((member) => [
        member.name.getText(source),
        {
          type: member.type?.getText(source),
          optional: member.questionToken !== undefined,
        },
      ]),
  );
  expect(fields.get("id")).toEqual({ type: "string", optional: false });
  expect(fields.get("run_id")).toEqual({
    type: "string | null",
    optional: false,
  });
  expect(fields.get("invocation_id")).toEqual({
    type: "string | null",
    optional: false,
  });
  expect(fields.get("status")).toEqual({ type: "string", optional: false });
  expect(fields.has("session_id")).toBe(false);
});
