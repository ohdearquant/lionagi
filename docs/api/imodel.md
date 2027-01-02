# Models

`chat_model` of a Branch is the text `"provider/model"`, or an `iModel` when there is more to say:

<!-- the model answers: ["Hello."] -->
```python
from lionagi import Branch, iModel

model = iModel(
    provider="openai",
    model="gpt-4.1-mini",
    temperature=0,
    max_tokens=500,
    concurrency_limit=8,
)
branch = Branch(chat_model=model)
assert await branch.chat("Say hello.") == "Hello."
```

Any keyword `iModel` does not take for itself is an option of the requests. An operation takes the same ones for its
own requests: `branch.chat("...", temperature=1)`. A function as the model takes none, and a command-line agent only those of
its program.

## Providers

| Provider | Key |
|---|---|
| `openai`, `openai_responses` | `OPENAI_API_KEY` |
| `anthropic` | `ANTHROPIC_API_KEY` |
| `gemini` | `GEMINI_API_KEY` |
| `openrouter` | `OPENROUTER_API_KEY` |
| `deepseek` | `DEEPSEEK_API_KEY` |
| `groq` | `GROQ_API_KEY` |
| `nvidia_nim` | `NVIDIA_NIM_API_KEY` |
| `perplexity` | `PERPLEXITY_API_KEY` |
| `ollama` | none; `OLLAMA_API_KEY` with `base_url="https://ollama.com/v1"` |
| `claude_code`, `codex` | the program's own sign-in |

A key is read from the environment, or else from `.secrets.env`, `.env.local` or `.env` in the directory the program
started in, or from `~/.lionagi/.env`. `api_key=` gives it directly.

With no model named, the settings `LIONAGI_CHAT_PROVIDER` and `LIONAGI_CHAT_MODEL` choose it, `openai` and
`gpt-4.1-mini` when they are not set.

## Another server

Any server that speaks the OpenAI chat protocol is named by its address:

```python
from lionagi import iModel

model = iModel(
    provider="my-server",
    model="my-model",
    base_url="http://127.0.0.1:8000/v1",
    openai_compatible=True,
)
assert model.model_name == "my-model"
```

The address may be `http://` for a server on your own network or in another container. **A key given over plain http can be
read on the way, and so can what is asked and answered.** The key in a provider's own variable is never sent so: with
`provider="openai"`, an `http://` address of another machine and `OPENAI_API_KEY` set, the model is refused until you give
`api_key=`. For a server that takes none, give a word of eight characters or more that is not the name of a variable, such
as `"not-needed"`. An `http://` written by mistake for a public address is taken too.

A provider of the table is asked at another address in the same way, such as a company's gateway that speaks its
protocol:

```python
from lionagi import iModel

model = iModel(
    provider="anthropic",
    model="claude-haiku-5-5",
    base_url="https://gateway.example/v1",
    api_key="GATEWAY_KEY",
)
assert model.base_url == "https://gateway.example/v1"
```

The server is sent that provider's requests, at the path the provider has for them: `/messages` for Anthropic,
`/responses` for OpenAI's Responses, and `/models/...` for Gemini, where the address ends in `/v1beta` as Google's does.

**Without `api_key=` the key in the provider's own variable is sent there, when it is set.** Give the gateway's own key
where it has one. OpenRouter's key goes to no other server, so there `api_key=` is required. What a call cost is unknown
at a gateway of Anthropic, since the prices lionagi has are Anthropic's own, and a `cost_budget` does not count it.

Perplexity documents that its Agent API takes the requests of OpenAI's Responses. lionagi has not been run against it:

```python
from lionagi import iModel

model = iModel(
    provider="openai_responses",
    model="perplexity/sonar",
    base_url="https://api.perplexity.ai/v1",
    api_key="PERPLEXITY_API_KEY",
)
```

## Headers

`headers=` is a table of headers that go with every request. A gateway may ask for one to sign you in, and some features
of a provider are turned on by one:

```python
from lionagi import Branch, iModel

model = iModel(
    provider="openai",
    model="gpt-4.1-mini",
    base_url="https://gateway.example/v1",
    headers={"X-Gateway-Auth": "Bearer a-made-up-word", "X-Team": "research"},
)
branch = Branch(chat_model=model)
```

One chat adds its own with `branch.chat(..., headers={"X-Trace": "42"})`. They go beside the model's, and in place of one of
the same name. With `headers=None` that chat sends none of the model's.

A header the request has already is refused: `Content-Type`, `Host`, `anthropic-version`, and the one the key goes in. That
one is `Authorization`, or `x-api-key` for Anthropic and `x-goog-api-key` for Gemini. Give a key as `api_key=`. A server that
wants something else in that header is named with `openai_compatible=True` and no key.

