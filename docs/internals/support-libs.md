# Support libraries — design notes

Rationale for `lionagi/libs/` and the top-level `lionagi/*.py` modules that a
maintainer needs but that doesn't belong as an in-source essay. Source points here with
`# See docs/internals/support-libs.md#<anchor>`.

<a id="spec-limits"></a>

## How saved data finds its class

`to_dict` writes the full name of the class under `lion_class`, and `from_dict` asks
`lionagi._class_registry.get_class` for it. No class is registered. A name is looked for in this
order:

1. A dotted path whose module is already imported, in the module's namespace, so that a
   module-level `__getattr__` is not called. Whatever class stands there under the name is given,
   one the module only imports included.
2. A dotted path under an allowed prefix: `lionagi.`, and any added with
   `lionagi.ln.register_type_prefix`. No module is imported under any other name. Python imports
   the parent packages first, so a prefix naming a subpackage (`pkg.sub.`) lets it import the
   package above (`pkg`) as well.
3. A bare name, or a dotted one beginning with `lionagi.`, by its last part in
   `_BUILTIN_MODULES`, which says for each Element of lionagi's where it is now. Data saved before
   full names were written holds a bare one (`"Instruction"`), and 1.x saved a Branch as
   `lionagi.session.branch.Branch`, a module that 2.0.0 does not have.

Any other name raises `ValueError`, and a name with an empty part (`.Foo`, `pkg.`, `pkg..Foo`) does
before any import. The error says where a class is looked for and why loading the name failed, and
is chained from that failure. What a program does with a `Node`, an `Edge` or a `Graph` that 1.x
saved is in the [guide](../migration/1.x-to-2.0.0-data.md#a-saved-graph-edge-or-node). At most 160 characters of the name and of the reason are shown.

`from_dict` takes from this lookup only the class it was called on or one under it, so
`Element.from_dict` takes any Element. It looks for no class when the saved name is that of the
class it was called on.
