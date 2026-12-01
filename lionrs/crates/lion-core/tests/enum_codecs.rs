// Copyright (C) 2026 HaiyangLi
// SPDX-License-Identifier: Apache-2.0

use lion_core::{
    MsgState, ParseMsgStateError, ParsePolicyDecisionError, ParseRightError,
    ParseSecurityLevelError, PolicyDecision, Right, SecurityLevel,
};

macro_rules! check_enum {
    ($ty:ident, $err:ident, $label:literal, trim = $trim:literal;
     $($variant:ident => $name:literal $(| $alias:literal)?),+ $(,)?) => {{
        let invalid = " Bad'\n ";
        let error: $err = invalid.parse::<$ty>().unwrap_err();
        assert_eq!(error, error.clone());
        assert_eq!(error.to_string(), format!("invalid {}: '{invalid}'", $label));
        assert_eq!(format!("{error:?}"), format!("{} {{ input: {invalid:?} }}", stringify!($err)));
        #[cfg(feature = "serde")]
        {
            use serde_json::{from_value, json};
            assert_eq!(from_value::<$ty>(json!(invalid)).unwrap_err().to_string(), error.to_string());
            assert_eq!(from_value::<$ty>(json!(2)).unwrap_err().to_string(),
                       from_value::<String>(json!(2)).unwrap_err().to_string());
        }

        $(
            let value = $ty::$variant;
            assert_eq!(value.name(), $name);
            assert_eq!(value.to_string(), $name);
            assert_eq!(format!("{value:?}"), stringify!($variant));
            #[cfg(feature = "serde")]
            assert_eq!(serde_json::to_value(value).unwrap(), serde_json::json!($name));
            for input in [$name $(, $alias)?] {
                assert_eq!(input.to_uppercase().parse::<$ty>().unwrap(), value);
                let padded = format!("\u{2003}{input}\u{a0}");
                assert_eq!(padded.parse::<$ty>().ok(), $trim.then_some(value));
                #[cfg(feature = "serde")]
                {
                    use serde_json::{from_value, json};
                    assert_eq!(from_value::<$ty>(json!(input)).unwrap(), value);
                    assert_eq!(from_value::<$ty>(json!(padded)).ok(), $trim.then_some(value));
                }
            }
        )+
        [$($ty::$variant),+]
    }};
}

#[test]
fn consumer_wire_formats_and_numeric_mappings() {
    let rights = check_enum! {
        Right, ParseRightError, "right", trim = false;
        Read => "read" | "r",
        Write => "write" | "w",
        Execute => "execute" | "x",
        Create => "create" | "c",
        Delete => "delete" | "d",
        Send => "send" | "s",
        Receive => "receive" | "v",
        Delegate => "delegate" | "g",
        Revoke => "revoke" | "k",
        Declassify => "declassify" | "y",
    };
    let levels = check_enum! {
        SecurityLevel, ParseSecurityLevelError, "security level", trim = false;
        Public => "public" | "0",
        Internal => "internal" | "1",
        Confidential => "confidential" | "2",
        Secret => "secret" | "3",
    };
    let _ = check_enum! {
        PolicyDecision, ParsePolicyDecisionError, "policy decision", trim = true;
        Permit => "permit", Deny => "deny", Indeterminate => "indeterminate",
    };
    let _ = check_enum! {
        MsgState, ParseMsgStateError, "message state", trim = true;
        Sent => "sent", Queued => "queued", Delivered => "delivered", Dropped => "dropped",
    };
    assert_eq!("K".parse::<Right>().unwrap(), Right::Revoke);

    const RIGHTS: [Right; 10] = Right::ALL;
    const LEVELS: [SecurityLevel; 4] = SecurityLevel::ALL;
    const RIGHT: Option<Right> = Right::from_u8(Right::Delegate.to_u8());
    const LEVEL: Option<SecurityLevel> = SecurityLevel::from_u8(SecurityLevel::Secret.to_u8());
    const NAMES: [&str; 4] = [
        Right::Delegate.name(),
        SecurityLevel::Secret.name(),
        PolicyDecision::Permit.name(),
        MsgState::Sent.name(),
    ];
    assert_eq!(RIGHT, Some(Right::Delegate));
    assert_eq!(LEVEL, Some(SecurityLevel::Secret));
    assert_eq!(NAMES, ["delegate", "secret", "permit", "sent"]);
    assert_eq!(RIGHTS, rights);
    assert_eq!(LEVELS, levels);
    for n in u8::MIN..=u8::MAX {
        let right = rights.get(usize::from(n)).copied();
        let level = levels.get(usize::from(n)).copied();
        assert_eq!(Right::from_u8(n), right);
        assert_eq!(SecurityLevel::from_u8(n), level);
        if let Some(value) = right {
            assert_eq!(value.to_u8(), n);
        }
        if let Some(value) = level {
            assert_eq!(value.to_u8(), n);
        }
    }
}
