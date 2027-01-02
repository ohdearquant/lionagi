"""A Branch copied, written as data and read back, with what lionagi 1.x wrote (ADR-0158 D8)."""

import copy
import gc
import json
import uuid
import weakref
from pathlib import Path

import pytest

from lionagi.backends.anthropic import Anthropic
from lionagi.backends.credentials import Environment
from lionagi.backends.gemini import Gemini
from lionagi.backends.openai_responses import OpenAIResponses
from lionagi.backends.openrouter import ChatCompletions
from lionagi.config import settings
from lionagi.conversation._messages import _instruction_of
from lionagi.conversation.branch import Branch
from lionagi.conversation.element import Element
from lionagi.conversation.message import ActionRequest, ActionResponse, System
from lionagi.conversation.model import iModel

from ._programs import New, held

KEY = "a.made.up.key"
# written by lionagi 1.5.0: a Branch in two forms and a clone of it, and a model of each provider
SAVED = json.loads((Path(__file__).parent / "data" / "saved_by_1x.json").read_text())


def read_file(path: str) -> str:
    """Read a file."""
    return path


async def talked(branch):
    """A question, a tool's call and its answer, then an answer the view shows instead of that one."""
    msgs = branch.msgs
    msgs.add(_instruction_of(instruction="one", sender=branch.user or "user", recipient=branch.id))
    asked = msgs.add(ActionRequest(content={"function": "read_file", "arguments": {"path": "a"}}))
    whole = msgs.add(ActionResponse.answering(asked, "all of it"))
    short = ActionResponse(
        content={"function": "read_file", "arguments": {"path": "a"}, "output": "a part"}
    )
    msgs.add(short)
    branch.metadata["current_progression"] = [branch.system.id, short.id]
    return asked, whole, short


# clones


async def test_a_clone_goes_on_by_itself():
    branch = New(system="Be brief.", user="someone", name="first").branch
    await talked(branch)
    before = branch.to_dict()
    made = branch.clone()
    assert held(made) == held(branch) and made.system is made.messages[0]
    assert [m.content.rendered for m in made.messages][:2] == [
        m.content.rendered for m in branch.messages
    ][:2]
    assert not {m.id for m in made.messages} & {m.id for m in branch.messages}
    assert {m.sender for m in made.messages} == {branch.id}
    assert {m.recipient for m in made.messages} == {made.id}
    assert (made.user, made.name) == ("someone", None)
    made.msgs.add(_instruction_of(instruction="two", sender="user", recipient=made.id))
    made.metadata["current_progression"].pop()
    assert branch.to_dict() == before


async def test_what_names_a_message_names_the_copy_in_a_clone():
    source = New(system="Be brief.").branch
    await talked(source)
    for _ in range(2):  # a clone of a clone too
        made = source.clone()
        system, _, asked, whole, short = made.messages
        assert asked.content.action_response_id == str(whole.id)
        assert whole.content.action_request_id == str(asked.id)
        assert list(made.progression) == [system.id, short.id]
        source = made


def test_a_clone_may_be_from_another_sender():
    branch = New(system="Be brief.").branch
    sender = str(uuid.uuid4())
    assert {str(m.sender) for m in branch.clone(sender=sender).messages} == {sender}
    with pytest.raises(ValueError, match="'nobody' is not a valid sender ID"):
        branch.clone(sender="nobody")


def test_a_clone_has_the_same_tools_and_models():
    chat, agent = iModel(model="openai/m", api_key=KEY), iModel(model="codex/m")
    made = Branch(chat_model=chat, parse_model=agent, tools=[read_file]).clone()
    assert made.chat_model is chat and list(made.tools) == ["read_file"]
    assert made.parse_model is agent
    assert Branch(chat_model=agent).clone().parse_model is agent
    made = Branch(chat_model=chat.to_dict())
    assert made.clone().chat_model is made.chat_model  # whichever of them asks for it first


