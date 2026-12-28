"""Tests for lionagi.ln._utils: acreate_path, get_bins, import_module."""

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from lionagi.ln._utils import import_module, is_import_installed, now_utc


class TestNowUtc:
    @pytest.mark.unit
    def test_now_utc_returns_datetime(self):
        result = now_utc()
        assert result is not None
        assert hasattr(result, "year")
        assert hasattr(result, "month")


class TestImportModule:
    @pytest.mark.unit
    def test_import_module_package_only(self):
        result = import_module("json")
        assert result is not None
        assert hasattr(result, "dumps")

    @pytest.mark.unit
    def test_import_module_with_module_name(self):
        import os

        result = import_module("os", "path")
        assert result is os.path

    @pytest.mark.unit
    def test_import_module_with_single_import_name(self):
        result = import_module("json", import_name="dumps")
        assert callable(result)
        # Verify it's the actual dumps function
        assert result({"test": 1}) == '{"test": 1}'

    @pytest.mark.unit
    def test_import_module_with_list_import_names(self):
        result = import_module("json", import_name=["dumps", "loads"])
        assert isinstance(result, list)
        assert len(result) == 2
        assert all(callable(f) for f in result)

    @pytest.mark.unit
    def test_import_module_invalid_package_raises(self):
        with pytest.raises(ModuleNotFoundError) as exc_info:
            import_module("nonexistent_package_xyz")
        assert exc_info.value.name == "nonexistent_package_xyz"

    @pytest.mark.unit
    def test_import_module_invalid_module_raises(self):
        with pytest.raises(ModuleNotFoundError) as exc_info:
            import_module("os", "nonexistent_module_xyz")
        assert exc_info.value.name == "os.nonexistent_module_xyz"


class TestIsImportInstalled:
    @pytest.mark.unit
    def test_is_import_installed_true_for_stdlib(self):
        assert is_import_installed("json") is True
        assert is_import_installed("os") is True
        assert is_import_installed("sys") is True

    @pytest.mark.unit
    def test_is_import_installed_true_for_installed_packages(self):
        assert is_import_installed("pytest") is True
        assert is_import_installed("pydantic") is True

    @pytest.mark.unit
    def test_is_import_installed_false_for_nonexistent(self):
        assert is_import_installed("nonexistent_package_xyz_12345") is False
