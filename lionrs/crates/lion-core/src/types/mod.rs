// Copyright (C) 2026 HaiyangLi
// SPDX-License-Identifier: Apache-2.0
//! Lion Core Types
//!
//! All core types that correspond 1:1 to Lean specifications.

// Match wire names and aliases after each enum's original normalization.
macro_rules! wire_enum {
    ($ty:ident, $err:ident, $label:literal, $name_doc:literal, [$($trim:ident)?];
     $($variant:ident => $name:literal $(| $alias:literal)*),+ $(,)?) => {
        impl $ty {
            #[doc = $name_doc]
            #[inline]
            pub const fn name(self) -> &'static str {
                match self { $(Self::$variant => $name,)+ }
            }
        }

        impl std::fmt::Display for $ty {
            fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str(self.name())
            }
        }

        #[doc = concat!("Error parsing a ", stringify!($ty), " from string.")]
        #[derive(Debug, Clone, PartialEq, Eq)]
        pub struct $err {
            input: String,
        }

        impl std::fmt::Display for $err {
            fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                write!(f, concat!("invalid ", $label, ": '{}'"), self.input)
            }
        }

        impl std::error::Error for $err {}

        impl std::str::FromStr for $ty {
            type Err = $err;

            fn from_str(s: &str) -> Result<Self, Self::Err> {
                match s$(.$trim())?.to_lowercase().as_str() {
                    $($name $(| $alias)* => Ok(Self::$variant),)+
                    _ => Err($err { input: s.to_string() }),
                }
            }
        }

        #[cfg(feature = "serde")]
        impl serde::Serialize for $ty {
            fn serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
                serializer.serialize_str(self.name())
            }
        }

        #[cfg(feature = "serde")]
        impl<'de> serde::Deserialize<'de> for $ty {
            fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
                let s = <String as serde::Deserialize>::deserialize(deserializer)?;
                s.parse().map_err(serde::de::Error::custom)
            }
        }
    };
}

// Numbered enums also expose stable ordinal conversions and an ordered array.
macro_rules! numbered_wire_enum {
    ($ty:ident, $err:ident, $label:literal, $name_doc:literal,
     $count:literal, $all_doc:literal, $number_doc:literal;
     $($variant:ident = $number:literal => $name:literal | $alias:literal),+ $(,)?) => {
        wire_enum! {
            $ty, $err, $label, $name_doc, [];
            $($variant => $name | $alias,)+
        }

        impl $ty {
            #[doc = $all_doc]
            pub const ALL: [Self; $count] = [$(Self::$variant),+];

            #[doc = $number_doc]
            #[inline]
            pub const fn to_u8(self) -> u8 {
                match self { $(Self::$variant => $number,)+ }
            }

            /// Try to convert from u8.
            pub const fn from_u8(value: u8) -> Option<Self> {
                match value {
                    $($number => Some(Self::$variant),)+
                    _ => None,
                }
            }
        }
    };
}

mod capability;
mod identifiers;
mod policy;
mod rights;
mod runtime;
mod security;

pub use capability::{
    Blake3Hash, CapPayload, Capability, CapabilityError, Hash32, Key, LogEvent, RuntimeTag,
    SealedTag, SymbolicTag,
};
pub use identifiers::*;
pub use policy::{
    Action, ParsePolicyDecisionError, PolicyContext, PolicyDecision, PolicyDecisionFn, PolicyError,
    PolicyState,
};
pub use rights::{ParseRightError, Right, Rights, RightsError, RightsIter};
pub use runtime::{MemRegion, MsgState, ParseMemRegionError, ParseMsgStateError};
pub use security::{ParseSecurityLevelError, SecurityLevel};
