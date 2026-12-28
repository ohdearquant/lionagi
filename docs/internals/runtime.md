# Runtime internals reference

Terse, per-module reference for invariants, protocol contracts and non-obvious design
rationale. The source carries a 1-2 line pointer; this file carries the substance. Organized
by module path.

## lionagi/plugins/registry.py

Combines discovery + trust + settings into one snapshot, two-stage lazy like
`EndpointRegistry._ensure_loaded`. Stage 1 (`_ensure_loaded`): manifests are
scanned/parsed the first time any consumer asks, cached for the process.
Stage 2 (`activate_target`): a declared target/module is imported only when
that capability is actually invoked, never as a side effect of discovery or
an unrelated capability firing. Eligibility (compatible + enabled) and trust
are revalidated fresh on *every* call, re-reading `plugin.toml`, settings,
and every declared file from disk — an already-activated target stops being
handed out the moment the plugin is disabled or a declared file/manifest
changes, not just refusing brand-new activations. The specific target file
is read exactly once: that read's hash (checked against the currently
recorded trust entry, then used as the activation-cache key) and the bytes
that get compiled/exec'd are the same
`read_bytes()` call (`_read_and_verify_target_bytes`), never a hash-then-
reopen sequence that would leave a TOCTOU window for the file to be swapped.
`_exec_bundle_module` compiles the pre-read bytes directly rather than going
through importlib's `spec_from_file_location`/`exec_module` path, which
writes/reads a `__pycache__` `.pyc` validated by second-granularity mtime —
two writes within the same wall-clock second are indistinguishable to it, so
a re-import right after a re-trusted edit could silently execute stale
bytecode. Import results (success or failure) are cached per `(plugin,
target, content hash)`, so re-trusting changed content is a guaranteed cache
miss rather than depending on an earlier call having evicted the old entry.
`_rescan()` re-reads and re-parses `plugin.toml` itself rather than reusing
the cached `record.manifest` — a stale cached manifest object always
re-derives the same "trusted" hash regardless of what's actually on disk,
since the manifest hash is computed by re-serializing the parsed object, not
by re-reading the file. `_target_resolution_map` builds target ->
(module_path, attr) from the manifest's own typed capability lists using the
same `parse_tool_target` split the hashing path (`discovery
._collect_declared_paths`) uses — two independently written splitting
expressions could disagree on where a path ends and a callable begins; one
shared parser can't. Nothing in this module runs at `import lionagi` time.

## lionagi/protocols/action/mcp_config.py

Security-critical admission-control gate for MCP (Model Context Protocol) tool descriptors:
decides whether an externally-supplied MCP tool schema is safe to register, defending
specifically against a generic command/process/script executor (a "bash"-shaped tool)
masquerading as something narrower via an insufficiently-bounded JSON Schema. This is
orthogonal to two other security mechanisms: `MCPSecurityConfig` governs transport
authorization (is this command/URL allowed to connect at all), and `PermissionPolicy` governs
invocation-time authorization keyed by tool name. This admission rule sits before both: it
rejects a caller-shaped generic executor descriptor before the tool is ever admitted into the
registry, regardless of transport settings.

### Identifier/key classification

- `_is_identifier_like_key()` — identifies dynamic-but-benign resource identifiers
  (`service_id`, `resource_path`, `request_id`, matching `*_id`/`*_path`/`*_uri`/`*_url`/
  `*_uuid`/`*_slug`). Excluded from the strong-executor-name "must be affirmatively bounded"
  fallback: a tool with a strong executor name but whose only free-form field is an
  identifier-shaped key is NOT treated as executor-shaped — a fixed-operation tool addressing
  a resource by free-form ID differs legitimately from one taking a free-form command/script,
  even though the identifier field itself is an unbounded string.
- `_EXEC_TAINTED_KEY_TOKENS` — tokens that make an otherwise identifier-shaped key still
  executor-shaped. A key like `executable_path`/`script_path`/`command_path` lexically matches
  the identifier-suffix exemption but its root token names an executor channel — a
  caller-controlled executor target, not a benign locator — so it must NOT be exempted from
  the strong-name fallback.
