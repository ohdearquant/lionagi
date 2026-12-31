# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""ReviewEngine logic — dimensional fan-out, adversarial verify, verdict. No LLM."""

from __future__ import annotations

import pytest

from lionhub.orchestration.engines.engine import emission_keys
from lionhub.orchestration.engines.review import (
    DimensionClean,
    IssueFound,
    ProposedVerdict,
    ReviewEngine,
    ReviewVerdict,
    VerifyResult,
    _clean_ref,
    _verdict_instruction,
    _verify_clean_instruction,
    _verify_instruction,
    _verify_ref,
)


def test_emission_repair_hint_names_finding_fields():
    hint = emission_keys((IssueFound,))
    assert "dimension" in hint
    assert "location" in hint
    assert "description" in hint


class _FakeAgent:
    def __init__(self, name: str, recorder: list):
        self.name = name
        self._rec = recorder

    async def operate(self, *, instruction: str):
        self._rec.append(instruction)
        return None


class _ProseAgent:
    """Returns prose until ``emit_on_call``, then emits — simulates weak-model failure; 0=never emits."""

    def __init__(self, run, name: str, emit_on_call: int, event):
        self.name = name
        self._run = run
        self._event = event
        self._emit_on = emit_on_call
        self.calls: list[str] = []

    async def operate(self, *, instruction: str):
        self.calls.append(instruction)
        if self._emit_on and len(self.calls) == self._emit_on:
            await self._run.emit(self._event)
        return "prose"


@pytest.mark.asyncio
async def test_dimensions_fan_out_in_parallel():
    eng = ReviewEngine(dimensions=("correctness", "security"))
    run = eng.new_run()
    seen: list[str] = []

    async def fake_make(role, *, name=None, **kw):
        return _FakeAgent(name or role, seen)

    run.make_agent = fake_make
    await eng._run(run, "ARTIFACT-BODY")
    # one reviewer per dimension + one verdict author
    assert any("correctness" in s for s in seen)
    assert any("security" in s for s in seen)
    assert any("ARTIFACT-BODY" in s for s in seen)


@pytest.mark.asyncio
async def test_critical_issue_spawns_adversarial_verify():
    eng = ReviewEngine()
    run = eng.new_run()
    verified: list[str] = []

    async def rec(_run, issue):
        verified.append(issue.description)

    eng._verify = rec
    run.observe(IssueFound, lambda i, _c: eng._on_issue(run, i))

    await run.emit(IssueFound(dimension="security", description="sqli", severity="critical"))
    await run.emit(IssueFound(dimension="style", description="nit", severity="minor"))
    await run.wait_quiescence()
    assert verified == ["sqli"]  # only the critical one


@pytest.mark.asyncio
async def test_verify_dedups_same_issue():
    eng = ReviewEngine()
    run = eng.new_run()
    verified: list[str] = []

    async def rec(_run, issue):
        verified.append(issue.description)

    eng._verify = rec
    run.observe(IssueFound, lambda i, _c: eng._on_issue(run, i))

    await run.emit(IssueFound(dimension="security", description="dup", severity="critical"))
    await run.emit(IssueFound(dimension="correctness", description="dup", severity="major"))
    await run.wait_quiescence()
    assert verified == ["dup"]  # deduped by description


@pytest.mark.asyncio
async def test_verdict_reads_issues_from_store():
    eng = ReviewEngine()
    run = eng.new_run()
    await run.emit(IssueFound(dimension="security", description="X-issue", severity="major"))

    captured: dict = {}

    class FakeSynth:
        name = "verdict"

        async def operate(self, *, instruction):
            captured["instruction"] = instruction
            return "REQUEST-CHANGES"

    async def fake_make(role, **kw):
        return FakeSynth()

    run.make_agent = fake_make
    out = await eng._verdict(run, "ART", ("security",))
    # The text also carries the withheld note, so assert the decision is carried.
    assert out.startswith("REQUEST-CHANGES")
    assert "X-issue" in captured["instruction"]


# -- the evidence gate --------------------------------------------------------


def _synth_proposing(verdict: str):
    """A synthesis stand-in that proposes *verdict* the way the real one does."""

    class _Synth:
        name = "verdict"

        def __init__(self, run):
            self._run = run

        async def operate(self, *, instruction):
            await self._run.emit(ProposedVerdict(verdict=verdict, rationale="looked fine to me"))
            return verdict

    return _Synth


async def _verdict_with(eng, run, dimensions, verdict="APPROVE"):
    synth_cls = _synth_proposing(verdict)

    async def fake_make(role, **kw):
        return synth_cls(run)

    run.make_agent = fake_make
    return await eng._verdict(run, "ART", dimensions)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("emit", "reported"),
    [
        (lambda: IssueFound(dimension="security", severity="minor", description="d"), True),
        (lambda: DimensionClean(dimension="security", rationale="read it"), True),
        (None, False),
    ],
    ids=["issue", "clean", "nothing"],
)
async def test_repair_and_the_coverage_gate_read_one_definition_of_reported(emit, reported):
    """Repair and the gate read one predicate; asserting both on one emission pins them."""
    eng = ReviewEngine()
    run = eng.new_run()
    if emit is not None:
        await run.emit(emit())

    # The repair path's arrival question and the gate's coverage question.
    arrived = "security" in eng._reported_dimensions(run)
    unevidenced = eng._unevidenced_dimensions(run, ("security",))

    assert arrived is reported
    assert ("security" not in unevidenced) is reported


