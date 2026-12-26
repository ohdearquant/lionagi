"""An input may hold images (ADR-0158 D7): the model is sent them in their places among its texts, the store
keeps them, a backend that sends none is never asked, and each counts for a fixed size."""

import asyncio
import json

import pytest

from lionagi.runtime import (
    Actor,
    Entry,
    Handle,
    Image,
    Inbound,
    Kind,
    Message,
    Profile,
    RunRequest,
    Success,
)
from lionagi.runtime.actor import JobError, _tokens
from lionagi.runtime.chat import line
from lionagi.runtime.checkpoint import entry_of, entry_row
from lionagi.runtime.record import IMAGE_TOKENS
from tests.runtime.stores import store as fresh_store

__all__ = ()

pytestmark = pytest.mark.usefixtures("each_store")

PLAIN = Profile("p", language="plain")
DATA = "iVBORw0KGgo="
PNG = Image(f"data:image/png;base64,{DATA}")
CAT = Image("https://example.com/cat.png", detail="low")


class Seeing:
    """A backend that sends images, and what each call was sent."""

    images = True

    def __init__(self, reply="a cat"):
        self.reply, self.sent = reply, []

    def __call__(self, messages):
        self.sent.append(messages)
        return self.reply


def ask(*inputs, profile=PLAIN, backend=None, actor=None):
    """One run over the inputs: the actor, the run and the last message its last call was sent."""
    actor, backend = actor or Actor("seer", store=fresh_store()), backend or Seeing()
    run = asyncio.run(actor.run(profile, RunRequest(inputs=inputs), backend))
    return actor, run, [m for m in backend.sent[-1] if m.role == "user"]


# --- an image ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/cat.png",
        "HTTP://example.com",
        "http://[::1]:8080/a?b=c#d",
        "data:image/png;base64,AAAA",
        "data:image/jpg;base64,AAA=",
        "data:image/jpeg;base64,AA==",
        "data:image/gif;base64,a+/9",
        "data:image/webp;base64,AAAA",
    ],
)
def test_an_image_is_an_address_or_the_picture_itself(url):
    assert Image(url).url == url and Image(url).detail == "auto"


@pytest.mark.parametrize(
    "url",
    [
        "",
        "iVBORw0KGgo=",
        "file:///etc/passwd",
        "ftp://example.com/cat.png",
        "https://",
        "https:///cat.png",
        "https://example.com/a cat.png",
        "https://example.com/\x00",
        "https://example.com/cat.png\n",
        "data:image/png;base64,AAAA\n",
        "data:image/png;base64,",
        "data:image/png;base64,A===",
        "data:image/png,AAAA",
        "data:image/svg+xml;base64,AAAA",
        "data:text/html;base64,AAAA",
        7,
        None,
    ],
)
def test_anything_else_is_refused_as_an_image(url):
    with pytest.raises(ValueError, match="^an image is an http"):
        Image(url)


def test_a_refused_image_is_quoted_short_and_a_detail_off_the_list_is_named():
    with pytest.raises(ValueError) as refused:
        Image("data:image/bmp;base64," + "A" * 100_000)
    assert "data:image/bmp" in str(refused.value) and len(str(refused.value)) < 200
    with pytest.raises(ValueError, match="image detail 'huge' is not one of auto, low, high"):
        Image("https://example.com/cat.png", detail="huge")


def test_an_image_shows_its_address_and_never_a_whole_picture():
    assert repr(CAT) == "Image('https://example.com/cat.png', detail='low')"
    shown = repr(Image("data:image/png;base64," + "A" * 100_000))
    assert shown.startswith("Image('data:image/png;base64,AAA") and len(shown) < 120


def test_a_picture_given_itself_says_its_type_and_its_data():
    assert PNG.data == ("image/png", DATA)
    assert Image("data:image/jpg;base64,AAAA").data == ("image/jpeg", "AAAA")
    assert CAT.data is None and Image("https://example.com/;base64,AAAA").data is None


# --- what the model is sent --------------------------------------------------------------------


def test_a_plain_chat_sends_an_input_as_written_with_its_images_in_their_places():
    _, run, (sent,) = ask(("what is this?", PNG, "and this?", CAT))
    assert run.outcome == Success("a cat")
    assert sent.content == "what is this?\n\nand this?"
    assert sent.parts == ("what is this?", PNG, "and this?", CAT)


def test_a_picture_may_be_the_whole_question_and_blank_text_is_not_sent():
    _, _, (sent,) = ask((PNG,))
    assert (sent.content, sent.parts) == ("", (PNG,))
    _, _, (sent,) = ask((" \n", PNG))
    assert (sent.content, sent.parts) == ("", (PNG,))


