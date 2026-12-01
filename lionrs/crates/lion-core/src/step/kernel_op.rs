// Copyright (C) 2026 HaiyangLi
// SPDX-License-Identifier: Apache-2.0
//! Lion Step Kernel Operations
//!
//! Corresponds to: Lion/Step/KernelOp.lean
//!
//! Kernel-internal operations (trusted TCB).

use crate::state::State;
use crate::types::{ActorId, ThreadId, WorkflowId};

use super::{KernelOpError, StepError};

/// Kernel-internal operations (no external trigger)
///
/// Corresponds to Lean: `inductive KernelOp`
#[derive(Debug, Clone, PartialEq, Eq)]
#[must_use = "kernel operations must be executed"]
pub enum KernelOp {
    /// Deliver one message to actor
    ///
    /// Corresponds to Lean: `| route_one (dst : ActorId)`
    RouteOne {
        /// Destination actor to receive the message
        dst: ActorId,
    },

    /// Advance workflow
    ///
    /// Corresponds to Lean: `| workflow_tick (w : WorkflowId)`
    WorkflowTick {
        /// Workflow to advance
        wid: WorkflowId,
    },

    /// Increment global time
    ///
    /// Corresponds to Lean: `| time_tick`
    TimeTick,

    /// Unblock actor waiting to send
    ///
    /// Corresponds to Lean: `| unblock_send (dst : ActorId)`
    UnblockSend {
        /// Destination actor to unblock
        dst: ActorId,
    },

    /// Context switch between threads
    ///
    /// Corresponds to Lean: `| thread_switch (from_ to_ : ThreadId)`
    ThreadSwitch {
        /// Thread to switch from
        from: ThreadId,
        /// Thread to switch to
        to: ThreadId,
    },
}

impl KernelOp {
    /// Execute the kernel operation
    ///
    /// Corresponds to Lean: `def KernelExecInternal`
    ///
    /// Each operation modifies only its designated state component:
    /// - route_one: moves message from pending to mailbox
    /// - time_tick: increments global time
    /// - workflow_tick: advances workflow state
    /// - unblock_send: clears blockedOn for actor
    ///
    /// # Errors
    ///
    /// Returns `StepError::ActorNotFound` if the destination actor does not exist (RouteOne, UnblockSend).
    /// Returns `StepError::KernelOpFailed` if the actor has no pending messages or its mailbox is full (RouteOne).
    /// Returns `StepError::KernelOpFailed` if the workflow is not found or is not running (WorkflowTick).
    pub fn execute(&self, state: &State) -> Result<State, StepError> {
        let operation = self.prepare(state)?;
        let mut next = state.clone();
        operation.apply(&mut next)?;
        Ok(next)
    }

    /// Execute the kernel operation (mutating version).
    ///
    /// Same validation as `execute` but modifies `&mut State` in place.
    pub fn execute_mut(&self, state: &mut State) -> Result<(), StepError> {
        self.prepare(state)?.apply(state)
    }

    fn prepare(&self, state: &State) -> Result<PreparedKernelOp, StepError> {
        match *self {
            KernelOp::RouteOne { dst } => {
                let actor = state.get_actor(dst).ok_or(StepError::ActorNotFound(dst))?;

                // Check pending queue has messages before checking mailbox capacity.
                if actor.pending_len() == 0 {
                    return Err(StepError::KernelOpFailed(
                        KernelOpError::NoPendingMessages { dst },
                    ));
                }
                if actor.mailbox_len() >= actor.capacity() {
                    return Err(StepError::KernelOpFailed(
                        KernelOpError::MailboxAtCapacity { dst },
                    ));
                }
                Ok(PreparedKernelOp::RouteOne(dst))
            }
            KernelOp::WorkflowTick { wid } => {
                let workflow = state.get_workflow(wid).ok_or(StepError::KernelOpFailed(
                    KernelOpError::WorkflowNotFound { wid },
                ))?;

                if !workflow.is_running() {
                    return Err(StepError::KernelOpFailed(
                        KernelOpError::WorkflowNotRunning { wid },
                    ));
                }
                Ok(PreparedKernelOp::WorkflowTick)
            }
            KernelOp::TimeTick => Ok(PreparedKernelOp::TimeTick),
            KernelOp::UnblockSend { dst } => {
                state.get_actor(dst).ok_or(StepError::ActorNotFound(dst))?;
                Ok(PreparedKernelOp::UnblockSend(dst))
            }
            KernelOp::ThreadSwitch { .. } => {
                // Save the outgoing registers, then restore the incoming registers and make
                // that thread running. State does not yet include threads/scheduler (Phase 3).
                // Corresponds to Lean: `KernelExecInternal (.thread_switch from_ to_)`.
                Err(StepError::KernelOpFailed(KernelOpError::NotImplemented {
                    operation: "thread_switch",
                }))
            }
        }
    }
}

