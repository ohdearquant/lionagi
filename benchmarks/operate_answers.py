"""How many answers of `Branch.operate` are right, for a model and a checkout of lionagi.

Eight tasks with an answer that a program can check, each asked with other data every time. `ask` writes a line of
JSON for each answer, and `judge` compares the lines of two checkouts:

    PYTHONPATH=old python benchmarks/operate_answers.py ask --out old.jsonl --model anthropic/claude-haiku-5-5
    PYTHONPATH=new python benchmarks/operate_answers.py ask --out new.jsonl --model anthropic/claude-haiku-5-5
    python benchmarks/operate_answers.py judge --old old.jsonl --new new.jsonl

`ask` calls the providers and costs money. Started again with the same file, it asks only what has no line yet.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

import lionagi
from lionagi import Branch, iModel
from lionagi.runtime.record import Kind

__all__ = ("TASKS", "Asked", "answered", "judged", "price", "stock", "mayor", "weather")

TRIES = 4  # of a provider that fails: an answer that never came is not a wrong one

# --- the tools -----------------------------------------------------------------------------------


def _figure(text: str, low: int, high: int) -> int:
    return low + sum(ord(c) * (i + 7) for i, c in enumerate(text)) % (high - low)


def stock(code: str) -> int:
    """How many pieces of an article are in stock."""
    return _figure(code, 10, 900)


def price(code: str) -> int:
    """What one piece of an article costs, in euros."""
    return _figure(code, 11, 97)


def weather(city: str) -> str:
    """The weather in a city now."""
    return f"{_figure(city, 1, 30)} degrees"


def mayor(city: str) -> str:
    """The name of the mayor of a city."""
    return f"mayor no. {_figure(city, 1, 90)}"


# --- the forms -----------------------------------------------------------------------------------


class Person(BaseModel):
    name: str
    city: str
    born: int = Field(description="the year")
    job: str


class Address(BaseModel):
    street: str = Field(description="with the number")
    city: str


class Customer(BaseModel):
    name: str
    address: Address


class Order(BaseModel):
    number: int
    paid: bool
    customer: Customer


class Item(BaseModel):
    name: str
    count: int
    price: float = Field(description="of one")


class Receipt(BaseModel):
    items: list[Item]


class Rating(BaseModel):
    stars: int = Field(ge=1, le=5)
    share: float = Field(ge=0, le=1, description="of the readers who would see it again")


class Count(BaseModel):
    total: int


class Place(BaseModel):
    city: str
    country: str


# --- the tasks -----------------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class Asked:
    """What `operate` is given, and what is right: the fields of the answer and the calls made for it."""

    instruction: str
    context: str | None = None
    form: type[BaseModel] | None = None
    right: dict[str, Any]
    calls: tuple[tuple[Callable[..., Any], str], ...] = ()
    tools: tuple[Callable[..., Any], ...] = ()
    reason: bool = False


NAMES = (
    "Ada Moreau",
    "Jon Vidal",
    "Mira Holt",
    "Tomas Brandt",
    "Ines Okafor",
    "Pavel Lind",
    "Rosa Quinn",
)
PLACES = (
    ("Oslo", "Norway"),
    ("Lisbon", "Portugal"),
    ("Nairobi", "Kenya"),
    ("Lima", "Peru"),
    ("Hanoi", "Vietnam"),
    ("Vienna", "Austria"),
    ("Ottawa", "Canada"),
    ("Prague", "Czechia"),
    ("Accra", "Ghana"),
    ("Dublin", "Ireland"),
    ("Athens", "Greece"),
)
OTHER_NAMES = {"Czechia": "Czech Republic"}  # as right as the first
JOBS = ("baker", "pilot", "nurse", "mason", "teacher")
GOODS = ("bread", "milk", "rope", "paint", "soap", "nails", "rice", "honey", "paper")


def _code(n: int) -> str:
    return f"{'KLMNPQR'[n % 7]}-{100 + 37 * n}"


def flat(n: int) -> Asked:
    name, city, born, job = NAMES[n % 7], PLACES[n % 11][0], 1931 + 3 * n, JOBS[n % 5]
    now = PLACES[(n + 5) % 11][0]
    text = f"{name} is a {job} in {now}. Born in {city} in {born}, {name} came there {20 + n} years later."
    right = {"name": name, "city": city, "born": born, "job": job}
    asked = "Who is this? The city is the one of birth."
    return Asked(instruction=asked, context=text, form=Person, right=right)


def nested(n: int) -> Asked:
    name, city, street = NAMES[(n + 2) % 7], PLACES[(n + 4) % 11][0], f"{3 + n} Mill Lane"
    paid = n % 2 == 0
    how = "was paid by card on the same day" if paid else "has not been paid yet"
    text = f"Order {5200 + 7 * n} {how}. It goes to {name}, who lives at {street} in {city}."
    customer = {"name": name, "address": {"street": street, "city": city}}
    right = {"number": 5200 + 7 * n, "paid": paid, "customer": customer}
    return Asked(instruction="Write down this order.", context=text, form=Order, right=right)


def listed(n: int) -> Asked:
    items = [
        {
            "name": GOODS[(n + 2 * i) % 9],
            "count": 1 + (n + i) % 6,
            "price": round(1.25 + 0.35 * (n + 3 * i), 2),
        }
        for i in range(3 + n % 3)
    ]
    text = "\n".join(f"{i['count']} x {i['name']} at {i['price']:.2f}" for i in items)
    asked = "List what was bought, in the order of the receipt."
    return Asked(instruction=asked, context=text, form=Receipt, right={"items": items})


def bounded(n: int) -> Asked:
    stars, share = 1 + n % 5, 41 + 2 * (n % 30)
    text = (
        f"The film got {2 * stars} of 10 points. {share} percent of the readers would see it again."
    )
    right = {"stars": stars, "share": share / 100}
    return Asked(instruction="Rate the film from 1 to 5.", context=text, form=Rating, right=right)


def reasoned(n: int) -> Asked:
    boxes, each, lost = 4 + n, 12 + n % 4, 3 + 2 * n
    text = f"{boxes} boxes arrive with {each} pens in each. {lost} pens are given away. Then 2 are given back."
    right = {"total": boxes * each - lost + 2}
    asked = "How many pens are there at the end?"
    return Asked(instruction=asked, context=text, form=Count, right=right, reason=True)


def one_tool(n: int) -> Asked:
    code = _code(n)
    asked = f"Look up with the tool how many pieces of article {code} are in stock."
    return Asked(instruction=asked, right={}, calls=((stock, code),), tools=(stock, price))


def two_tools(n: int) -> Asked:
    city, country = PLACES[(n + 6) % 11]
    asked = (
        f"I write a page about {city}. Fetch its weather and its mayor with the tools, both, and give me the city "
        "and the country it is in."
    )
    calls = ((weather, city), (mayor, city))
    right = {"city": city, "country": country}
    return Asked(instruction=asked, form=Place, right=right, calls=calls, tools=(weather, mayor))


def needs_result(n: int) -> Asked:
    code, pieces = _code(n + 3), 2 + n % 7
    asked = f"What do {pieces} pieces of article {code} cost together, in euros? The tool knows the price of one."
    right = {"total": pieces * price(code)}
    return Asked(instruction=asked, form=Count, right=right, calls=((price, code),), tools=(price,))


TASKS: dict[str, Callable[[int], Asked]] = {
    "flat": flat,
    "nested": nested,
    "list": listed,
    "bounds": bounded,
    "reason": reasoned,
    "one tool": one_tool,
    "two tools": two_tools,
    "needs a result": needs_result,
}


# --- asking --------------------------------------------------------------------------------------


class Counted(iModel):
    """A model that keeps the backends made for its runs, each with a list of its calls."""

    made: list[Any]

    def backend(self, *args: Any, **given: Any) -> Any:
        made = super().backend(*args, **given)
        self.made.append(made)
        return made


def _same(got: Any, right: Any) -> bool:
    if isinstance(right, dict):
        return isinstance(got, dict) and all(_same(got.get(k), v) for k, v in right.items())
    if isinstance(right, list):
        return isinstance(got, list) and len(got) == len(right) and all(map(_same, got, right))
    if isinstance(right, float):
        return isinstance(got, int | float) and math.isclose(got, right, abs_tol=1e-6)
    if isinstance(right, str):
        names = {right.casefold(), OTHER_NAMES.get(right, right).casefold()}
        return isinstance(got, str) and got.strip(" .").casefold() in names
    return type(got) is type(right) and got == right


def is_right(got: Any, asked: Asked) -> bool:
    if not isinstance(got, asked.form or BaseModel) or not _same(got.model_dump(), asked.right):
        return False
    if asked.reason and not getattr(got, "reason", None):
        return False
    made = [(r.function, r.output) for r in getattr(got, "action_responses", None) or ()]
    return all((tool.__name__, tool(given)) in made for tool, given in asked.calls)


async def answered(model: Any, asked: Asked) -> tuple[Any, Branch]:
    branch = Branch(chat_model=model, tools=list(asked.tools))
    given: dict[str, Any] = {"instruction": asked.instruction, "response_format": asked.form}
    if asked.context is not None:
        given["context"] = asked.context
    if asked.tools:
        given["actions"] = True
    if asked.reason:
        given["reason"] = True
    return await branch.operate(**given), branch


async def _said(branch: Branch) -> list[str]:
    """What the model wrote in each of its turns, as the store of the Branch has it."""
    runs = dict.fromkeys(m.metadata["run"] for m in branch.messages if "run" in m.metadata)
    kept = [entry for run in runs for entry in await branch.actor.store.history(run)]
    return [str(entry.content) for entry in kept if entry.kind is Kind.TEXT]


async def _row(name: str, task: str, n: int) -> dict[str, Any]:
    asked, row = TASKS[task](n), {"model": name, "task": task, "n": n}
    for again in range(TRIES):
        model = Counted(model=name)
        model.made = []
        try:
            got, branch = await answered(model, asked)
            break
        except Exception as e:  # noqa: BLE001
            error = f"{type(e).__name__}: {e}"[:500]
            await asyncio.sleep(2**again)
        finally:
            await model.close()
    else:
        return {**row, "error": error}
    calls = [call for made in model.made for call in made.calls]
    usage = [call.get("usage") or {} for call in calls]
    said = await _said(branch)
    return {
        **row,
        "right": is_right(got, asked),
        "requests": len(calls),
        "tokens in": sum(u.get("prompt_tokens") or 0 for u in usage),
        "tokens out": sum(u.get("completion_tokens") or 0 for u in usage),
        "repaired": len(calls) - 1 - sum("<lact" in turn for turn in said[:-1]),
        "dollars": sum(call.get("total_cost_usd") or 0 for call in calls),
        "got": got.model_dump(mode="json") if isinstance(got, BaseModel) else str(got),
        "said": said,
    }


def _rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def ask(out: Path, models: list[str], times: int, at_once: int) -> int:
    print(f"lionagi of {Path(lionagi.__file__).parent}")
    had = _rows(out) if out.exists() else []
    done = {(r["model"], r["task"], r["n"]) for r in had if "error" not in r}
    places, failed = asyncio.Semaphore(at_once), 0

    async def one(*what: Any) -> None:
        nonlocal failed
        async with places:
            row = await _row(*what)
        failed += "error" in row
        with out.open("a", encoding="utf-8") as file:
            file.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")

    wanted = [(model, task, n) for n in range(times) for task in TASKS for model in models]
    async with asyncio.TaskGroup() as group:
        for what in wanted:
            if what not in done:
                group.create_task(one(*what))
    print(f"{len(wanted)} asked for, {len(done)} there before, {failed} failed")
    return 1 if failed else 0


# --- judging -------------------------------------------------------------------------------------

FIGURES = ("right", "requests", "tokens in", "tokens out", "repaired", "dollars")


def judged(old: list[dict], new: list[dict]) -> tuple[list[str], bool]:
    """A table for each model, and whether the new answers are as good: at least as many right ones in all and to
    the task that needs a result, and on no model fewer by more than one in twenty."""
    of = [
        {(r["model"], r["task"], r["n"]): r for r in rows if "error" not in r}
        for rows in (old, new)
    ]
    if of[0].keys() != of[1].keys() or not of[0]:
        missing = sorted(of[0].keys() ^ of[1].keys())
        return [
            f"not judged: {len(missing)} answers are on one side only, such as {missing[:3]}"
        ], False
    sums = [defaultdict(lambda: dict.fromkeys(FIGURES, 0) | {"asked": 0}) for _ in of]
    for side, rows in zip(sums, of, strict=True):
        for (model, task, _), row in rows.items():
            for key in ((model, "all"), (model, task), ("all", "all"), ("all", task)):
                side[key]["asked"] += 1
                for figure in FIGURES:
                    side[key][figure] += row[figure]
    lines = [
        "| model | task | asked | " + " | ".join(FIGURES) + " |",
        "|---|---|---|" + "---|" * len(FIGURES),
    ]
    models = sorted({model for model, _, _ in of[0]})
    for model in (*models, "all"):
        for task in (*TASKS, "all"):
            a, b = (side[model, task] for side in sums)
            if a["asked"]:
                shown = (
                    f"{a[f]:.4g} -> {b[f]:.4g}" if f == "dollars" else f"{a[f]} -> {b[f]}"
                    for f in FIGURES
                )
                lines.append(f"| {model} | {task} | {a['asked']} | " + " | ".join(shown) + " |")

    def fewer(model: str, task: str) -> int:
        return sums[0][model, task]["right"] - sums[1][model, task]["right"]

    bars = {
        "right answers in all, at least as many": fewer("all", "all") <= 0,
        "right answers where a result is needed, at least as many": fewer("all", "needs a result")
        <= 0,
    }
    for model in models:
        room = sums[0][model, "all"]["asked"] // 20
        bars[f"right answers of {model}, no more than {room} fewer"] = fewer(model, "all") <= room
    lines += ["", *(f"- {'yes' if holds else 'NO'}: {bar}" for bar, holds in bars.items())]
    return lines, all(bars.values())


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    asks = commands.add_parser("ask")
    asks.add_argument("--out", type=Path, required=True)
    asks.add_argument(
        "--model", action="append", required=True, help="provider/model, once for each"
    )
    asks.add_argument("--times", type=int, default=10)
    asks.add_argument("--at-once", type=int, default=4)
    judges = commands.add_parser("judge")
    judges.add_argument("--old", type=Path, required=True)
    judges.add_argument("--new", type=Path, required=True)
    given = parser.parse_args()
    if given.command == "ask":
        return asyncio.run(ask(given.out, given.model, given.times, given.at_once))
    lines, holds = judged(_rows(given.old), _rows(given.new))
    print("\n".join(lines))
    return 0 if holds else 1


if __name__ == "__main__":
    raise SystemExit(main())
