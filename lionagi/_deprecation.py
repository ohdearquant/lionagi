# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The releases that deprecation warnings name as their removal target.

``REMOVAL_RELEASE`` removes a deprecated use. ``KEPT_USE_REMOVAL_RELEASE`` is the target for a
deprecated use that is kept through ``REMOVAL_RELEASE``: the first minor release after it that
follows the release shipping the warning. Each warning that names a removal reads these, so a
change of target is one edit here.
"""

__all__ = ("KEPT_USE_REMOVAL_RELEASE", "REMOVAL_RELEASE")

REMOVAL_RELEASE = "2.0.0"
KEPT_USE_REMOVAL_RELEASE = "2.1.0"