enum PreparedKernelOp {
    /// Move the first pending message to the mailbox without exceeding capacity.
    ///
    /// Corresponds to Lean: `KernelExecInternal .route_one`.
    RouteOne(ActorId),

    /// Advance workflow state, preserving the has-work invariant.
    ///
    /// Corresponds to Lean: `KernelExecInternal .workflow_tick`.
    ///
    /// The formal model abstracts workflow advancement. This validates preconditions and leaves
    /// state unchanged. A concrete implementation would advance node states based on
    /// dependencies. The copied path retains the identity clone for API uniformity.
    WorkflowTick,

    /// Increment time and kernel time.
    ///
    /// Corresponds to Lean: `KernelExecInternal .time_tick`.
    TimeTick,

    /// Clear blockedOn for the destination actor.
    ///
    /// Corresponds to Lean: `KernelExecInternal .unblock_send`.
    UnblockSend(ActorId),
}

impl PreparedKernelOp {
    fn apply(self, state: &mut State) -> Result<(), StepError> {
        match self {
            Self::RouteOne(dst) => {
                if let Some(actor) = state.get_actor_mut(dst) {
                    let _ = actor.deliver_mut();
                }
            }
            Self::WorkflowTick => {}
            Self::TimeTick => state.tick().map_err(|error| {
                StepError::KernelOpFailed(KernelOpError::CounterOverflow(error.to_string()))
            })?,
            Self::UnblockSend(dst) => {
                if let Some(actor) = state.get_actor_mut(dst) {
                    actor.unblock_mut();
                }
            }
        }
        Ok(())
    }
}

// ============== FRAME THEOREMS ==============
//
// These correspond to Lean's comprehensive frame theorems.
// In Rust, we verify these properties through tests.

#[cfg(test)]
mod tests {
    use super::KernelOpError::{
        CounterOverflow, MailboxAtCapacity, NoPendingMessages, NotImplemented, WorkflowNotFound,
        WorkflowNotRunning,
    };
    use super::StepError::{ActorNotFound, KernelOpFailed};
    use super::*;
    use crate::state::{ActorRuntime, Message, PluginState, WorkflowInstance, WorkflowStatus};
    use crate::types::SecurityLevel;

    fn make_test_message(id: u128) -> Message {
        Message::new(id, 1, 2, SecurityLevel::Public, vec![1, 2, 3])
    }

    fn assert_refused_in_both_paths(
        op: &KernelOp,
        state: &mut State,
        expected: impl Fn(StepError) -> bool,
    ) {
        for result in [op.execute(state).map(drop), op.execute_mut(state)] {
            assert!(expected(result.expect_err("kernel operation should fail")));
        }
    }

    #[test]
    fn test_time_tick_increments_time() {
        let state = State::empty();
        assert_eq!(state.time(), 0);

        let op = KernelOp::TimeTick;
        let new_state = op.execute(&state).expect("time_tick should succeed");

        assert_eq!(new_state.time(), 1);
    }

    #[test]
    fn test_time_tick_overflow_preserves_clock_and_mailbox() {
        let mut state = State::empty();
        let mut actor = ActorRuntime::empty(1);
        actor.enqueue_pending_mut(make_test_message(42));
        let _ = actor.deliver_mut();
        state.insert_actor(1, actor).unwrap();
        state.kernel_mut().now = u64::MAX - 1;

        let op = KernelOp::TimeTick;
        assert_eq!(op.execute(&state).unwrap().time(), u64::MAX);
        assert_eq!(state.time(), u64::MAX - 1);
        op.execute_mut(&mut state).unwrap();
        assert_eq!(state.time(), u64::MAX);
        assert_refused_in_both_paths(&op, &mut state, |error| {
            matches!(error, KernelOpFailed(CounterOverflow(message))
                if message == "time counter overflow")
        });
        assert_eq!(state.time(), u64::MAX);
        let message = state.get_actor(1).unwrap().mailbox.front().unwrap();
        assert_eq!(message.id(), 42);
        assert_eq!(message.body().as_slice(), &[1, 2, 3]);
    }

