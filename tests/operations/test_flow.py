# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0


"""What cleanup_flow_results keeps."""


def test_cleanup_flow_results_filters_results_and_completed_operations():
    """cleanup_flow_results keeps only requested operation IDs."""
    from lionagi.operations.flow import cleanup_flow_results

    result = {
        "operation_results": {"a": 1, "b": 2},
        "completed_operations": ["a", "b"],
    }
    out = cleanup_flow_results(result, keep_only=["b"])
    assert out["operation_results"] == {"b": 2}
    assert out["completed_operations"] == ["b"]


def test_cleanup_flow_results_non_dict_returned_unchanged():
    """cleanup_flow_results leaves non-dict inputs untouched."""
    from lionagi.operations.flow import cleanup_flow_results

    assert cleanup_flow_results("not a dict") == "not a dict"
    assert cleanup_flow_results({"no_op_results": True}) == {"no_op_results": True}