- `_is_exec_tainted_key()` — companion to the above: true when a key's own `_`-split tokens
  name an executor channel (command, cmd, shell, script, program, binary, executable, argv,
  args), overriding the identifier-suffix exemption.
- `_UNBOUNDED_NON_OBJECT_TYPES` — non-object types (string/number/integer/array) whose
  instances aren't intrinsically finite. A root `type` union including one, without a
  top-level `enum`/`const` pinning the instance, has a branch admitting an arbitrary value,
  bypassing every object-shaped constraint entirely because the instance never has to be an
  object.
- `_ANNOTATION_ONLY_REF_SIBLING_KEYWORDS` / `_has_structural_ref_siblings()` — keywords that,
  as siblings of `$ref`, are annotation-only and never constrain the instance (description,
  title, `$comment`, examples, default, `$defs`, definitions). Per Draft 2020-12, `$ref`
  siblings are NOT discarded — they constrain the same instance and must be evaluated in their
  own right, so a non-annotation sibling forces the sufficiency proof to also evaluate it as
  its own schema node.

### Keyword registry for the sufficiency proof

Answers exactly one question: is this schema document provably closed against an undeclared
value? A per-property "is this value a key channel" discriminator — deciding which positions
deserve scrutiny — is the same defect class as enumerating "dangerous keywords," re-entered
through the traversal axis: omit the conditional applicators (`if`/`then`/`else`/`not`) or
array applicators (`items`/`prefixItems`) and a property carrying one is never visited, so
the allowlist check that would have denied it never runs.
The fix: classify EVERY Draft 2020-12 keyword into EXACTLY ONE of four classes (inert/
bounding/modeled/denied), then walk the ENTIRE document — every property value, composition
branch, `$ref` target, `$defs` entry — UNCONDITIONALLY, checking each node's own keywords
against the registry. There is no longer a discriminator deciding "should this node be
visited"; a keyword not in the registry is UNKNOWN and fails closed unless its value provably
cannot carry a subschema.

- `_INERT_ANNOTATION_KEYWORDS` (`contentSchema` caveat) — `contentSchema` is inert with an
  individually-argued exception, not by default: its value is a mapping describing the DECODED
  content of a string instance, like `contentEncoding`/`contentMediaType` — none assert
  anything about the instance itself, but ONLY while the content-assertion vocabulary stays
  disabled (the default dialect this module validates against). A future dialect enabling that
  vocabulary would require `contentSchema` to leave this class — a maintenance tripwire.
- `_DENIED_APPLICATOR_KEYWORDS` — applicators recognized BY NAME but deliberately NOT modeled
  (patternProperties, propertyNames, unevaluatedProperties, unevaluatedItems,
  dependentSchemas, if, then, else, not, contains, items, prefixItems, `$dynamicRef`,
  `$dynamicAnchor`, `$recursiveRef`, `$recursiveAnchor`): presence denies the node unless the
  bounded-array proof establishes that every `prefixItems` position and the `items` tail is
  enum/const-bounded (recursively for nested arrays), the tail is explicit, and
  `unevaluatedItems` cannot reopen evaluation. The structural walker then still visits each
  bounded item subschema, so an unrelated denied or unknown applicator remains fail-closed.
- `_classify_keyword()` — classifies a keyword into inert/bounding/modeled/denied;
  unrecognized names are UNKNOWN. The registry is a CLOSED enumeration, not a spelling
  heuristic — an unseen keyword fails closed rather than being guessed at.

### Object-boundedness proof

- `_property_value_may_be_object_shaped()` — true when a declared property's VALUE could
  itself resolve to an OBJECT instance, requiring the boundedness proof to recurse.
  Deliberately narrow: only answers "does closedness apply here," never "is a keyword modeled"
  — that's answered totally and unconditionally by `_structural_coverage_insufficient`
  regardless of whether this gate recurses, so an omission here (e.g. a value reachable only
  through a DENIED applicator) is harmless. A scalar/array/annotation/free-form-string
  property value returns False on purpose — it remains the walker's territory by key name
  (`service_id: {"type": "string"}` stays admitted).
