---
adr: ADR-0166
status: accepted
kind: aspirational
implementation: implemented
area: data
date: 2026-12-31
---

# ADR-0166: What class a saved element may become

**Relations**: amends [ADR-0001](ADR-0001-element-identity-and-polymorphic-serialization-envelope.md) (D3, what the prefix does not stop); builds on
[ADR-0164](../012-flow/ADR-0164-a-flow-without-a-graph-class.md) D4; answers #6069

## Context

`Element.to_dict` writes the full name of the class into the metadata, under `lion_class`. `from_dict` reads it back and hands the data to the
class of that name. The name is data, so whoever writes the data chooses the class. Two rules hold it today:

- **No import of a name nobody allowed** (ADR-0001 D3). A module is imported for a name only under `lionagi.` or a prefix the program
  gave to `lionagi.ln.register_type_prefix()`. Any other name is looked for in the modules that are already imported.
- **Only an `Element`.** A class that is found and is no `Element` is refused before it is called.

Two things are left:

- **P1: any loaded `Element` can be named.** A program that has a subclass which does something when it is made, opens a file for instance, can
  be brought to make one by data that names it. #6069 asks whether a program should have to list the classes that may be loaded.
- **P2: `from_dict` does not give the class it is asked for.** `Job.from_dict(data)` returns an `Invoice` when the data names one, and
  `Message.from_dict(data)` a `Job`. A caller who writes the class down has said what they expect, and gets no check. `Branch`, `Session`
  and `Operation` have a `from_dict` of their own and refuse another class already.

| Concern | Decision |
| --- | --- |
| Must a program list its classes | D1: no |
| What `X.from_dict` may return | D2: an `X`, which includes any subclass of `X` |
| Data from someone else | D3: `X.model_validate`, which makes an `X` and nothing else |

## Decisions

### D1: a program does not list its classes

The rule of ADR-0001 D3 stays: a class in a module that is imported can be loaded with no further step.

A list would protect a program that loads data from someone it does not trust, has a subclass of `Element` whose construction does harm, and did
not think of either. It would cost every program that saves a class of its own one more call, and it would refuse data that loads today, a class
in a script's `__main__` included. The harm that matters most, running code of a module that the program does not use, is prevented by the rule on
imports.

- **Violated when**: a class of a module that is imported has to be listed before an element of it loads, or a module is imported for a name that is
  not under an allowed prefix.
- **Tests**: `test_a_class_loads_itself_and_what_is_under_it` and `test_a_module_is_imported_only_under_an_allowed_prefix` in
  `tests/conversation/test_element_lion_class_loading.py`.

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

- **Violated when**: `Job.from_dict` returns an object that is no `Job`, or a class that it refuses was made before the error.
- **Tests**: `test_a_class_refuses_data_of_another_before_it_is_made`, `test_a_class_refuses_data_of_the_class_above_it`,
  `test_a_saved_branch_makes_nothing_but_messages_of_its_messages` and `test_a_from_dict_of_its_own_restores_the_class_and_runs_once`, in the same
  file.

### D3: data from someone else

A saved element is trusted input, and the guide on stored data says so. `from_dict` leaves a choice to the data: any loaded class for
`Element.from_dict`, any loaded subclass of `Job` for `Job.from_dict`, each with a `from_dict` and a construction of its own.

A program that has to read an element it did not write leaves no choice:

```python
Job.model_validate(data)  # a Job, or a ValueError
```

This makes a `Job` and looks no class up. Data that names any other class, a subclass of `Job` included, is refused. It is so today, and a test
holds it now.

- **Violated when**: `Job.model_validate` makes an object of another class, or runs code of the class that the data names.
- **Tests**: `test_model_validate_makes_the_class_it_is_called_on_and_no_other`, in the same file.

## Consequences

- The class on which `from_dict` is called is a bound that a program sets by writing it down. No list has to be kept beside the code. The bound
  is as good as the subclasses the program has loaded, so it is no answer to data that is not trusted.
- `from_dict` returns what its type says.
- Broken by it: a call such as `Message.from_dict(data)` that was used to load whatever the data names. The program writes `Element` there.
  The guide says so.
- P1 stays for a program that calls a `from_dict` on data it does not trust: of `Element` for every class, of `Job` for those under `Job`. D3 is
  the answer to it, and it is a sentence in a guide, not a check.
- To add a list later would be possible in a minor release, as something a program asks for.

## Alternatives considered

- **Require every class to be allowed by name or prefix.** The set of classes would be explicit. See D1 for what it costs and whom it helps.
- **An argument, `Element.from_dict(data, allowed=[...])`.** It says what D2 says, for more than one class at a time. Nobody has asked for that. A
  base class that the wanted ones share does the same.
- **Refuse a class whose construction does something.** Python can not tell.
- **Let `X.from_dict` give an `X` alone.** A list of messages of several classes, which is what a Branch saves, could not be read with one call, and
  a program that wants this has `model_validate`.
- **Leave P2.** It costs nothing. A caller who wants to be sure then has to look at the name in the metadata before the call, and few will.

## Amendment 1 (2027-01-02): each decision names its tests

D1, D2 and D3 say when they are violated and which tests would fail. The context no longer names `Log`, a class that is not in 2.0. What is decided
is the same.