async def test_a_clone_starts_a_record_of_its_own():
    made = New("first", "second")
    await made.branch.chat_and_record("one")
    other = made.branch.clone()
    await other.chat_and_record("two")
    assert len(made.sent[1]) == 3 and other._actor is not made.branch._actor
    assert len(made.branch.messages) == 2


# written and read back


@pytest.mark.parametrize("mode", ["python", "json", "db"])
async def test_a_saved_branch_comes_back(mode):
    model = iModel(model="openai/m", api_key=KEY, temperature=0.2)
    branch = Branch(
        user="someone", name="first", system="Be brief.", chat_model=model, tools=[read_file]
    )
    await talked(branch)
    data = branch.to_dict(mode=mode)
    if mode != "python":
        data = json.loads(json.dumps(data))
        assert KEY not in json.dumps(data)
    kept = json.dumps(data, default=str)
    back = Branch.from_dict(data)
    assert json.dumps(data, default=str) == kept  # what was given is not changed
    assert (back.id, back.created_at, back.user, back.name) == (
        branch.id,
        branch.created_at,
        "someone",
        "first",
    )
    assert [m.id for m in back.messages] == [m.id for m in branch.messages]
    assert back.system.id == branch.system.id and held(back).count("System") == 1
    assert type(back.progression) is tuple
    assert list(back.progression) == list(branch.progression)
    assert not back.tools
    assert back.chat_model.to_dict() == model.to_dict() and back.parse_model is back.chat_model


async def test_a_branch_written_as_text_comes_back_whole():
    branch = Branch(system="Be brief.", chat_model="openai/m")
    await talked(branch)
    text = branch.to_json()
    assert json.loads(text) == branch.to_dict(mode="json")
    assert json.loads(branch.to_json(decode=False, mode="python")) == json.loads(text)
    back = Branch.from_json(text)
    assert [m.id for m in back.messages] == [m.id for m in branch.messages]
    assert back.system.id == branch.system.id and back.chat_model.model == "m"


def test_a_branch_written_for_a_database_has_its_metadata_under_the_name_given():
    branch = Branch(system="Be brief.", chat_model="openai/m")
    data = branch.to_dict(mode="db", db_meta_key="kept")
    assert data["kept"]["lion_class"].endswith("Branch")
    assert not {"metadata", "node_metadata"} & set(data)
    assert "node_metadata" in branch.to_dict(mode="db")
    with pytest.raises(ValueError, match="Unsupported mode: xml"):
        branch.to_dict(mode="xml")


def test_a_branch_of_nothing_comes_back():
    data = Branch(chat_model="openai/m").to_dict()
    assert data["messages"] == {"collections": [], "progression": {"order": []}}
    assert "system" not in data and "parse_model" not in data
    assert len(Branch.from_dict(data).messages) == 0
    one = iModel(model="openai/m")
    assert "parse_model" not in Branch(chat_model=one, parse_model=one).to_dict()


def test_any_element_reader_reads_a_branch():
    branch = Branch(system="Be brief.", chat_model="openai/m")
    for mode in ("python", "json", "db"):
        back = Element.from_dict(branch.to_dict(mode=mode))
        assert type(back) is Branch and back.id == branch.id


def test_the_settings_of_a_model_are_always_written():
    branch = Branch(chat_model="openai/m", parse_model="openai/other")
    data = branch.to_dict()
    assert Branch.from_dict(data).parse_model.model == "other"


@pytest.mark.parametrize("gone", ["include_logs", "include_log_config", "include_request_options"])
@pytest.mark.parametrize("mode", ["python", "json", "db"])
def test_what_1x_let_a_program_choose_is_no_argument(mode, gone):
    branch = Branch(chat_model="openai/m")
    with pytest.raises(TypeError, match=rf"unexpected keyword argument '{gone}'"):
        branch.to_dict(mode=mode, **{gone: True})


async def test_a_clone_writes_which_branch_it_is_of():
    branch = New(system="Be brief.", user="someone").branch
    told = {
        "id": str(branch.id),
        "user": "someone",
        "created_at": branch.created_at,
        "progression": [str(branch.system.id)],
    }
    made = branch.clone()
    assert made.to_dict()["metadata"]["clone_from"] == told
    assert made.metadata["clone_from"] is branch