- `_schema_is_insufficient()` — top-level gate: insufficient if EITHER the object-boundedness
  proof OR the structural-coverage proof fails. The two proofs are deliberately independent
  (type/closedness vs. keyword coverage), combined by OR.
- `_object_boundedness_insufficient()` — recursive, union-aware TYPE-GATE + CLOSEDNESS check,
  orthogonal to `_structural_coverage_insufficient` (never denies on keyword identity, only on
  whether the instance is provably constrained to a closed, finite object shape). Binding
  order of checks (applicator delegation MUST run before omitted-type denial, or a
  legitimately-type-omitting applicator-root would false-deny): (1) budget/depth cap fails
  closed; (2) `type` excludes `"object"` → insufficient; (3) `type` union has a free-form
  alternative with no `const`/`enum` pin → insufficient; (4) APPLICATOR DELEGATION — `$ref`
  (local only, intersect structural siblings), then `oneOf`/`anyOf` (UNION: every branch must
  prove sufficient), then `allOf` (INTERSECTION: one bounded branch suffices), each recursing;
  (5) top-level `const`/`enum` pins the instance → sufficient regardless of type; (6)
  LEAF-OBJECT branch: omitted type (no const/enum) → insufficient (bare non-object never
  reaches object keywords); non-empty `properties` only bounded if CLOSED
  (`additionalProperties: False` or itself enum/const-restricted); empty/absent properties
  still needs `additionalProperties: False`; once the outer object is closed, each declared
  property's own object-shaped value is re-checked by this same predicate recursively, or
  insufficient — non-object-shaped values are left to the walker's key-name policy since any
  denied applicator they carry is caught independently by `_structural_coverage_insufficient`.
  Returns True (fail closed) for external/cyclic/unresolvable/exhausted references or
  compositions.
  - Type-array handling: a Draft 2020-12 type array (e.g. `["object","null"]`) is still an
    object schema if `"object"` is among its types, and properties must still be inspected;
    only excluding `"object"` entirely is insufficient.
  - Type-union weak-link: a type union including `"object"` plus a free-form alternative
    (string/number/integer/array, absent enum/const) is only as bounded as its LEAST-bounded
    branch — an instance satisfying the non-object branch never reaches the object-specific
    keywords checked below.
  - `$ref` sibling re-check: Draft 2020-12 evaluates `$ref` siblings; a closed reference target
    doesn't make the node sufficient if a sibling keyword (evaluated against the same
    instance) reopens it. Pure annotation siblings contribute nothing and must not force an
    otherwise-open target's insufficiency onto an unrelated property.
  - const/enum pin: a top-level const/enum pins the instance to literal value(s), satisfying
    the type-gate regardless of type (or its absence).
  - Closedness default trap: `additionalProperties` defaults to permissive (implicit true); a
    fixed `operation` enum/const does NOT stop an undeclared `command` property from riding
    alongside it unless `additionalProperties` is explicitly `false` (or itself enum/const-
    restricted). This is the concrete attack shape: a schema that looks locked down because
    one property is enum-restricted while every other key name is still wide open.

### Structural-coverage proof

- `_structural_coverage_insufficient()` — total, registry-driven traversal: does any
  schema-bearing position carry a keyword the sufficiency proof does not model? Independent of
  `_object_boundedness_insufficient`'s type-gate/closedness reasoning — applies neither. A
  scalar leaf `{"type": "string"}` is sufficient on its own, preserving a free-form identifier-
  key property (`service_id`) alongside a fixed operation. Every schema-bearing position is
  visited UNCONDITIONALLY — every properties value, additionalProperties schema
  (Mapping-valued), composition branch, resolved local `$ref` target, and `$defs`/definitions
  entry (even unreferenced ones, a deliberate fail-closed choice). Totality argument: every
  position is reached by exactly one of three routes — (i) under a chain of MODELED
  applicators (this function's recursion visits it); (ii) under a DENIED applicator (ancestor
  already returned True before looking inside); or (iii) under an UNKNOWN keyword (checked for
  subschema-shaped value and denied there). No fourth route exists. The unconditional `$defs`
  visit specifically guards against a future reference, or tooling resolving `$defs` by
  convention rather than explicit `$ref`, smuggling an unmodeled keyword through an entry
  never inspected.