    #[test]
    fn test_time_tick_preserves_plugins() {
        // Corresponds to Lean: time_tick_comprehensive_frame (plugins unchanged)
        let mut state = State::empty();
        let _ = state.insert_plugin(1, PluginState::empty(SecurityLevel::Public, 100));

        let op = KernelOp::TimeTick;
        let new_state = op.execute(&state).expect("time_tick should succeed");

        // Plugins should be unchanged
        assert!(new_state.get_plugin(1).is_some());
        assert_eq!(
            new_state.get_plugin(1).map(|p| p.memory_bounds()),
            Some(100)
        );
    }

    #[test]
    fn test_time_tick_preserves_actors() {
        // Corresponds to Lean: time_tick_comprehensive_frame (actors unchanged)
        let mut state = State::empty();
        let _ = state.insert_actor(1, ActorRuntime::empty(10));

        let op = KernelOp::TimeTick;
        let new_state = op.execute(&state).expect("time_tick should succeed");

        // Actors should be unchanged
        assert!(new_state.get_actor(1).is_some());
        assert_eq!(new_state.get_actor(1).map(|a| a.capacity()), Some(10));
    }

    #[test]
    fn test_route_one_moves_message() {
        let mut state = State::empty();
        let mut actor = ActorRuntime::empty(10);
        actor.enqueue_pending_mut(make_test_message(42));
        state.insert_actor(1, actor).unwrap();

        assert_eq!(state.get_actor(1).map(|a| a.pending_len()), Some(1));
        assert_eq!(state.get_actor(1).map(|a| a.mailbox_len()), Some(0));

        let op = KernelOp::RouteOne { dst: 1 };
        let new_state = op.execute(&state).expect("route_one should succeed");

        let actor = new_state.get_actor(1).unwrap();
        assert_eq!(actor.pending_len(), 0);
        assert_eq!(actor.mailbox.front().unwrap().id(), 42);
        assert_eq!(state.get_actor(1).unwrap().pending_len(), 1);

        op.execute_mut(&mut state).unwrap();
        let actor = state.get_actor(1).unwrap();
        assert_eq!(actor.pending_len(), 0);
        assert_eq!(actor.mailbox.front().unwrap().id(), 42);
    }

    #[test]
    fn test_route_one_preserves_other_actors() {
        // Corresponds to Lean: route_one_comprehensive_frame (other actors unchanged)
        let mut state = State::empty();

        let mut actor1 = ActorRuntime::empty(10);
        actor1.enqueue_pending_mut(make_test_message(1));
        state.insert_actor(1, actor1).unwrap();

        let actor2 = ActorRuntime::empty(5);
        state.insert_actor(2, actor2).unwrap();

        let op = KernelOp::RouteOne { dst: 1 };
        let new_state = op.execute(&state).expect("route_one should succeed");

        // Actor 2 should be unchanged
        assert_eq!(new_state.get_actor(2).map(|a| a.capacity()), Some(5));
        assert_eq!(new_state.get_actor(2).map(|a| a.pending_len()), Some(0));
    }

    #[test]
    fn test_route_one_preserves_plugins() {
        // Corresponds to Lean: route_one_memory_unchanged
        let mut state = State::empty();

        let mut actor = ActorRuntime::empty(10);
        actor.enqueue_pending_mut(make_test_message(1));
        state.insert_actor(1, actor).unwrap();

        let _ = state.insert_plugin(1, PluginState::empty(SecurityLevel::Secret, 1024));

        let op = KernelOp::RouteOne { dst: 1 };
        let new_state = op.execute(&state).expect("route_one should succeed");

        // Plugin should be unchanged
        assert_eq!(new_state.plugin_level(1), Some(SecurityLevel::Secret));
    }

