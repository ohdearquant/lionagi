# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Run records, the Run lifecycle and an in-memory Run repository (ADR-0123 D2, D3).

Nothing here is reachable from a public name, and the package re-exports nothing. Its one
caller is the call counter in ``lionagi.operations._overlap``, which imports ``chat`` at a
Branch's first counted call that is not part of another and creates one Run per such call
(ADR-0123 Amendment 2).
"""
