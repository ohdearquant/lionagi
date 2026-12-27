"""Session/Branch ownership semantics: include claims, remove tears down."""

import pytest

from lionagi import Branch, Session


class TestCrossSessionInclude:
    def test_second_session_include_raises(self):
        session_a = Session()
        session_b = Session()
        shared = Branch(name="shared")
        session_a.include_branches(shared)

        with pytest.raises(ValueError, match="already owned by session"):
            session_b.include_branches(shared)

    def test_rejected_batch_mutates_no_branch(self):
        """A rejected member anywhere in the batch leaves EVERY member
        untouched: no partial claim of earlier batch members."""
        session_a = Session()
        session_b = Session()
        owned = Branch(name="owned")
        session_a.include_branches(owned)
        fresh1 = Branch(name="fresh1")
        fresh2 = Branch(name="fresh2")

        with pytest.raises(ValueError, match="already owned by session"):
            session_b.include_branches([fresh1, owned, fresh2])

        for b in (fresh1, fresh2):
            assert b._owning_session_id is None
            assert b.user is None
            assert b not in session_b.branches
        assert owned._owning_session_id == session_a.id

    def test_session_constructor_rejects_owned_branch(self):
        from lionagi.protocols.generic.pile import Pile

        session_a = Session()
        shared = Branch(name="shared")
        session_a.include_branches(shared)

        fresh = Branch(name="fresh")
        pile = Pile(collections=[fresh, shared], item_type={Branch}, strict_type=False)
        with pytest.raises(ValueError, match="already owned by session"):
            Session(branches=pile)

        # the fresh sibling stays claimable after the failed construction
        assert fresh._owning_session_id is None
        Session().include_branches(fresh)


class TestRemoveBranchTeardown:
    def test_remove_preserves_foreign_user(self):
        session = Session()
        branch = Branch(name="b")
        session.include_branches(branch)
        branch.user = "someone-else"

        session.remove_branch(branch)

        assert branch.user == "someone-else"


class TestSplitUnaffected:
    def test_split_clone_is_owned_by_same_session(self):
        session = Session()
        branch = Branch(name="b")
        session.include_branches(branch)

        clone = session.split(branch)

        assert clone._owning_session_id == session.id
        assert clone in session.branches