@pytest.mark.asyncio
async def test_a_dimension_whose_reviewer_died_withholds_the_approval():
    """One dimension reported, one produced nothing: every signal but the missing one looks healthy."""
    eng = ReviewEngine()
    run = eng.new_run()
    await run.emit(DimensionClean(dimension="correctness", rationale="read it, fine"))
    # security's reviewer died: nothing from it at all.

    out = await _verdict_with(eng, run, ("correctness", "security"))

    final = run.by_type(ReviewVerdict)
    assert len(final) == 1
    assert final[0].verdict == "REQUEST-CHANGES"
    assert "security" in final[0].rationale
    assert "security" in out


@pytest.mark.asyncio
async def test_a_dimension_that_never_started_withholds_it_too():
    """A dimension that never launched must not leave the denominator on its way out."""
    eng = ReviewEngine(dimensions=("correctness", "security", "performance"))
    run = eng.new_run()
    await run.emit(IssueFound(dimension="correctness", description="c", severity="minor"))
    await run.emit(DimensionClean(dimension="security", rationale="fine"))
    # performance never spawned.

    out = await _verdict_with(eng, run, eng.dimensions)

    final = run.by_type(ReviewVerdict)
    assert len(final) == 1
    assert final[0].verdict == "REQUEST-CHANGES"
    assert "performance" in out


@pytest.mark.asyncio
async def test_an_issue_whose_verifier_died_withholds_the_approval():
    """Covered and still open underneath: coverage cannot see a lost verifier, since the dimension did report."""
    eng = ReviewEngine()
    run = eng.new_run()
    await run.emit(DimensionClean(dimension="correctness", rationale="read it, fine"))
    await run.emit(
        IssueFound(dimension="security", severity="critical", description="sqli", location="a.py:1")
    )
    # The verifier for that issue died: no VerifyResult was ever emitted.

    out = await _verdict_with(eng, run, ("correctness", "security"))

    final = run.by_type(ReviewVerdict)
    assert len(final) == 1
    assert final[0].verdict != "APPROVE", (
        f"approved over a critical finding that was never verified: {final[0].rationale}"
    )
    assert "sqli" in out or "sqli" in final[0].rationale


@pytest.mark.asyncio
async def test_a_verified_issue_does_not_withhold_it():
    """The other side of the rule: without it, a gate that never approves passes too."""
    eng = ReviewEngine()
    run = eng.new_run()
    issue = IssueFound(
        dimension="security", severity="critical", description="sqli", location="a.py:1"
    )
    await run.emit(DimensionClean(dimension="correctness", rationale="read it, fine"))
    await run.emit(issue)
    await run.emit(
        VerifyResult(issue="sqli", ref=_verify_ref(issue), holds=False, rationale="refuted")
    )

    await _verdict_with(eng, run, ("correctness", "security"))

    final = run.by_type(ReviewVerdict)
    assert len(final) == 1
    assert final[0].verdict == "APPROVE", final[0].rationale


@pytest.mark.asyncio
async def test_a_dimension_that_reported_only_minor_issues_still_approves():
    """Minors draw no verifier, so requiring one would make every minor-only review unapprovable."""
    eng = ReviewEngine(dimensions=("correctness",))
    run = eng.new_run()
    await run.emit(IssueFound(dimension="correctness", description="nit", severity="minor"))
    # No issue draws a verifier here, so the clean audit is what this run executed.
    await run.emit(
        VerifyResult(issue="clean", ref=_clean_ref(eng.dimensions), holds=True, rationale="read it")
    )

    await _verdict_with(eng, run, eng.dimensions)

    final = run.by_type(ReviewVerdict)
    assert len(final) == 1
    assert final[0].verdict == "APPROVE"


@pytest.mark.asyncio
async def test_a_clean_review_whose_audit_never_came_back_withholds_the_approval():
    """Every dimension reported and nothing is owed, so only the missing audit distinguishes this."""
    eng = ReviewEngine()
    run = eng.new_run()
    await run.emit(DimensionClean(dimension="correctness", rationale="fine"))
    await run.emit(DimensionClean(dimension="security", rationale="fine"))
    # The clean audit was required and spawned; its verifier died before emitting.

    out = await _verdict_with(eng, run, ("correctness", "security"))

    final = run.by_type(ReviewVerdict)
    assert len(final) == 1
    assert final[0].verdict == "REQUEST-CHANGES", final[0].rationale
    assert "nothing executed" in out


@pytest.mark.asyncio
async def test_an_engine_asked_for_no_clean_audit_still_approves():
    """The gate keys on the requirement, not on the count, or opting out would be unapprovable."""
    eng = ReviewEngine(verify_clean=False)
    run = eng.new_run()
    await run.emit(DimensionClean(dimension="correctness", rationale="fine"))
    await run.emit(DimensionClean(dimension="security", rationale="fine"))

    await _verdict_with(eng, run, ("correctness", "security"))

    final = run.by_type(ReviewVerdict)
    assert len(final) == 1
    assert final[0].verdict == "APPROVE", final[0].rationale