- `_property_is_bounded()` — deliberately has no array carve-out: array boundedness needs BOTH
  `prefixItems` members AND the `items` (rest-of-array) schema checked together (see
  `_array_reaches_free_form`); a bounded `items` alone says nothing about an unbounded
  `prefixItems` member alongside it.
- `_item_schema_reaches_free_form_string()` — true when an array's items/prefixItems member
  schema may admit an arbitrary string, i.e. a free-form argv-shaped channel. Item schemas are
  ALWAYS treated conservatively (unlike keyed object properties, which get the
  identifier-suffix exemption): an opaque/unconstrained/malformed item shape is presumed
  free-form. Local `$ref` and allOf/anyOf/oneOf/if/then/else/not composition are resolved/
  recursed so indirection is still caught. Critically, a nested `type: "array"` item is NOT
  automatically bounded — it's only bounded if its own item schema is bounded, otherwise a
  caller can smuggle a free-form channel one array level deeper
  (`args: [["sh", "-c", ...]]`).
- `_array_reaches_free_form()` — true when an array-shaped node admits a free-form element.
  Relies on Draft 2020-12 semantics: `prefixItems` validates only prefix positions; `items`
  validates everything at-or-after. A MISSING `items` keyword defaults to `true`
  (unconstrained rest), so an array whose prefixItems are all enum/const-bounded is STILL
  free-form unless `items` is explicitly present and bounded (or `false`). Every prefixItems
  member is checked too — bounded `items` says nothing about an unbounded prefix member.

### Walker (`_walk_schema`)

The walker is a WHITELIST, not blacklist. Closing specific evasions one at a time (nested
properties, anyOf, `$ref`, additionalProperties, patternProperties; if/then/else, not, items,
prefixItems) leaves every future keyword free to reopen the same bypass class — enumerating
"keywords we deny" loses that arms race by construction. Instead the
walker enumerates keywords it affirmatively understands; any other subschema-shaped key is
unresolvable — future/unsupported keywords (unevaluatedProperties, dependentSchemas, contains,
propertyNames) deny by default for executor-signaling tools instead of admitting by default.

- `_SCALAR_ONLY_SCHEMA_KEYWORDS` — keywords whose value never carries a subschema (or, for
  `$defs`/definitions, only reachable via `$ref` resolution). `contentSchema` included on the
  same footing as its `_INERT_ANNOTATION_KEYWORDS` inclusion — the two caveats must be kept in
  sync if the content-assertion vocabulary assumption ever changes.
- `_UNRESOLVABLE_REFERENCE_KEYWORDS` — `$dynamicRef`/`$recursiveRef` are schema-bearing like
  `$ref` but their VALUE is a plain string, not a Mapping — so `_could_carry_subschema`'s
  Mapping-shape test never flags them, and a command channel reachable only behind one would
  otherwise be SILENTLY ADMITTED. Recognized by keyword identity instead, always treated as
  unresolvable — deliberately conservative since dynamic-scope `$dynamicAnchor` resolution
  isn't something this walker can safely reproduce.
- `_NUMERIC_BOUND_KEYWORDS` — explicit enumeration, deliberately NOT a `min*`/`max*` spelling
  heuristic: a prefix test would exempt an arbitrary unknown key like `minCustomThing` from the
  could-carry-subschema check purely by name, reopening the whitelist bypass.
- `_could_carry_subschema()` — true when an unrecognized keyword's value is shaped like it
  could hold a schema (mapping, or list at any depth containing one). Recurses through nested
  lists under the walker's depth cap so a schema-bearing value can't be laundered past the
  whitelist via extra list nesting. Charges every element against the shared node budget and
  fails closed on exhaustion, preventing a pathologically wide/deep value from being used as a
  denial-of-service against the admission check itself.