def test_a_clone_read_back_still_says_which_branch_it_is_of():
    branch = Branch(system="Be brief.", chat_model="openai/m")
    data = branch.clone().to_dict()
    back = Branch.from_dict(data)
    assert back.to_dict()["metadata"]["clone_from"] == data["metadata"]["clone_from"]
    again = back.clone()
    assert again.to_dict()["metadata"]["clone_from"]["id"] == str(back.id)


async def test_a_backend_is_given_again_when_its_branch_is_read():
    made = New("first", "second")
    await made.branch.chat_and_record("one")
    data = json.loads(json.dumps(made.branch.to_dict(mode="json")))
    assert data["chat_model"] == {"backend": f"{New.__module__}.New"}
    back = Branch.from_dict(data)
    with pytest.raises(
        ValueError, match=r"saved with .*New as its chat model.*give it as chat_model"
    ):
        await back.chat("two")
    assert await Branch.from_dict(data, chat_model=made).chat("two") == "second"
    assert [m["content"] for m in made.sent[1]][1] == "first"


def test_what_a_branch_is_read_from_is_not_changed():
    branch = Branch(system="Be brief.", chat_model="openai/m")
    data = branch.clone().to_dict()
    before = copy.deepcopy(data)
    Branch.from_dict(data)
    assert data == before


def test_a_model_given_goes_before_the_stored_one():
    data = Branch(chat_model="openai/m", parse_model="openai/n").to_dict()
    back = Branch.from_dict(data, chat_model="openai/o", parse_model="openai/p")
    assert (back.chat_model.model, back.parse_model.model) == ("o", "p")


def test_a_stored_model_is_made_when_it_is_used():
    data = Branch(chat_model="openai/m").to_dict() | {"chat_model": {"provider": "nobody"}}
    back = Branch.from_dict(data)
    assert back.to_dict()["chat_model"] == {"provider": "nobody"}
    with pytest.raises(ValueError, match="nobody"):
        back.chat_model  # noqa: B018


@pytest.mark.parametrize(
    "wrong, said",
    [
        ({"passw0rd": "a secret"}, "a name with no field"),
        ({"id": "a secret"}, "id: "),
        ({"created_at": "a secret"}, "created_at: "),
        ({"name": ["a secret"]}, "name: Input should be a valid string"),
    ],
)
def test_what_does_not_fit_is_refused_without_its_value(wrong, said):
    with pytest.raises(ValueError, match="does not validate") as e:
        Branch.from_dict(Branch(chat_model="openai/m").to_dict() | wrong)
    assert said in str(e.value) and e.value.__cause__ is None
    assert "secret" not in str(e.value) and "passw0rd" not in str(e.value)


# lionagi 1.x


def test_a_stored_view_names_only_what_is_stored():
    branch = Branch(system="Be brief.")
    said = branch.msgs.add(_instruction_of(instruction="one", sender="user", recipient=branch.id))
    branch.metadata["current_progression"] = [said.id]
    data = branch.to_dict(mode="json")
    data["metadata"]["current_progression"].append(str(uuid.uuid4()))
    assert [*Branch.from_dict(data).progression] == [branch.system.id, said.id]
    # lionagi 1.x saved the view as the dict of a Progression, its order inside.
    data["metadata"]["current_progression"] = {"order": [str(said.id), str(uuid.uuid4())]}
    assert [*Branch.from_dict(data).progression] == [branch.system.id, said.id]


@pytest.mark.parametrize("form", SAVED["branches"])
def test_a_branch_saved_by_1x_is_read(form):
    data = SAVED["branches"][form]
    back = Branch.from_dict(data)
    assert type(back) is Branch and str(back.id) == data["id"]
    assert held(back) == [
        "System",
        "Instruction",
        "AssistantResponse",
        "ActionRequest",
        "ActionResponse",
    ]
    assert [type(m) for m in back.messages].index(System) == 0 and back.system is back.messages[0]
    assert len(back.progression) == 4 and back.progression[0] == back.system.id
    assert (back.chat_model.model, back.chat_model.options) == (
        "gpt-4.1-mini",
        {"temperature": 0.2, "max_tokens": 100, "timeout": 600},
    )
    again = Branch.from_dict(back.to_dict())
    assert [m.id for m in again.messages] == [m.id for m in back.messages]
    if form == "clone":
        assert back.to_dict()["metadata"]["clone_from"] == data["metadata"]["clone_from"]
    else:  # its logs are left out
        assert data["logs"] and "logs" not in back.to_dict()