@pytest.mark.asyncio
async def test_a_refusal_stands_even_when_coverage_was_partial():
    """Refuses in one direction only: a silent dimension could only have added findings."""
    eng = ReviewEngine()
    run = eng.new_run()
    await run.emit(IssueFound(dimension="correctness", description="real bug", severity="major"))

    await _verdict_with(eng, run, ("correctness", "security"), verdict="REQUEST-CHANGES")

    final = run.by_type(ReviewVerdict)
    assert len(final) == 1
    assert final[0].verdict == "REQUEST-CHANGES"


async def _verdict_from(proposals):
    """Run synthesis over full evidence, with a stand-in that emits *proposals* in order."""
    eng = ReviewEngine(verify_clean=False)
    run = eng.new_run()
    await run.emit(DimensionClean(dimension="correctness", rationale="fine"))

    class _Synth:
        name = "verdict"

        async def operate(self, *, instruction):
            for proposal in proposals:
                await run.emit(proposal)
            return "synthesis text"

    async def fake_make(role, **kw):
        return _Synth()

    run.make_agent = fake_make
    out = await eng._verdict(run, "ART", ("correctness",))
    (final,) = run.by_type(ReviewVerdict)
    return final, out


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decisions", "published"),
    [
        (("REQUEST-CHANGES", "APPROVE"), "REQUEST-CHANGES"),
        (("APPROVE", "REQUEST-CHANGES"), "REQUEST-CHANGES"),
        (("REJECT", "APPROVE"), "REJECT"),
        (("REJECT", "REQUEST-CHANGES"), "REJECT"),
        (("APPROVE", "APPROVE-WITH-FIXES"), "REQUEST-CHANGES"),
        (("", "APPROVE"), "REQUEST-CHANGES"),
    ],
)
async def test_proposals_that_disagree_never_publish_an_approval(decisions, published):
    """One reply can carry several proposals; their order must not choose the verdict."""
    final, out = await _verdict_from(
        [
            ProposedVerdict(verdict=d, rationale=f"reason {i}", blocking=[f"block {i}"])
            for i, d in enumerate(decisions)
        ]
    )

    assert final.verdict == published
    assert final.blocking == ["block 0", "block 1"]
    assert "more than one decision" in final.rationale
    assert "reason 0" in final.rationale
    assert "reason 1" in final.rationale
    assert "more than one decision" in out


@pytest.mark.asyncio
async def test_proposals_that_agree_publish_their_decision_and_every_blocker():
    """The other side of the rule: a repeated decision is not a disagreement."""
    approved, out = await _verdict_from(
        [
            ProposedVerdict(verdict="APPROVE", rationale="first"),
            ProposedVerdict(verdict=" approve ", rationale="second"),
        ]
    )
    assert approved.verdict.upper() == "APPROVE"
    assert approved.rationale == "second"
    assert out == "synthesis text"

    refused, _ = await _verdict_from(
        [
            ProposedVerdict(verdict="REQUEST-CHANGES", blocking=["a", "b"]),
            ProposedVerdict(verdict="REQUEST-CHANGES", blocking=["b", "c"]),
        ]
    )
    assert refused.verdict == "REQUEST-CHANGES"
    assert refused.blocking == ["a", "b", "c"]


@pytest.mark.asyncio
async def test_a_previous_runs_evidence_does_not_cover_this_runs_dimension():
    """A second run over an injected Session must not inherit the first one's coverage."""
    from lionagi.session.session import Session

    session = Session()
    eng = ReviewEngine()

    first = eng.new_run(session=session)
    await first.emit(DimensionClean(dimension="correctness", rationale="fine"))
    await first.emit(DimensionClean(dimension="security", rationale="fine"))

    second = eng.new_run(session=session)
    await second.emit(DimensionClean(dimension="correctness", rationale="fine"))
    # security did not report in THIS run; the first run's clean must not count.

    assert eng._unevidenced_dimensions(second, ("correctness", "security")) == ("security",)

    await _verdict_with(eng, second, ("correctness", "security"))
    final = second.by_type(ReviewVerdict)
    assert len(final) == 1
    assert final[0].verdict == "REQUEST-CHANGES"


@pytest.mark.asyncio
async def test_no_approval_is_observable_on_the_stream_before_the_gate_rules():
    """Asserted over the sequence: the end state cannot see an APPROVE that went out and was corrected."""
    seen: list[dict] = []
    eng = ReviewEngine()
    run = eng.new_run(on_event=seen.append)
    await run.emit(DimensionClean(dimension="correctness", rationale="fine"))

    await _verdict_with(eng, run, ("correctness", "security"))

    terminal = [e for e in seen if e.get("type") == "ReviewVerdict"]
    assert len(terminal) == 1, f"exactly one terminal decision, saw {len(terminal)}"
    assert not terminal[0].get("verdict", "").upper().startswith("APPROVE")

    decisions = [
        e.get("type") for e in seen if e.get("type") in ("ProposedVerdict", "ReviewVerdict")
    ]
    assert decisions.index("ReviewVerdict") > decisions.index("ProposedVerdict"), (
        "the proposal must precede the ruling; a ruling emitted first is the "
        "un-recallable publication this exists to prevent"
    )


