# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Attack-driven path-validation tests for agentic-CLI providers (Codex, Claude Code, Gemini, Pi).

Traversal paths are always rejected; absolute paths are rejected in write-target fields but allowed in read-grant fields (add_dir); relative paths accepted; symlink-escape caught by repo-containment.
"""

from __future__ import annotations

import pytest


class TestCliPathsHelper:
    """Direct unit tests for the shared helper functions."""

    def test_check_path_safe_rejects_absolute(self):
        from lionagi.libs.path_safety import check_path_safe

        with pytest.raises(ValueError, match="absolute path"):
            check_path_safe("/etc/passwd", "field")

    def test_check_path_safe_rejects_traversal(self):
        from lionagi.libs.path_safety import check_path_safe

        with pytest.raises(ValueError, match="traversal"):
            check_path_safe("../../etc/passwd", "field")

    def test_check_path_safe_accepts_relative(self):
        from lionagi.libs.path_safety import check_path_safe

        assert check_path_safe("src/main.py", "field") == "src/main.py"

    def test_check_paths_safe_rejects_on_first_bad(self):
        from lionagi.libs.path_safety import check_paths_safe

        with pytest.raises(ValueError):
            check_paths_safe(["ok.txt", "/etc/passwd", "also_ok.txt"], "field")

    def test_contain_path_in_repo_rejects_symlink_escape(self, tmp_path):
        from lionagi.libs.path_safety import contain_path_in_root as contain_path_in_repo

        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("secret")
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "link").symlink_to(outside, target_is_directory=True)

        repo_root = repo.resolve()
        with pytest.raises(ValueError, match="outside the repository"):
            contain_path_in_repo("link/secret.txt", repo_root, "field")

    def test_contain_path_in_repo_accepts_valid(self, tmp_path):
        from lionagi.libs.path_safety import contain_path_in_root as contain_path_in_repo

        repo = tmp_path / "repo"
        (repo / "src").mkdir(parents=True)
        (repo / "src" / "main.py").write_text("x = 1")
        repo_root = repo.resolve()
        # Must not raise
        contain_path_in_repo("src/main.py", repo_root, "field")

    def test_check_add_dir_entry_safe_allows_absolute(self):
        """Absolute paths are legitimate read grants and must not be rejected."""
        from lionagi.libs.path_safety import check_add_dir_safe as check_add_dir_entry_safe

        # Must not raise — this is the core of the orchestration regression fix
        result = check_add_dir_entry_safe("/home/user/projects/myproject", "add_dir")
        assert result == "/home/user/projects/myproject"

    def test_check_add_dir_entry_safe_rejects_traversal(self):
        """Traversal sequences are still rejected even in read-grant fields."""
        from lionagi.libs.path_safety import check_add_dir_safe as check_add_dir_entry_safe

        with pytest.raises(ValueError, match="traversal"):
            check_add_dir_entry_safe("../../etc", "add_dir")

    def test_check_add_dir_entry_safe_accepts_relative(self):
        from lionagi.libs.path_safety import check_add_dir_safe as check_add_dir_entry_safe

        result = check_add_dir_entry_safe("subdir/work", "add_dir")
        assert result == "subdir/work"

    def test_check_add_dir_entries_safe_rejects_traversal_in_list(self):
        from lionagi.libs.path_safety import check_add_dirs_safe as check_add_dir_entries_safe

        with pytest.raises(ValueError, match="traversal"):
            check_add_dir_entries_safe(["ok", "../../bad", "/abs/ok"], "add_dir")