A value of eight characters or more is taken out of every error and of what is recorded of a call, where it stands whole. An
answer is left as the model wrote it. `to_dict` writes the names and no value, so a saved model is made again with
`iModel.from_dict(data, headers={...})`, and is refused without `headers=`. Command-line agents take no headers.

## A function as the model

A function that takes the messages and returns the reply is a model too. It may be async. `Reply` says what the call
cost, which a run counts against its `cost_budget`:

```python
from lionagi import Branch
from lionagi.runtime import Reply


async def my_model(messages):
    return Reply(f"{len(messages)} messages", cost=0.001)


branch = Branch(chat_model=my_model)
assert "messages" in await branch.chat("hello")
```

## Command-line agents

`claude_code` and `codex` run the agent's program for each turn, and give it the Branch's tools. The program has to
be installed and signed in. Three run at once unless `concurrency_limit` says otherwise, in a [flow](flow.md) too.

The first time a release of Claude Code is met, lionagi makes one short call on your login, with none of your text in
it. It reads what the program sent, and refuses a release that offers the model any tool but the Branch's. The result is
kept for a day under `~/.lionagi/checks`, or under `LIONAGI_HOME` when that is set.

While Claude Code calls tools it writes the prompts and replies of its session to a file under `~/.claude/projects`.
lionagi removes the files of the sessions it opened after the run, or when your program exits. The messages are on the
Branch and in its [store](storage.md). To leave the files for a tool that reads them, such as one that counts usage or
shows transcripts, make the model with `keep_sessions=True`.

Of your program's environment the agent's program is given `HOME`, `USER`, `LOGNAME`, `PATH`, `SHELL`, `TMPDIR`, `LANG`,
`LC_ALL`, `LC_CTYPE` and `TZ`, and nothing else. A key, a proxy or certificate setting, `CLAUDE_CONFIG_DIR` and
`CODEX_HOME` do not reach it by being set: give an `env` that holds them, and the names above that it needs. That
program, and any command it starts, can read all that `env` holds, so put in it only what the agent needs.

Claude Code adds text of its own to every request. The model is told the directory it runs in and the operating system,
and, on the machine's own sign-in, the email address of the account. It can repeat these in an answer, and Claude Code
has no setting to leave the address out. Where other people read the answers, run on a token instead, which
`claude setup-token` makes:

```python
import os

from lionagi import iModel

model = iModel(
    provider="claude_code",
    env={
        "HOME": os.environ["HOME"],
        "PATH": os.environ["PATH"],
        "CLAUDE_CODE_OAUTH_TOKEN": os.environ["CLAUDE_CODE_OAUTH_TOKEN"],
    },
)
```

An `iModel` makes a backend for each run, whether or not the run calls tools, and each backend has an empty
configuration directory of its own, which names no account and goes with it. A `ClaudeCode` or `ClaudeCodeSession` that
you make yourself and give to a Branch as its model is one backend, so all its runs share one directory.

`env` is the whole environment of the program. With a `CLAUDE_CONFIG_DIR` in it that directory is used as it is, and
`keep_sessions=True` asks for one. Without one, a token that is empty is refused, since Claude Code would go on with the
machine's own sign-in.

## Limits

A provider's refusal for its rate is waited out as the provider asks, for two minutes at most, and tried again, up to
four times. So is a request that failed on the way, that timed out, or that the provider could not serve. Where the
provider says in `X-Should-Retry` whether to ask again, that is done.

`concurrency_limit` bounds how many requests of a model are under way at once, over every Branch that uses it. `timeout` is
the seconds one request may take, 600 when left out, and each try has as many. `deadline` is for all the tries together.
Neither is for a function: put `asyncio.wait_for` around what it waits for.

## When a call fails

The operation raises an `ExecutionError`. Only `parse` does not: it returns the text it was given, with the reason. What the provider or your function raised is its `__cause__`. When a server
refused the request, `details` has the HTTP status:

```python
from lionagi import Branch, ExecutionError
from lionagi.testing import ErrorResponse, scripted_imodel

branch = Branch(chat_model=scripted_imodel([ErrorResponse(kind="rate_limit")]))
try:
    await branch.chat("Hello?")
except ExecutionError as error:
    assert error.details["status"] == 429
else:
    raise AssertionError("the call was to fail")
```

Where the model declined to answer, `details["declined"]` is `True` and the text says why, if the provider did. It is
asked once, since the same model mostly declines again, and another model may answer. An answer the provider broke off,
as its filter does, is asked for again, up to four times as well, and then fails. Each try is billed. What had been written by then is not returned.

The support of a provider asks for the id of a request. An answer has it, with the rate limits the provider told of, in
`metadata["model_response"]["limits"]`. After a refusal the headers of the response are in `error.__cause__.headers`.

A call whose input is over the model's `max_input_tokens` is not sent, and raises `InputTokenCapError`, which is an
`ExecutionError` too.

## Reference

::: lionagi.iModel
    options:
      members:
        - copy
        - to_dict
        - from_dict