# -- emission repair (ADR-0034 §3) -------------------------------------------


@pytest.mark.asyncio
async def test_review_dimension_repairs_prose_reviewer():
    """A reviewer that returns prose first gets re-prompted; the repair turn
    lands the issue and an ``emission_repair`` notify fires."""
    eng = ReviewEngine(repair_retries=1)
    run = eng.new_run()
    events: list[dict] = []
    run.on_event = events.append
    issue = IssueFound(dimension="security", description="sqli", severity="critical")
    agent = _ProseAgent(run, "review-security", emit_on_call=2, event=issue)

    async def fake_make(role, **kw):
        return agent

    run.make_agent = fake_make
    await eng._review_dimension(run, "ARTIFACT", "security")

    assert len(agent.calls) == 2  # initial operate (prose) + repair turn (emits)
    assert "produced no valid emission" in agent.calls[1]
    assert "issue_found" in agent.calls[1]
    assert any(e["type"] == "emission_repair" for e in events)
    assert len(run.by_type(IssueFound)) == 1


@pytest.mark.asyncio
async def test_review_dimension_clean_emission_satisfies_arrival():
    """A clean dimension is an affirmative dimension_clean emission on the
    first turn — no repair round, no emission_missing, nothing fabricated."""
    eng = ReviewEngine(repair_retries=1)
    run = eng.new_run()
    events: list[dict] = []
    run.on_event = events.append
    clean = DimensionClean(dimension="style", rationale="naming and layout are consistent")
    agent = _ProseAgent(run, "review-style", emit_on_call=1, event=clean)

    async def fake_make(role, **kw):
        return agent

    run.make_agent = fake_make
    await eng._review_dimension(run, "ARTIFACT", "style")

    assert len(agent.calls) == 1  # arrival satisfied, no repair burn
    assert not any(e["type"] in ("emission_repair", "emission_missing") for e in events)
    assert len(run.by_type(IssueFound)) == 0
    assert run.by_type(DimensionClean)[0].dimension == "style"
    assert "dimension_clean" in agent.calls[0]  # the clean path is instructed, not hoped for


@pytest.mark.asyncio
async def test_review_dimension_silent_reviewer_is_transport_failure():
    """A reviewer that emits neither an issue nor a dimension_clean is a
    transport failure: nudged once, then emission_missing — the repair never
    invents an issue."""
    eng = ReviewEngine(repair_retries=1)
    run = eng.new_run()
    events: list[dict] = []
    run.on_event = events.append
    agent = _ProseAgent(run, "review-style", emit_on_call=0, event=None)

    async def fake_make(role, **kw):
        return agent

    run.make_agent = fake_make
    await eng._review_dimension(run, "ARTIFACT", "style")

    assert len(agent.calls) == 2  # one repair nudge attempted
    assert any(e["type"] == "emission_missing" for e in events)
    assert len(run.by_type(IssueFound)) == 0  # nothing fabricated
    assert len(run.by_type(DimensionClean)) == 0


@pytest.mark.asyncio
async def test_verify_repairs_prose_verifier():
    """The adversarial verifier always owes a verdict, so a prose first response
    is repaired into a VerifyResult."""
    eng = ReviewEngine(repair_retries=1)
    run = eng.new_run()
    events: list[dict] = []
    run.on_event = events.append
    issue = IssueFound(dimension="security", description="sqli", severity="critical")
    result = VerifyResult(issue="sqli", holds=True, rationale="boundary test confirms")
    agent = _ProseAgent(run, "verify-security", emit_on_call=2, event=result)

    async def fake_make(role, **kw):
        return agent

    run.make_agent = fake_make
    await eng._verify(run, issue)

    assert len(agent.calls) == 2
    assert "produced no valid emission" in agent.calls[1]
    assert "verify_result" in agent.calls[1]
    assert any(e["type"] == "emission_repair" for e in events)
    assert run.by_type(VerifyResult)[0].holds is True


@pytest.mark.asyncio
async def test_verify_arrival_accepts_paraphrased_issue_via_ref():
    """A verifier that paraphrases the issue text but echoes the engine-assigned
    ref has arrived — no repair round burned on an emission that landed."""
    eng = ReviewEngine(repair_retries=1)
    run = eng.new_run()
    events: list[dict] = []
    run.on_event = events.append
    issue = IssueFound(
        dimension="security", description="sqli via unescaped id", severity="critical"
    )
    ref = _verify_ref(issue)
    result = VerifyResult(issue="the SQL injection through the id parameter", ref=ref, holds=True)
    agent = _ProseAgent(run, "verify-security", emit_on_call=1, event=result)

    async def fake_make(role, **kw):
        return agent

    run.make_agent = fake_make
    await eng._verify(run, issue)

    assert len(agent.calls) == 1  # paraphrase + correct ref = arrived
    assert not any(e["type"] in ("emission_repair", "emission_missing") for e in events)
    assert ref in agent.calls[0]  # the instruction names the token to echo