@pytest.mark.parametrize(
    "saved, backend, model, address",
    [
        ("openai", ChatCompletions, "gpt-4.1-mini", "https://api.openai.com/v1/chat/completions"),
        ("openai responses", OpenAIResponses, "gpt-6-luna", "https://api.openai.com/v1/responses"),
        ("anthropic", Anthropic, "claude-haiku-5-5", None),
        (
            "openrouter",
            ChatCompletions,
            "deepseek/deepseek-v4-flash",
            "https://openrouter.ai/api/v1/chat/completions",
        ),
        (
            "groq",
            ChatCompletions,
            "llama-3.3-70b-versatile",
            "https://api.groq.com/openai/v1/chat/completions",
        ),
        ("gemini", Gemini, "gemini-2.5-flash", None),
        ("ollama", ChatCompletions, "llama3", "http://localhost:11434/v1/chat/completions"),
        (
            "nvidia_nim",
            ChatCompletions,
            "m",
            "https://integrate.api.nvidia.com/v1/chat/completions",
        ),
        ("perplexity", ChatCompletions, "sonar", "https://api.perplexity.ai/chat/completions"),
        (
            "deepseek",
            ChatCompletions,
            "deepseek-chat",
            "https://api.deepseek.com/v1/chat/completions",
        ),
        ("openai elsewhere", ChatCompletions, "m", "https://my.server/v1/chat/completions"),
        ("a server of its own", ChatCompletions, "m", "https://my.server/v1/chat/completions"),
    ],
)
def test_a_model_saved_by_1x_calls_what_it_called(monkeypatch, saved, backend, model, address):
    data = SAVED["models"][saved]
    made = iModel.from_dict(data)
    to = made.backend()
    assert type(to) is backend and to.model == model and str(made.id) == data["id"]
    if address is not None:
        assert to.url == address
    assert made.max_input_tokens == data.get("max_input_tokens")
    assert iModel.from_dict(made.to_dict()).to_dict() == made.to_dict()
    if "my.server" in str(address):  # a stored address is sent no key
        assert to.credentials is None
    elif saved != "ollama":
        assert isinstance(to.credentials, Environment)


@pytest.mark.parametrize("saved", ["openai", "anthropic", "groq"])
def test_a_model_saved_by_1x_finds_its_key_in_a_dotenv_file(monkeypatch, tmp_path, saved):
    file = tmp_path / "here.env"
    monkeypatch.setattr(settings, "_dotenv_files", (file,))
    file.write_text(f"{saved.upper()}_API_KEY=of.file\n")
    for data in (SAVED["models"][saved], iModel.from_dict(SAVED["models"][saved]).to_dict()):
        made = iModel.from_dict(data)
        assert made.backend().credentials().value == "of.file"
        assert made.copy().backend().credentials().value == "of.file"


def test_a_model_saved_by_1x_is_refused_beside_accounts_with_budgets(monkeypatch):
    accounts = '[{"name": "a", "key_env": "KEY_A", "budget_usd": "5"}]'
    monkeypatch.setenv("ANTHROPIC_ACCOUNTS", accounts)
    with pytest.raises(ValueError, match="ANTHROPIC_ACCOUNTS is set"):
        iModel.from_dict(SAVED["models"]["anthropic"])
    assert iModel.from_dict(SAVED["models"]["anthropic"], api_key=KEY).provider == "anthropic"