    #[test]
    fn test_route_one_no_pending_fails() {
        let mut state = State::empty();
        let op = KernelOp::RouteOne { dst: 1 };
        assert_refused_in_both_paths(&op, &mut state, |error| matches!(error, ActorNotFound(1)));
        state.insert_actor(1, ActorRuntime::empty(0)).unwrap();
        assert_refused_in_both_paths(&op, &mut state, |error| {
            matches!(error, KernelOpFailed(NoPendingMessages { dst: 1 }))
        });
    }

    #[test]
    fn test_route_one_mailbox_full_fails() {
        let mut state = State::empty();

        // Create actor with capacity 1, full mailbox
        let mut actor = ActorRuntime::empty(1);
        actor.enqueue_pending_mut(make_test_message(1));
        let _ = actor.deliver_mut(); // Fill mailbox
        actor.enqueue_pending_mut(make_test_message(2)); // Add another pending
        state.insert_actor(1, actor).unwrap();

        let op = KernelOp::RouteOne { dst: 1 };
        assert_refused_in_both_paths(&op, &mut state, |error| {
            matches!(error, KernelOpFailed(MailboxAtCapacity { dst: 1 }))
        });
        let actor = state.get_actor(1).unwrap();
        assert_eq!(actor.mailbox.front().unwrap().id(), 1);
        assert_eq!(actor.pending.front().unwrap().id(), 2);
    }

    #[test]
    fn test_unblock_send_clears_blocked() {
        let mut state = State::empty();
        let mut actor = ActorRuntime::empty(10);
        actor.set_blocked_mut(42);
        state.insert_actor(1, actor).unwrap();

        assert!(state.get_actor(1).map(|a| a.is_blocked()).unwrap_or(false));

        let op = KernelOp::UnblockSend { dst: 1 };
        let new_state = op.execute(&state).expect("unblock_send should succeed");

        assert!(!new_state
            .get_actor(1)
            .map(|a| a.is_blocked())
            .unwrap_or(true));
    }

    #[test]
    fn test_unblock_send_preserves_mailbox() {
        // Corresponds to Lean: unblock_send_comprehensive_frame
        let mut state = State::empty();
        let mut actor = ActorRuntime::empty(10);
        actor.enqueue_pending_mut(make_test_message(1));
        let _ = actor.deliver_mut();
        actor.set_blocked_mut(42);
        state.insert_actor(1, actor).unwrap();

        let initial_mailbox_len = state.get_actor(1).map(|a| a.mailbox_len()).unwrap_or(0);

        let op = KernelOp::UnblockSend { dst: 1 };
        let new_state = op.execute(&state).expect("unblock_send should succeed");

        let final_mailbox_len = new_state.get_actor(1).map(|a| a.mailbox_len()).unwrap_or(0);
        assert_eq!(initial_mailbox_len, final_mailbox_len);
    }

    #[test]
    fn test_workflow_tick_not_found() {
        let mut state = State::empty();
        let op = KernelOp::WorkflowTick { wid: 999 };
        assert_refused_in_both_paths(&op, &mut state, |error| {
            matches!(error, KernelOpFailed(WorkflowNotFound { wid: 999 }))
        });

        let mut workflow = WorkflowInstance::running(100);
        workflow.status = WorkflowStatus::Success;
        state.insert_workflow(999, workflow).unwrap();
        assert_refused_in_both_paths(&op, &mut state, |error| {
            matches!(error, KernelOpFailed(WorkflowNotRunning { wid: 999 }))
        });
    }

    #[test]
    fn test_thread_switch_remains_unsupported() {
        let mut state = State::empty();
        let op = KernelOp::ThreadSwitch { from: 1, to: 2 };
        assert_refused_in_both_paths(&op, &mut state, |error| {
            matches!(
                error,
                KernelOpFailed(NotImplemented {
                    operation: "thread_switch"
                })
            )
        });
    }

    #[test]
    fn test_workflow_tick_preserves_other_workflows() {
        // Corresponds to Lean: workflow_tick_comprehensive_frame
        let mut state = State::empty();

        let _ = state.insert_workflow(1, WorkflowInstance::running(100));
        let _ = state.insert_workflow(2, WorkflowInstance::running(200));

        let op = KernelOp::WorkflowTick { wid: 1 };
        let new_state = op.execute(&state).expect("workflow_tick should succeed");

        // Workflow 2 should be unchanged
        assert!(new_state
            .get_workflow(2)
            .map(|w| w.is_running())
            .unwrap_or(false));
    }
}