def test_verify_instruction_names_the_ref_field():
    issue = IssueFound(dimension="security", description="sqli", severity="critical")
    ref = _verify_ref(issue)
    text = _verify_instruction(issue, ref, "ARTIFACT-BODY")
    assert f"ref='{ref}'" in text
    assert "claim: sqli" in text
    assert text.endswith("# Artifact\nARTIFACT-BODY")
    assert "You have no tools in this turn" not in text
    without = _verify_instruction(issue, ref, "ARTIFACT-BODY", can_execute=False)
    assert "You have no tools in this turn" in without and "ARTIFACT-BODY" in without
    # Deterministic: the same issue always gets the same token.
    assert _verify_ref(issue) == ref


@pytest.mark.asyncio
@pytest.mark.parametrize("is_cli", [False, True])
async def test_a_verifier_is_shown_the_artifact_its_issue_is_about(is_cli):
    from types import SimpleNamespace

    dims = ("correctness",)
    eng = ReviewEngine(dimensions=dims)
    run = eng.new_run()
    issue = IssueFound(dimension="correctness", description="off by one", severity="major")
    emits = {
        "review-correctness": issue,
        "verify-correctness": VerifyResult(issue="off by one", ref=_verify_ref(issue), holds=True),
    }
    made: list = []
    emitters: dict = {}
    inner = _counting_make(run, emits, made, emitters)

    async def make(role, *, name=None, **kw):
        agent = await inner(role, name=name, **kw)
        if name == "verify-correctness":
            agent.chat_model = SimpleNamespace(is_cli=is_cli)
        return agent

    run.make_agent = make
    await eng._run(run, "ARTIFACT-BODY")
    asked = emitters["verify-correctness"].calls
    assert len(asked) == 1 and "claim: off by one" in asked[0] and "ARTIFACT-BODY" in asked[0]
    assert ("You have no tools in this turn" in asked[0]) is not is_cli


# -- clean-verdict audit ------------------------------------------------------
# A clean or minor-only review spawns no issue verifiers, so it used to reach
# the verdict with zero VerifyResult and ship an APPROVE backed by nothing
# executed. Whether a consumer refuses that as evidence-empty is the consumer's
# own code and is not observable from here, so it is not what these tests pin.
# The engine now audits its own clean verdict: one adversarial verifier that
# must execute a real check and emit a VerifyResult carrying the run's clean
# ref, so a clean verdict ships positive evidence instead of absence.


class _RoutedEmitter:
    """operate() emits the event registered for this agent's name, once."""

    def __init__(self, run, name: str, event):
        self.name = name
        self._run = run
        self._event = event
        self.calls: list[str] = []

    async def operate(self, *, instruction: str):
        self.calls.append(instruction)
        if self._event is not None and len(self.calls) == 1:
            await self._run.emit(self._event)
        return None


def _routing_make(run, events_by_name: dict, made: list, verdict_capture: dict | None = None):
    async def fake_make(role, *, name=None, **kw):
        made.append(name or role)
        if name == "verdict":

            class _Synth:
                name = "verdict"

                async def operate(self, *, instruction: str):
                    if verdict_capture is not None:
                        verdict_capture["instruction"] = instruction
                    return "APPROVE"

            return _Synth()
        return _RoutedEmitter(run, name or role, events_by_name.get(name))

    return fake_make


@pytest.mark.asyncio
async def test_clean_review_emits_a_clean_audit_verify_result():
    dims = ("correctness", "security")
    eng = ReviewEngine(dimensions=dims)
    run = eng.new_run()
    ref = _clean_ref(dims)
    made: list = []
    run.make_agent = _routing_make(
        run,
        {
            "review-correctness": DimensionClean(dimension="correctness", rationale="checked"),
            "review-security": DimensionClean(dimension="security", rationale="checked"),
            "verify-clean": VerifyResult(
                issue="CLEAN: review affirmed no blocking issues",
                ref=ref,
                holds=True,
                rationale="ran the suite named in the artifact; 12 passed",
            ),
        },
        made,
    )
    await eng._run(run, "ARTIFACT")
    assert "verify-clean" in made
    results = run.by_type(VerifyResult)
    assert len(results) == 1 and results[0].ref == ref


@pytest.mark.asyncio
async def test_minor_only_review_also_gets_the_clean_audit():
    # Minor issues spawn no issue verifier, so without the audit this run
    # would carry zero VerifyResult exactly like a clean one.
    dims = ("correctness",)
    eng = ReviewEngine(dimensions=dims)
    run = eng.new_run()
    ref = _clean_ref(dims)
    made: list = []
    run.make_agent = _routing_make(
        run,
        {
            "review-correctness": IssueFound(
                dimension="correctness", description="nit", severity="minor"
            ),
            "verify-clean": VerifyResult(issue="CLEAN: minor-only", ref=ref, holds=True),
        },
        made,
    )
    await eng._run(run, "ARTIFACT")
    assert "verify-clean" in made
    assert any(v.ref == ref for v in run.by_type(VerifyResult))


