// Copyright (C) 2026 HaiyangLi
// SPDX-License-Identifier: Apache-2.0
//! Security classification levels forming a lattice.
//!
//! 4-level lattice: Public < Internal < Confidential < Secret.
//! Information can only flow from lower to higher levels (no leakage).

/// Security classification levels forming a lattice.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[must_use = "security levels must be checked or applied"]
pub enum SecurityLevel {
    /// Publicly accessible data
    Public,
    /// Internal use only (within organization)
    Internal,
    /// Confidential data (restricted access)
    Confidential,
    /// Secret data (highest classification)
    Secret,
}

numbered_wire_enum! {
    SecurityLevel, ParseSecurityLevelError, "security level", "Get the name of this level.",
    4, "All levels from lowest to highest.", "Convert security level to numeric value for ordering.";
    Public = 0 => "public" | "0",
    Internal = 1 => "internal" | "1",
    Confidential = 2 => "confidential" | "2",
    Secret = 3 => "secret" | "3",
}

impl SecurityLevel {
    /// Information flow relation: data at `self` can flow to `other`.
    #[inline]
    pub const fn flows_to(self, other: SecurityLevel) -> bool {
        self.to_u8() <= other.to_u8()
    }

    /// Check if information can flow in either direction.
    pub const fn can_communicate(self, other: SecurityLevel) -> bool {
        self.flows_to(other) || other.flows_to(self)
    }

    /// Least upper bound (join) -- the higher of two levels.
    #[inline]
    pub const fn join(self, other: SecurityLevel) -> SecurityLevel {
        if self.to_u8() >= other.to_u8() {
            self
        } else {
            other
        }
    }

    /// Greatest lower bound (meet) -- the lower of two levels.
    #[inline]
    pub const fn meet(self, other: SecurityLevel) -> SecurityLevel {
        if self.to_u8() <= other.to_u8() {
            self
        } else {
            other
        }
    }

    /// Top element of the lattice.
    pub const TOP: SecurityLevel = SecurityLevel::Secret;

    /// Bottom element of the lattice.
    pub const BOT: SecurityLevel = SecurityLevel::Public;

    /// Get the top (highest) security level.
    #[inline]
    pub const fn top() -> SecurityLevel {
        Self::TOP
    }

    /// Get the bottom (lowest) security level.
    #[inline]
    pub const fn bot() -> SecurityLevel {
        Self::BOT
    }

    /// Check if this is the top level.
    #[inline]
    pub const fn is_top(self) -> bool {
        matches!(self, SecurityLevel::Secret)
    }

    /// Check if this is the bottom level.
    #[inline]
    pub const fn is_bot(self) -> bool {
        matches!(self, SecurityLevel::Public)
    }
}

impl PartialOrd for SecurityLevel {
    #[inline]
    fn partial_cmp(&self, other: &Self) -> Option<std::cmp::Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for SecurityLevel {
    #[inline]
    fn cmp(&self, other: &Self) -> std::cmp::Ordering {
        self.to_u8().cmp(&other.to_u8())
    }
}

impl Default for SecurityLevel {
    fn default() -> Self {
        SecurityLevel::Public
    }
}
