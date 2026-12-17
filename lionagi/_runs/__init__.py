# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Run records, the Run lifecycle and an in-memory Run repository (ADR-0123 D2, D3).

Nothing here is reachable from a public name yet: no public module imports this package,
and it re-exports nothing. The first caller is the chat path that creates one Run per
admitted chat (ADR-0123 Amendment 2).
"""