class _CountingEmitter(_RoutedEmitter):
    """A _RoutedEmitter that keeps every instruction, so a repair pass is visible."""


def _counting_make(run, events_by_name: dict, made: list, emitters: dict):
    async def fake_make(role, *, name=None, **kw):
        made.append(name or role)
        if name == "verdict":

            class _Synth:
                name = "verdict"

                async def operate(self, *, instruction: str):
                    return "APPROVE"

            return _Synth()
        em = _CountingEmitter(run, name or role, events_by_name.get(name))
        emitters[name or role] = em
        return em

    return fake_make


@pytest.mark.asyncio
async def test_clean_audit_that_drops_the_echoed_ref_still_arrives():
    """The reproducer for the round that reported twice and was recorded blind.

    ``VerifyResult.ref`` defaults to "", so an audit that emits everything else
    and omits the echo is a VALID event that lands in the run. Keying arrival on
    that echo made the emission invisible to the predicate waiting for it: the
    stage re-prompted, the second emission dropped it the same way, and the run
    recorded ``verify-clean x2`` for a dimension that had answered twice. The
    assertions are the three things a consumer reads -- no repair pass, no
    emission failure, and a stored event the verdict stage can still partition.
    """
    dims = ("correctness", "security")
    eng = ReviewEngine(dimensions=dims)
    run = eng.new_run()
    ref = _clean_ref(dims)
    made: list = []
    emitters: dict = {}
    run.make_agent = _counting_make(
        run,
        {
            "review-correctness": DimensionClean(dimension="correctness", rationale="checked"),
            "review-security": DimensionClean(dimension="security", rationale="checked"),
            # No ref= at all: exactly what the live verifier emitted.
            "verify-clean": VerifyResult(
                issue="CLEAN: review affirmed no blocking issues",
                holds=True,
                rationale="ran the suite named in the artifact; 12 passed",
            ),
        },
        made,
        emitters,
    )
    await eng._run(run, "ARTIFACT")

    assert "verify-clean" in made
    assert len(emitters["verify-clean"].calls) == 1, (
        "a ref-less emission must not trigger a repair pass"
    )
    assert run.emission_failures == []
    results = run.by_type(VerifyResult)
    assert len(results) == 1
    assert results[0].ref == ref, (
        "the clean audit must be stamped so the verdict stage can partition it"
    )


@pytest.mark.asyncio
async def test_a_stamped_clean_audit_records_the_mismatch():
    """The stamp is not silent: a dropped echo leaves a line to count.

    Without this the fix would hide the NEXT cause of the same symptom -- a
    renamed field, a model inventing its own token -- as effectively as it fixes
    this one, and the failure would again be visible only as a consumer refusing
    to render a verdict.
    """
    dims = ("correctness",)
    eng = ReviewEngine(dimensions=dims)
    run = eng.new_run()
    ref = _clean_ref(dims)
    events: list = []
    run.on_event = events.append
    made: list = []
    emitters: dict = {}
    run.make_agent = _counting_make(
        run,
        {
            "review-correctness": DimensionClean(dimension="correctness", rationale="checked"),
            "verify-clean": VerifyResult(issue="CLEAN", ref="V-notours", holds=True),
        },
        made,
        emitters,
    )
    await eng._run(run, "ARTIFACT")

    stamped = [e for e in events if e.get("type") == "verify_clean_ref_stamped"]
    assert len(stamped) == 1
    assert stamped[0]["expected"] == ref and stamped[0]["got"] == "V-notours"
    assert run.by_type(VerifyResult)[0].ref == ref


@pytest.mark.asyncio
async def test_a_clean_audit_that_echoes_the_ref_is_not_restamped():
    """The control for the arm above: a correct echo leaves no mismatch line."""
    dims = ("correctness",)
    eng = ReviewEngine(dimensions=dims)
    run = eng.new_run()
    ref = _clean_ref(dims)
    events: list = []
    run.on_event = events.append
    made: list = []
    emitters: dict = {}
    run.make_agent = _counting_make(
        run,
        {
            "review-correctness": DimensionClean(dimension="correctness", rationale="checked"),
            "verify-clean": VerifyResult(issue="CLEAN", ref=ref, holds=True),
        },
        made,
        emitters,
    )
    await eng._run(run, "ARTIFACT")

    assert [e for e in events if e.get("type") == "verify_clean_ref_stamped"] == []
    assert run.emission_failures == []
    assert run.by_type(VerifyResult)[0].ref == ref


@pytest.mark.asyncio
async def test_issue_path_spawns_no_clean_audit():
    # A critical issue produces a real issue verification — the clean audit
    # must not fire on top of it.
    dims = ("security",)
    eng = ReviewEngine(dimensions=dims)
    run = eng.new_run()
    issue = IssueFound(dimension="security", description="sqli", severity="critical")
    made: list = []
    run.make_agent = _routing_make(
        run,
        {
            "review-security": issue,
            "verify-security": VerifyResult(issue="sqli", ref=_verify_ref(issue), holds=True),
        },
        made,
    )
    await eng._run(run, "ARTIFACT")
    assert "verify-security" in made
    assert "verify-clean" not in made


