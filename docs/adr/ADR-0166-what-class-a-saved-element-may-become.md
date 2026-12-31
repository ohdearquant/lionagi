# ADR-0166: What class a saved element may become

- **Status**: Proposed
- **Kind**: Aspirational
- **Implementation-status**: implemented with this record
- **Area**: core-data-model
- **Date**: 2026-12-31
- **Relations**: amends [ADR-0001](ADR-0001-element-identity-and-polymorphic-serialization-envelope.md) (Amendment 1, "Limits"); builds on
  [ADR-0164](ADR-0164-a-flow-without-a-graph-class.md) D4; answers #6069

## Context

`Element.to_dict` writes the full name of the class into the metadata, under `lion_class`. `from_dict` reads it back and hands the data to the
class of that name. The name is data, so whoever writes the data chooses the class. Two rules hold it today:

- **No import of a name nobody allowed** (ADR-0001 Amendment 1). A module is imported for a name only under `lionagi.` or a prefix the program
  gave to `lionagi.ln.register_type_prefix()`. Any other name is looked for in the modules that are already imported.
- **Only an `Element`.** A class that is found and is no `Element` is refused before it is called.

Two things are left:

- **P1: any loaded `Element` can be named.** A program that has a subclass which does something when it is made, opens a file for instance, can
  be brought to make one by data that names it. #6069 asks whether a program should have to list the classes that may be loaded.
- **P2: `from_dict` does not give the class it is asked for.** `Job.from_dict(data)` returns an `Invoice` when the data names one, and
  `Message.from_dict(data)` a `Job`. A caller who writes the class down has said what they expect, and gets no check. `Branch`, `Session`,
  `Log` and `Operation` have a `from_dict` of their own and refuse another class already.

| Concern | Decision |
| --- | --- |
| Must a program list its classes | D1: no |
| What `X.from_dict` may return | D2: an `X`, which includes any subclass of `X` |
| Data from someone else | D3: ask for the class you expect, and never for `Element` |

## Decision

### D1: a program does not list its classes

The rule of ADR-0001 Amendment 1 stays: a class in a module that is imported can be loaded with no further step.

A list would protect a program that loads data from someone it does not trust, has a subclass of `Element` whose construction does harm, and did
not think of either. It would cost every program that saves a class of its own one more call, and it would refuse data that loads today, a class
in a script's `__main__` included. The harm that matters most, running code of a module that the program does not use, is prevented by the rule on
imports.

### D2: a class gives itself or one of its subclasses

```python
Job.from_dict(data)      # a Job or a subclass of Job, or a ValueError
Element.from_dict(data)  # any Element, as today
```

- The check comes after the class is found and before it is called, so the other class is never made.
- `from_json` follows, since it calls `from_dict`.
- The error names the class in the data and the class that was asked for, and says that `Element.from_dict` loads any.
- Saved data that names no class, or `Element`, becomes the class that was asked for, as today.
- The messages of a Branch are read with `Message.from_dict`, so what a saved Branch lists as a message is refused before it is made when it
  names something else.
- A class with a `from_dict` of its own decides for itself, as today.

### D3: data from someone else

A saved element is trusted input, and the guide on stored data says so. A program that has to read one it did not write asks for the class it
expects, and so bounds the choice to that class and those under it. Asking for `Element` bounds nothing but the hierarchy.

## Consequences

- The class on which `from_dict` is called is a bound that a program sets by writing it down. No list has to be kept beside the code.
- `from_dict` returns what its type says.
- Broken by it: a call such as `Message.from_dict(data)` that was used to load whatever the data names. The program writes `Element` there. A
  release of 1.x says so at that call before 2.0.0 is out, by ADR-0145 D3.
- P1 stays for a program that calls `Element.from_dict` on data it does not trust. D3 is the answer to it, and it is a sentence in a guide, not a
  check.
- To add a list later would be possible in a minor release, as something a program asks for.

## Alternatives considered

- **Require every class to be allowed by name or prefix.** The set of classes would be explicit. See D1 for what it costs and whom it helps.
- **An argument, `Element.from_dict(data, allowed=[...])`.** It says what D2 says, for more than one class at a time. Nobody has asked for that. A
  base class that the wanted ones share does the same.
- **Refuse a class whose construction does something.** Python can not tell.
- **Leave P2.** It costs nothing. A caller who wants to be sure then has to look at the name in the metadata before the call, and few will.