- `_is_inert_annotation_value()` — true when a value cannot itself carry a subschema
  (recursively scalar, or list/mapping of such with no schema-vocabulary key anywhere inside).
  A vendor annotation with genuinely descriptive metadata is inert; one embedding real schema
  vocabulary is not, regardless of key spelling — shape decides inertness, not the key. Fails
  closed (not-inert) on budget exhaustion, mirroring `_could_carry_subschema`.
- `_is_vendor_annotation_keyword()` — true for annotation-only keywords whose value carries no
  schema-bearing content. Narrow on two axes: (1) only the `x-` vendor-extension convention and
  `$comment` are even considered; (2) even for those, the value must be demonstrably inert — a
  vendor extension whose value is itself schema-shaped is exactly the hidden channel this
  walker exists to catch, so it is NOT exempted just for starting with `x-`. NEVER exempts
  `$`-prefixed keywords generally — that's exactly where real reference/applicator keywords
  live, so a blanket `$*` exemption would reopen the reference-bypass class this walker
  closes.
- `_mark_unknown_schema_keywords()` — whitelist enforcement: any unrecognized keyword with a
  subschema-shaped value is unresolvable, applied to every schema node the classifier inspects
  (including leaf-treated property schemas). Two carve-outs: (1) `$dynamicRef`/`$recursiveRef`
  anywhere makes the node unresolvable outright regardless of value shape; (2) a
  vendor-extension keyword is exempt even when Mapping-valued, since it's never an applicator.
  Value inspection shares the walker's node budget; exhaustion fails closed via the same
  helpers, preventing an enormous/deeply nested non-subschema value from burning unbounded CPU
  as a side channel around the traversal budget.
- `_OBJECT_CONTAINER_KEYWORDS` — presence of any of these (properties, patternProperties,
  additionalProperties, `$ref`, allOf, anyOf, oneOf, if, then, else, not) on a property's own
  schema means the property IS ITSELF a restated/composed schema — recurse rather than treat
  as a scalar leaf.
- `_ARRAY_ITEM_KEYWORDS` — an array property can be BOTH a free-form leaf channel in its own
  right AND hide a command channel inside an object-shaped item (items/prefixItems); both must
  be checked, so — unlike object-applicator keywords — these do NOT short-circuit leaf
  classification.
- `_SchemaWalkResult.unresolvable` — true when a channel could not be proven bounded
  (unresolvable/cyclic `$ref`, budget/depth trip, malformed shape, unrecognized keyword). Fed
  into fail-closed handling specifically for tools whose name/description signals an
  executor; otherwise it's just insufficient evidence, not an automatic denial.
- `_SchemaWalkResult.nodes_visited` — total-work budget companion to the depth cap, bounding
  runtime against a harmless but extremely wide fan-out (e.g. tens of thousands of anyOf
  branches) that the depth cap alone wouldn't stop.
- `_consume_node_budget()` — counts one unit of walker work; returns False once the
  total-node budget is exceeded so callers can stop iterating early — this is the mechanism
  that actually enforces `_MAX_SCHEMA_WALK_NODES` per-iteration, not just once at entry.
- `_composition_branch_reaches_free_form()` — true when any composition/conditional/`$ref`
  branch of a keyed property resolves to a free-form leaf. `{"anyOf": [{"type": "string"}]}`
  or `{"if": ..., "then": {"type": "string"}}` constrains the same instance the key names, so
  the key is unbounded even though the leaf type is indirect — without this, wrapping a plain
  string schema in one applicator layer would strip the key-to-leaf-type association the
  classifier relies on, evading detection with one layer of indirection.
- `_consider_property()` — leaf-shaped property schema never reaches `_walk_schema`, so the
  unknown-keyword whitelist is enforced directly here too (redundant for container properties,
  already walked, but harmless — closes the coverage gap for leaf properties that would
  otherwise skip the whitelist entirely). A container property is not itself a command value;
  the walker recurses into its reachable properties instead of classifying the container's
  key — but BEFORE recursing, it first attributes to the key any free-form leaf reachable
  purely through composition/conditional branches, because those constrain the key's own value
  even though expressed indirectly (ordering matters so a composed free-form leaf isn't missed
  just because the property also looks like a container). Array handling walks
  items/prefixItems for a hidden object-shaped command channel nested in array elements, but
  deliberately falls through to the leaf free-form check rather than returning early — the
  array property itself may ALSO be free-form (e.g. `argv: array-of-strings`), so both checks
  must run.
