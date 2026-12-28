"""A Branch, a tool, a hook and a flow, with a plain function in the place of the model.

It needs no key and no network, and each step prints what it did.

    python examples/without_a_model.py
"""

import asyncio

from lionagi import Branch, Session
from lionagi.operations.builder import OperationGraphBuilder

FILES = {"notes.txt": "buy milk", "plan.txt": "ship it"}


def model(messages) -> str:
    """Stands in for a model: it is given the messages and returns the text of the reply."""
    return f"I was sent {len(messages)} message(s)."


def delete(name: str) -> str:
    """Deletes a file."""
    del FILES[name]
    return f"deleted {name}"


def keep_the_plan(run, call, arguments):
    """Runs before each call of a tool. A text refuses the call and says why; None lets it go on."""
    return "the plan stays" if arguments.name == "plan.txt" else None


async def main() -> None:
    branch = Branch(chat_model=model, tools=[delete])
    session = Session(default_branch=branch)
    session.before(keep_the_plan)

    print("chat:   ", await branch.communicate("Hello"))

    for name in ("notes.txt", "plan.txt"):
        (done,) = await branch.act({"function": "delete", "arguments": {"name": name}})
        print("tool:   ", done.output)
    print("files:  ", sorted(FILES))

    @session.operation()
    async def double(number: int) -> int:
        return number * 2

    @session.operation()
    async def fail() -> None:
        raise ConnectionError("no answer")

    builder = OperationGraphBuilder()
    builder.add_operation("double", depends_on=[], number=21)
    builder.add_operation("fail", depends_on=[])
    graph = builder.get_graph()
    await session.flow(graph)
    for operation in graph.internal_nodes.values():
        print("flow:   ", operation.operation, operation.status.value, operation.response)


if __name__ == "__main__":
    asyncio.run(main())