@pytest.mark.asyncio
async def test_verify_clean_off_switch_restores_old_behavior():
    dims = ("correctness",)
    eng = ReviewEngine(dimensions=dims, verify_clean=False)
    run = eng.new_run()
    made: list = []
    run.make_agent = _routing_make(
        run,
        {"review-correctness": DimensionClean(dimension="correctness")},
        made,
    )
    await eng._run(run, "ARTIFACT")
    assert "verify-clean" not in made
    assert run.by_type(VerifyResult) == []


def test_verify_clean_instruction_mandates_an_executed_check():
    dims = ("correctness", "security")
    ref = _clean_ref(dims)
    clean = [DimensionClean(dimension="correctness", rationale="looked sound")]
    text = _verify_clean_instruction("ARTIFACT-BODY", clean, ref)
    assert f"ref='{ref}'" in text
    assert "MUST execute" in text
    assert "naming no executed check is invalid" in text
    assert "ARTIFACT-BODY" in text  # the verifier gets the artifact to check against
    assert "correctness: looked sound" in text
    # Deterministic per dimension set, distinct across sets.
    assert _clean_ref(dims) == ref
    assert _clean_ref(("other",)) != ref


def test_verify_clean_instruction_for_a_leg_that_cannot_execute_asks_for_no_command():
    dims = ("correctness", "security")
    ref = _clean_ref(dims)
    clean = [DimensionClean(dimension="correctness", rationale="looked sound")]
    text = _verify_clean_instruction("ARTIFACT-BODY", clean, ref, can_execute=False)
    assert "You have no tools in this turn" in text
    assert "MUST execute" not in text and "the exact command you ran" not in text
    assert "what you executed" not in text
    assert f"ref='{ref}'" in text and "ARTIFACT-BODY" in text
    assert "correctness: looked sound" in text
    # The default is the executing wording, unchanged.
    assert _verify_clean_instruction("A", clean, ref) == _verify_clean_instruction(
        "A", clean, ref, can_execute=True
    )


def _clean_audit_instruction_for(chat_model) -> str:
    """Run a clean round where the verify-clean leg carries ``chat_model``; return what it was asked."""
    import asyncio

    dims = ("correctness",)
    eng = ReviewEngine(dimensions=dims)
    run = eng.new_run()
    ref = _clean_ref(dims)
    made: list = []
    emitters: dict = {}
    inner = _counting_make(
        run,
        {
            "review-correctness": DimensionClean(dimension="correctness", rationale="checked"),
            "verify-clean": VerifyResult(issue="CLEAN", ref=ref, holds=True),
        },
        made,
        emitters,
    )

    async def make(role, *, name=None, **kw):
        agent = await inner(role, name=name, **kw)
        if name == "verify-clean" and chat_model is not None:
            agent.chat_model = chat_model
        return agent

    run.make_agent = make
    asyncio.run(eng._run(run, "ARTIFACT"))
    return emitters["verify-clean"].calls[0]


def test_the_clean_audit_asks_an_api_leg_for_no_command_and_a_cli_leg_for_one():
    from types import SimpleNamespace

    api = _clean_audit_instruction_for(SimpleNamespace(is_cli=False))
    assert "You have no tools in this turn" in api and "MUST execute" not in api
    cli = _clean_audit_instruction_for(SimpleNamespace(is_cli=True))
    assert "MUST execute" in cli and "You have no tools in this turn" not in cli


def test_verdict_instruction_inverts_polarity_for_refuted_clean_audit():
    # The generic guidance says "weigh refuted issues down" — read onto a
    # clean audit, that polarity is backwards: holds=false there REFUTES the
    # clean verdict. The clean-audit section must carry its own AGAINST-
    # approval guidance, and it must appear only when a clean audit exists.
    dims = ("correctness",)
    refuted = VerifyResult(
        issue="CLEAN: review affirmed no blocking issues",
        ref=_clean_ref(dims),
        holds=False,
        rationale="ran the suite; 2 tests fail",
    )
    with_audit = _verdict_instruction("ART", dims, [], [refuted], [])
    assert "Clean-verdict audit" in with_audit
    assert "weigh that AGAINST approval" in with_audit
    assert "ran the suite; 2 tests fail" in with_audit

    # An ordinary issue verification must NOT be routed into the audit
    # section or given the inverted guidance.
    issue = IssueFound(dimension="security", description="sqli", severity="critical")
    ordinary = VerifyResult(issue="sqli", ref=_verify_ref(issue), holds=False)
    without_audit = _verdict_instruction("ART", dims, [issue], [ordinary], [])
    assert "Clean-verdict audit" not in without_audit
    assert "weigh that AGAINST approval" not in without_audit