def test_a_part_that_is_no_text_is_sent_as_text_and_a_sequence_without_images_as_before():
    _, _, (sent,) = ask(["page", 3, PNG])
    assert (sent.content, sent.parts) == ("page\n\n3", ("page", "3", PNG))
    _, _, (sent,) = ask(("a", "b"))
    assert (sent.content, sent.parts) == ('["a", "b"]', ())


def test_a_run_that_acts_sends_an_input_under_its_name():
    acting, done = Profile("p"), "OUT{seen: 1}"
    _, run, sent = ask(("what is this?", PNG), profile=acting, backend=Seeing(done))
    assert run.output == {"seen": 1}
    asked = next(m for m in sent if m.parts)
    assert asked.content == "[_in0] what is this?"
    assert asked.parts == ("[_in0] what is this?", PNG)
    _, _, sent = ask((PNG, "what is this?"), profile=acting, backend=Seeing(done))
    asked = next(m for m in sent if m.parts)
    assert asked.parts == ("[_in0]", PNG, "what is this?")
    assert asked.content == "[_in0]\n\nwhat is this?"


def test_a_message_that_arrives_may_hold_images_and_a_pointer_to_it_is_its_text():
    actor = Actor("seer", store=fresh_store())
    actor.inbox.append(Inbound(Handle("h1"), ("look", CAT), "console", "-", None))
    _, run, sent = ask(profile=Profile("p"), backend=Seeing("OUT{said: *_in0}"), actor=actor)
    assert next(m for m in sent if m.parts).parts == ("[_in0 from console] look", CAT)
    assert run.output == {"said": "look"}


# --- a backend that sends none -----------------------------------------------------------------


@pytest.mark.parametrize("language", ["plain", "core"])
@pytest.mark.parametrize("says", [None, False, "yes"])
def test_a_backend_that_sends_no_images_is_not_asked(language, says):
    actor, runs = Actor("seer", store=fresh_store()), []
    actor.bus.subscribe("run.started", lambda ev: runs.append(ev.payload["run"]))

    def blind(messages):
        pytest.fail("a call was made")

    if says is not None:
        blind.images = says
    profile = Profile("p", language=language)
    with pytest.raises(
        JobError, match=r"holds an image, .*\(function\) sends none: it was not called"
    ):
        asyncio.run(actor.run(profile, RunRequest(inputs=(("what?", PNG),)), blind))
    (run,) = runs
    row = asyncio.run(actor.store.result(run))
    assert row["outcome"] == "failed" and row["error"].startswith(
        "JobError: the conversation holds"
    )
    assert asyncio.run(actor.store.calls(run)) == [] and actor.runs == {}


# --- what is kept ------------------------------------------------------------------------------


def test_the_store_keeps_the_images_and_reads_them_back():
    actor, run, _ = ask(("what is this?", PNG, CAT))
    history = asyncio.run(actor.store.history(run.id))
    assert history[0].content == ("what is this?", PNG, CAT)
    row = asyncio.run(actor.store.messages(run.id))[0]
    assert row["text"] == "what is this?" and row["raw"].count(DATA) == 1
    # and a later chat is sent them again
    said = tuple(e for e in history if e.kind is not Kind.SYSTEM)
    backend, request = Seeing("a dog"), RunRequest(history=said, inputs=("sure?",))
    asyncio.run(actor.run(PLAIN, request, backend))
    assert [m.parts for m in backend.sent[0]] == [("what is this?", PNG, CAT), (), ()]


@pytest.mark.parametrize(
    "content",
    [
        ("look", PNG, CAT),
        ["a", "b"],
        [{"image": "https://example.com", "detail": "low"}],
        {"parts": True},
        "text",
    ],
)
def test_a_row_is_read_as_images_only_when_it_was_written_from_them(content):
    entry = Entry(0, Kind.INPUT, content)
    row = json.loads(json.dumps(entry_row(entry)))
    assert ("parts" in row) is isinstance(content, tuple)
    assert entry_of(row).content == content


def test_the_consoles_line_shows_an_image_as_one_word():
    assert line(Entry(0, Kind.INPUT, ("look", PNG, "here"))).endswith(" look [image] here")


# --- its size ----------------------------------------------------------------------------------


def test_an_image_counts_for_a_fixed_size_whatever_its_own():
    text = "x" * 40
    large = Image("data:image/png;base64," + "A" * 100_000)
    assert _tokens([Message("user", text)]) == 10
    for held in ((PNG,), (large,), (CAT, large)):
        message = Message("user", text, parts=(text, *held))
        assert _tokens([message]) == 10 + IMAGE_TOKENS * len(held)