@pytest.mark.parametrize(
    "saved, provider, model, effort, at_once",
    [
        ("claude_code", "claude_code", "opus", "high", 2),
        ("codex", "codex", "gpt-6-luna", "high", 3),
    ],
)
def test_an_agent_saved_by_1x_is_that_agent(saved, provider, model, effort, at_once):
    made = iModel.from_dict(SAVED["models"][saved])
    assert made.is_cli and (made.model, made.options["effort"]) == (model, effort)
    assert made.concurrency_limit == at_once and made.to_dict()["provider"] == provider


def _changed(saved="openai", *, endpoint=None, limits=None, **config):
    data = json.loads(json.dumps(SAVED["models"][saved]))
    data["endpoint"]["config"] |= config
    data["endpoint"] |= endpoint or {}
    data["processor_config"] |= limits or {}
    return data


@pytest.mark.parametrize(
    "data, name",
    [
        (SAVED["models"]["a limit of requests"], "interval"),
        (_changed(limits={"limit_tokens": 5}), "limit_tokens"),
        (_changed(endpoint={"retry_config": {"max_retries": 2}}), "retry_config"),
        (_changed(endpoint={"circuit_breaker": {"failure_threshold": 2}}), "circuit_breaker"),
        (_changed(client_kwargs={"proxy": "p"}), "client_kwargs"),
        (_changed(params={"a": 1}), "params"),
        (_changed(default_headers={"X-A": "a.made.up.key"}), "give headers= with X-A"),
        (_changed("a server of its own", auth_type="x-api-key"), "auth_type"),
    ],
)
def test_a_setting_of_1x_that_is_gone_is_refused_by_name(data, name):
    with pytest.raises((TypeError, ValueError), match=name) as e:
        iModel.from_dict(data)
    assert "made.up" not in str(e.value)


def test_a_model_saved_with_headers_is_made_with_those_given_again():
    saved = _changed(default_headers={"X-A": "old", "anthropic-version": "2023-06-01"})
    made = iModel.from_dict(saved, headers={"X-A": "new"})
    assert made.backend().headers == {"X-A": "new"}
    for name in ("anthropic-version", "Anthropic-Version"):
        sole = _changed("anthropic", default_headers={name: "2023-06-01"})
        assert iModel.from_dict(sole).backend().headers is None


@pytest.mark.parametrize("name", ["headers", "extra_headers"])
def test_headers_1x_saved_among_the_options_are_asked_for_too(name):
    kwargs = SAVED["models"]["openai"]["endpoint"]["config"]["kwargs"]
    saved = _changed(
        kwargs={**kwargs, name: {"X-A": "a.made.up.key"}}, default_headers={"X-B": "a.made.up.key"}
    )
    with pytest.raises(ValueError, match="give headers= with X-A, X-B$"):
        iModel.from_dict(saved)
    made = iModel.from_dict(saved, headers={"X-A": "new", "X-B": "new"})
    assert made.backend().headers == {"X-A": "new", "X-B": "new"}


def test_a_branch_whose_model_had_headers_is_loaded_and_given_a_model():
    branch = Branch(chat_model=iModel(model="openai/m", headers={"X-A": "a.made.up.word"}))
    data = json.loads(json.dumps(branch.to_dict()))
    assert "made.up" not in json.dumps(data)
    again = Branch.from_dict(data)
    with pytest.raises(ValueError, match="give headers= with X-A"):
        _ = again.chat_model.provider
    given = iModel(model="openai/m", headers={"X-A": "new"})
    assert Branch.from_dict(data, chat_model=given).chat_model.backend().headers == {"X-A": "new"}


def test_the_number_of_retries_1x_was_given_is_kept():
    assert iModel.from_dict(_changed(max_retries=0)).options["retries"] == 0
    assert "retries" not in iModel.from_dict(_changed(max_retries=3)).options


# let go


def test_a_branch_let_go_is_collected_with_its_messages():
    def made_and_let_go():
        branch = Branch(system="Be brief.", chat_model="openai/m", tools=[read_file])
        return [weakref.ref(x) for x in (branch, branch.msgs, branch.system)]

    refs = made_and_let_go()
    gc.collect()
    assert [ref() for ref in refs] == [None, None, None]