@pytest.mark.asyncio
async def test_runs_started_side_by_side_on_one_session_cannot_approve():
    """Neither run is in the other's snapshot, so a dimension nobody reviewed looks covered."""
    from lionagi.session.session import Session

    session = Session()
    eng = ReviewEngine()

    first = eng.new_run(session=session)
    second = eng.new_run(session=session)

    # Mutual: the earlier run is contaminated too.
    assert first.shares_session is True
    assert second.shares_session is True

    # Complete to `second` only because `first` supplied it.
    await first.emit(DimensionClean(dimension="correctness", rationale="fine"))
    await first.emit(DimensionClean(dimension="security", rationale="fine"))
    assert eng._unevidenced_dimensions(second, ("correctness", "security")) == ()

    await _verdict_with(eng, second, ("correctness", "security"))
    final = second.by_type(ReviewVerdict)
    assert len(final) == 1
    assert final[0].verdict == "REQUEST-CHANGES"
    assert "another review run" in final[0].rationale


@pytest.mark.asyncio
async def test_reusing_one_session_for_a_second_run_also_cannot_approve():
    """Starting later does not make a run separable: the earlier run is still alive and still emitting into the later one's window, and no event records which run produced it."""
    from lionagi.session.session import Session

    session = Session()
    eng = ReviewEngine()

    first = eng.new_run(session=session)
    await first.emit(DimensionClean(dimension="correctness", rationale="fine"))

    second = eng.new_run(session=session)
    assert second.shares_session is True
    assert first.shares_session is True

    await second.emit(DimensionClean(dimension="correctness", rationale="fine"))
    await second.emit(DimensionClean(dimension="security", rationale="fine"))
    await second.emit(
        VerifyResult(
            issue="clean",
            ref=_clean_ref(("correctness", "security")),
            holds=True,
            rationale="read it",
        )
    )

    await _verdict_with(eng, second, ("correctness", "security"))
    final = second.by_type(ReviewVerdict)
    assert len(final) == 1
    assert final[0].verdict == "REQUEST-CHANGES"
    assert "another review run" in final[0].rationale


@pytest.mark.asyncio
async def test_a_shared_session_never_reaches_synthesis():
    """Withholding after synthesis is too late: the prompt is built from a window holding the other run's findings."""
    from lionagi.session.session import Session

    session = Session()
    eng = ReviewEngine()
    first = eng.new_run(session=session)
    second = eng.new_run(session=session)

    await first.emit(
        IssueFound(dimension="security", description="the other run's", severity="critical")
    )

    made: list[str] = []

    async def recording_make(role, **kw):
        made.append(kw.get("name", role))
        raise AssertionError("synthesis read a window it cannot divide")

    second.make_agent = recording_make
    out = await eng._verdict(second, "ART", ("correctness", "security"))

    assert made == [], "an agent was constructed on a contaminated window"
    assert "another review run" in out
    assert "the other run's" not in out, "a peer run's finding reached this verdict"
    final = second.by_type(ReviewVerdict)
    assert [v.verdict for v in final] == ["REQUEST-CHANGES"]
    assert final[0].blocking == []


@pytest.mark.asyncio
async def test_an_unshared_session_does_reach_synthesis():
    """The control: without it, refusing every run would pass the arm above."""
    eng = ReviewEngine()
    run = eng.new_run()

    await run.emit(DimensionClean(dimension="correctness", rationale="fine"))
    await run.emit(DimensionClean(dimension="security", rationale="fine"))

    made: list[str] = []
    synth_cls = _synth_proposing("APPROVE")

    async def recording_make(role, **kw):
        made.append(kw.get("name", role))
        return synth_cls(run)

    run.make_agent = recording_make
    await eng._verdict(run, "ART", ("correctness", "security"))
    assert made == ["verdict"]


@pytest.mark.asyncio
async def test_a_run_with_its_own_session_still_approves():
    """The control. Without it the detector could refuse every run and still pass the arms above."""
    eng = ReviewEngine()
    run = eng.new_run()
    assert run.shares_session is False

    await run.emit(DimensionClean(dimension="correctness", rationale="fine"))
    await run.emit(DimensionClean(dimension="security", rationale="fine"))
    await run.emit(
        VerifyResult(
            issue="clean",
            ref=_clean_ref(("correctness", "security")),
            holds=True,
            rationale="read it",
        )
    )

    await _verdict_with(eng, run, ("correctness", "security"))
    final = run.by_type(ReviewVerdict)
    assert len(final) == 1
    assert final[0].verdict == "APPROVE"


@pytest.mark.asyncio
async def test_a_shared_session_does_not_export_a_peers_verdict_on_exhaustion():
    """Exhaustion reads the same window the verdict path refuses to read."""
    from lionagi.session.session import Session

    session = Session()
    eng = ReviewEngine()
    first = eng.new_run(session=session)
    second = eng.new_run(session=session)

    await first.emit(ReviewVerdict(verdict="APPROVE", rationale="the other run's", blocking=[]))

    out = await eng._partial_export(second, "ART", dimensions=("correctness",))
    assert "the other run's" not in out, "a peer run's verdict was exported as this run's result"
    assert "APPROVE" not in out


@pytest.mark.asyncio
async def test_an_unshared_run_still_exports_its_own_verdict_on_exhaustion():
    """The control: refusing every export would pass the arm above."""
    eng = ReviewEngine()
    run = eng.new_run()

    await run.emit(ReviewVerdict(verdict="APPROVE", rationale="this run's own", blocking=[]))

    out = await eng._partial_export(run, "ART", dimensions=("correctness",))
    assert "this run's own" in out
