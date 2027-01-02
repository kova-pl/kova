---- MODULE System ----
EXTENDS Naturals
VARIABLES v_effect, v_frame, v_runtime, v_cap, v_executed
vars == <<v_effect, v_frame, v_runtime, v_cap, v_executed>>
TypeOK ==
    /\ v_effect \in {"Known", "Drop", "Extern", "Unknown"}
    /\ v_frame \in {"Owned", "Borrowed"}
    /\ v_runtime \in {"Open", "Locked"}
    /\ v_cap \in {"Poll", "Yield", "Migrate", "Cancel"}
    /\ v_executed \in {"None", "Poll", "Yield", "Migrate", "Cancel"}
Init == TypeOK /\ (v_effect = "Known" /\ v_frame = "Owned" /\ v_runtime = "Open" /\ v_cap = "Poll" /\ v_executed = "None")
A_Poll ==
    /\ (v_effect = "Known" /\ v_frame = "Owned" /\ v_runtime = "Open" /\ v_cap = "Poll")
    /\ UNCHANGED v_effect
    /\ UNCHANGED v_frame
    /\ UNCHANGED v_runtime
    /\ UNCHANGED v_cap
    /\ v_executed' = "Poll"
A_Yield ==
    /\ (v_effect = "Known" /\ v_frame = "Owned" /\ v_runtime = "Open" /\ v_cap = "Yield")
    /\ UNCHANGED v_effect
    /\ UNCHANGED v_frame
    /\ UNCHANGED v_runtime
    /\ UNCHANGED v_cap
    /\ v_executed' = "Yield"
A_Migrate ==
    /\ (v_effect = "Known" /\ v_frame = "Owned" /\ v_runtime = "Open" /\ v_cap = "Migrate")
    /\ UNCHANGED v_effect
    /\ UNCHANGED v_frame
    /\ UNCHANGED v_runtime
    /\ UNCHANGED v_cap
    /\ v_executed' = "Migrate"
A_Cancel ==
    /\ (v_effect = "Known" /\ v_frame = "Owned" /\ v_runtime = "Open" /\ v_cap = "Cancel")
    /\ UNCHANGED v_effect
    /\ UNCHANGED v_frame
    /\ UNCHANGED v_runtime
    /\ UNCHANGED v_cap
    /\ v_executed' = "Cancel"
A_Observe ==
    /\ (v_executed = "None")
    /\ v_effect' = "Drop"
    /\ UNCHANGED v_frame
    /\ UNCHANGED v_runtime
    /\ UNCHANGED v_cap
    /\ UNCHANGED v_executed
A_Publish ==
    /\ (v_effect = "Drop")
    /\ v_effect' = "Extern"
    /\ UNCHANGED v_frame
    /\ UNCHANGED v_runtime
    /\ UNCHANGED v_cap
    /\ UNCHANGED v_executed
A_Adjust ==
    /\ (v_effect = "Extern")
    /\ v_effect' = "Unknown"
    /\ UNCHANGED v_frame
    /\ UNCHANGED v_runtime
    /\ UNCHANGED v_cap
    /\ UNCHANGED v_executed
A_Finish ==
    /\ TRUE
    /\ v_effect' = "Known"
    /\ UNCHANGED v_frame
    /\ UNCHANGED v_runtime
    /\ v_cap' = "Yield"
    /\ v_executed' = "None"
A_Park ==
    /\ TRUE
    /\ UNCHANGED v_effect
    /\ v_frame' = "Borrowed"
    /\ UNCHANGED v_runtime
    /\ v_cap' = "Migrate"
    /\ v_executed' = "None"
A_Wake ==
    /\ TRUE
    /\ UNCHANGED v_effect
    /\ v_frame' = "Owned"
    /\ v_runtime' = "Open"
    /\ UNCHANGED v_cap
    /\ v_executed' = "None"
A_Reserve ==
    /\ TRUE
    /\ UNCHANGED v_effect
    /\ UNCHANGED v_frame
    /\ v_runtime' = "Locked"
    /\ v_cap' = "Cancel"
    /\ v_executed' = "None"
I_PollSafe == (((~(v_executed = "Poll")) \/ (v_effect = "Known" /\ v_frame = "Owned" /\ v_runtime = "Open" /\ v_cap = "Poll")))
I_YieldSafe == (((~(v_executed = "Yield")) \/ (v_effect = "Known" /\ v_frame = "Owned" /\ v_runtime = "Open" /\ v_cap = "Yield")))
I_MigrateSafe == (((~(v_executed = "Migrate")) \/ (v_effect = "Known" /\ v_frame = "Owned" /\ v_runtime = "Open" /\ v_cap = "Migrate")))
I_CancelSafe == (((~(v_executed = "Cancel")) \/ (v_effect = "Known" /\ v_frame = "Owned" /\ v_runtime = "Open" /\ v_cap = "Cancel")))
Next ==
    \/ A_Poll
    \/ A_Yield
    \/ A_Migrate
    \/ A_Cancel
    \/ A_Observe
    \/ A_Publish
    \/ A_Adjust
    \/ A_Finish
    \/ A_Park
    \/ A_Wake
    \/ A_Reserve
Spec == Init /\ [][Next]_vars
====
