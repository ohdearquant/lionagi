"""A project directory whose profiles answer from a script."""

import json

__all__ = ("profile", "project_at")


def profile(folder, name, *answers, tools=(), more=""):
    """Adds `[profile.<name>]`, whose model gives *answers* in turn."""
    own = folder / ".lionagi"
    own.mkdir(exist_ok=True)
    script = own / f"{name}.json"
    script.write_text(
        json.dumps({"responses": [{"type": "text", "content": answer} for answer in answers]})
    )
    with open(own / "profiles.toml", "a") as file:
        file.write(
            f"[profile.{name}]\nmodel = 'scripted/x'\ntools = {json.dumps(list(tools))}\n"
            f"options = {{script = {json.dumps(str(script))}}}\n{more}\n"
        )


def project_at(folder):
    """One that answers, one that reads a file, one that goes on for a minute, and a flow of two steps."""
    (folder / "a.txt").write_text("hello\n")
    profile(folder, "plain", "Hi.", "Two.", more="description = 'says hi'")
    profile(folder, "reader", '<lact a>read(path="a.txt")</lact>', "It says hello.", tools=["read"])
    profile(folder, "slow", '<lact a>bash(command="sleep 60")</lact>', "Done.", tools=["bash"])
    profile(folder, "none")
    profile(folder, "plan", 'OUT{items: ["x", "y"]}')
    profile(folder, "work", "OUT{r: 1}", "OUT{r: 2}")
    # One item at a time: both take the next answer of one script.
    (folder / ".lionagi/flows.toml").write_text(
        "[flow.f]\nparallel = 1\n[[flow.f.step]]\nname = 'plan'\nprofile = 'plan'\nsay = 'plan {topic}'\n"
        "[[flow.f.step]]\nname = 'work'\nprofile = 'work'\neach = 'plan.output.items'\nsay = 'do {item}'\n"
    )
    return folder
