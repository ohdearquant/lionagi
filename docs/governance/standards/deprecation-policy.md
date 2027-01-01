# Removing and renaming public names

On `main` (2.x) a public name is removed or renamed directly. There is no alias, no warning first and no parameter
that is accepted and ignored. The change is listed in the changelog, under `Removed` or `Changed`, with what to use
instead.

`release/1.x` takes fixes and warnings only. A name is not removed there. One that 2.0 does not have may be given a
`DeprecationWarning`, and 2.0 does not wait for it.
