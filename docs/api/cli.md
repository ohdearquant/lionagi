# The command line

`lion` runs the agents of a directory: one task, a conversation, or a flow of several steps. It comes with the extra
`cli`:

```bash
uv add "lionagi[cli]>=2.0.0a1"
lion run "What is an actor?" --model openai/gpt-4.1-mini
```

Until 2.0.0a1 is released, both extras are installed from a checkout, with `uv sync --all-extras`. The `li` command of 1.x is another program, and its files are not read by this one.

## A project

A project is a directory with a folder `.lionagi` in it. Without the folder, `lion` uses the one in your home, which is
`~/.lionagi`, or the one `LIONAGI_HOME` names. It holds:

| File | Holds |
|---|---|
| `profiles.toml` | the profiles: a model with its instructions and its tools |
| `flows.toml` | the flows, whose steps are runs of profiles |
| `runs.db` | what ran. It is made at the first run, with a `.gitignore` for it in a project of its own |

`-C` or `--dir` names another directory than the one you are in.

## Profiles

```toml
# .lionagi/profiles.toml
[profile.reviewer]
description = "Reads the code and says what is wrong"
model = "anthropic/claude-sonnet-5-6"
system = "You review code. Name the file and the line of each fault."
tools = ["read", "list_dir", "search"]
options = { temperature = 0.2 }
bounds = { max_turns = 30 }
```

Every key may be left out. A key that is not one of these is refused.

| Key | What it is |
|---|---|
| `description` | what the profile is for, shown where the profiles are listed |
| `model` | the provider and the model; the one of your [settings](imodel.md) when left out |
| `system` | its instructions |
| `tools` | what it may use: `read`, `read_lines`, `list_dir`, `search`, `edit`, `write`, `bash`, `web_fetch` |
| `options` | any keyword of [`iModel`](imodel.md) |
| `bounds` | the limits of a run, such as `max_turns`, `time_budget` in seconds and `cost_budget` in dollars |

The file tools work in the project's directory. `bash` runs any command with your rights: see
[tools](tools.md).

## Flows

```toml
# .lionagi/flows.toml
[flow.review]

[[flow.review.step]]
name = "plan"
profile = "reviewer"
say = "Which files of {area} should be reviewed? Give them as a list `files`."

[[flow.review.step]]
name = "read"
profile = "reviewer"
each = "plan.output.files"
say = "Review {item}."
```

A name in braces is a variable you give with `--var`, or `<step>.text` or `<step>.output` of an earlier step. A step with
`each` is one run for each item of a list, four at a time. The output of the last step is the flow's.

## Commands

| Command | Does |
|---|---|
| `lion run TEXT` | gives a profile one task. `-p` names the profile, `-m` another model. `-` reads the task from standard input |
| `lion chat` | a conversation. `--resume ID` goes on from an earlier run, and `--resume last` from the latest |
| `lion flow NAME --var KEY=VALUE` | runs a flow |
| `lion profiles` | lists the profiles and flows |
| `lion runs` | lists the latest runs and flows |
| `lion show [ID]` | the output of a run, the latest when left out. `--record` prints all that was said and done in it |

The answer goes to standard output, and what the run does on the way to standard error, so the answer can be piped:

```bash
git diff | lion run - -p reviewer > review.md
```

`--json` prints the whole row of the run. `run` and `flow` end with 0 when the run succeeded, with 1 when it did not, and
with 130 after Ctrl-C. `show` ends with 0 when it finds the run, however that run ended.

## From Python

The command is a thin program over `lionagi.project`, which needs no extra:

<!-- the model answers: ["An actor runs a model with tools."] -->
```python
import tempfile
from pathlib import Path

from lionagi.project import Project

with tempfile.TemporaryDirectory() as folder:
    Path(folder, ".lionagi").mkdir()
    Path(folder, ".lionagi/profiles.toml").write_text(
        '[profile.teacher]\nmodel = "openai/gpt-4.1-mini"\nsystem = "Answer in one sentence."\n'
    )
    with Project(folder) as project:
        run = await project.run("What is an actor?", "teacher")
        row = await project.result(run.id)
        assert (row["outcome"], row["output"]) == ("success", "An actor runs a model with tools.")
```