- `_walk_schema()` — bounded, cycle-safe, budgeted traversal collecting classifier evidence.
  Recognizes properties (including nested objects), allOf/anyOf/oneOf, if/then/else/not,
  items/prefixItems, local `$ref` resolution, patternProperties, and additionalProperties
  (both as a scalar free-form map channel and, when object-valued, as a nested subschema). Any
  other subschema-shaped keyword is unresolvable — the walker's instance of the whitelist
  rationale above. Draft 2020-12 evaluates `$ref` siblings; after resolving/recursing into the
  target, the function falls through (no early return) so every other keyword on this node is
  still walked for a free-form channel reachable alongside the reference, mirroring the same
  rule in `_object_boundedness_insufficient`. An object-valued additionalProperties map-entry
  schema is a reachable subschema in its own right; walked so a command channel hidden behind
  a dynamic (unnamed) map key isn't missed — but no fixed key name exists for a free-form
  additionalProperties map channel, so it only counts as executor-shaped evidence when
  corroborated by the tool's own name or description, mirroring the same corroboration
  requirement `unbounded-script-payload` demands of payload keys (an uncorroborated free-form
  map alone is too weak a signal to deny registration).

### Top-level classification and API

- `_classify_generic_executor()` — an unbounded command-shaped field
  (`has_free_form_command`) is dangerous on its own; unrelated extra properties do NOT make it
  safe, and — unlike the strong-name/description signals — no corroboration is required to
  deny it. Highest-priority, least-corroborated denial reason (`unbounded-command-input`),
  checked first. A strong executor identity (e.g. `bash`, `exec`, `run_command`) must be
  AFFIRMATIVELY demonstrated safe: empty/no schema, every property bounded via enum/const, or
  only auxiliary/identifier-like free-form fields. An unresolvable channel or a remaining
  executor-shaped free-form property leaves the identity uncorroborated — i.e. the default
  posture for a strong executor name is DENY unless the schema actively proves itself safe,
  the inverse burden-of-proof from ordinary tools (`executor-identity-with-insufficient-
  schema`).
- `validate_mcp_tool_admission()` — raises `PermissionError` when an MCP descriptor exposes a
  generic executor. Explicitly PURE and SYNCHRONOUS: no reads of MCPSecurityConfig,
  environment, files, pool state, or client acquisition — zero side effects, trivially
  unit-testable, impossible to bypass via mocking transport state. Registration-time admission
  control ONLY; does not change transport authorization (MCPSecurityConfig) or a Session's
  gate, which remain separate.

## lionagi/testing/

### `testing/_script.py`

- `_build_entry()` — response entries are dispatched to their concrete subclass
  (`TextResponse`, `ToolCallResponse`, `StructuredResponse`, `StreamResponse`, `ErrorResponse`)
  by manually branching on the `type` field rather than relying on Pydantic v2's discriminated-
  union support. Deliberate: Pydantic v2 won't reliably select a discriminated-union member
  when fields beyond the discriminator (`type`) differ between candidate models, so manual
  dispatch is used to get clearer validation errors when a script entry is malformed.
- `ScriptModel.next()` — response-entry matching has a two-phase precedence contract that test
  authors writing scripts rely on. **Phase 1**: unless `mode == "positional"`, every entry with
  a non-empty `when:` matcher is checked (skipping entries already served by a `when:` match)
  and the first one whose predicate matches (`call_index`, `after_calls`, `prompt_contains`,
  `prompt_regex`, `has_tool`) is returned; if `mode == "when_only"` and nothing matched, it
  raises immediately. **Phase 2**: falls back to positional order over entries that do NOT have
  a `when:` matcher, advancing an internal cursor; raises `ScriptExhaustedError` once positional
  entries are exhausted. This order (when-matchers-first, then positional) is the core scripted-
  fixture replay semantic and isn't obvious from the fixture's public surface alone.
