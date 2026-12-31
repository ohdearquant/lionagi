# Support libraries — design notes

Rationale for `lionagi/libs/` and the top-level `lionagi/*.py` modules that a
maintainer needs but that doesn't belong as an in-source essay. Source points here with
`# See docs/internals/support-libs.md#<anchor>`.

<a id="spec-limits"></a>

## _class_registry: `_BUILTIN_MODULES`

`_BUILTIN_MODULES` lists the modules in which lionagi defines its Elements. Persisted
`lion_class` metadata written before the fully-qualified-name convention was adopted
stores a bare class name (e.g. `"Instruction"`) instead of a dotted path. A bare name is
looked for in these modules, without scanning the filesystem.

The last two entries are the modules of `Branch` and `Session`. 1.x saved those as
`lionagi.session.branch.Branch` and `lionagi.session.session.Session`, modules that
2.0.0 does not have, and the lookup by the last part of the name finds the classes
where they are now.

No class is registered. `get_class` resolves a name in this order:

1. A dotted path whose module is already imported, read from the module's namespace, so
   that a module-level `__getattr__` is not called. It gives whatever class the namespace
   holds under the name, including one the module only imports
   (`lionagi.protocols.generic.log.Path` is `pathlib.Path`).
2. A dotted path under an allowed module prefix: `lionagi.`, and any prefix added with
   `lionagi.ln.register_type_prefix`. It is loaded through `load_type_from_string`. No
   module is imported under any other name. Python imports the parent packages first, so a
   prefix naming a subpackage (`pkg.sub.`) lets it import the package above (`pkg`) as well.
3. A bare name, or a dotted one beginning with `lionagi.`, by its last part in
   `_BUILTIN_MODULES`. This keeps a lionagi class whose module has moved loadable. Only a
   class defined under `lionagi.` counts, never one these modules merely import, such as
   `Path`.

Any other name raises `ValueError`. A name with an empty part (`.Foo`, `pkg.`, `pkg..Foo`)
is refused before any import. When a dotted name under an allowed prefix fails to load and
no later step resolves it, the error says why loading failed and is chained from that error.
`from_dict` accepts from this lookup only the class it was called on or a subclass of
it, so `Element.from_dict` takes any Element, and raises `ValueError` otherwise. It looks for no class when the saved name is that of the class it
was called on.

The error gives the remedy that fits the name:

- `register_type_prefix()`, given the package's prefix with its trailing dot (`"mypkg."`),
  for a dotted name outside the allowed prefixes whose module is not imported, or whose
  imported module has a module-level `__getattr__` (called only under an allowed prefix);
- the dotted form for a bare name;
- why loading failed for a name under an allowed prefix;
- the current path for a class that has moved;
- the top of a module, for a class made inside a function or another class, which no dotted
  path reaches;
- the guide on stored data, for a `Node`, an `Edge` or a `Graph` that 1.x saved.

The message shows at most 160 characters of the name and of the reason, which can repeat
the module path; the error it is chained from carries the whole name.
