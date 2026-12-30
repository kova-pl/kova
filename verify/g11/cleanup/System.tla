---- MODULE System ----
EXTENDS Naturals
VARIABLES v_normal, v_slot, v_execution, v_dependency, v_phase
vars == <<v_normal, v_slot, v_execution, v_dependency, v_phase>>
TypeOK ==
    /\ v_normal \in {2}
    /\ v_slot \in {0, 1}
    /\ v_execution \in {1}
    /\ v_dependency \in BOOLEAN
    /\ v_phase \in {"Live", "Pending", "Queued", "Done"}
Init == TypeOK /\ (v_normal = 2 /\ v_slot = 0 /\ v_execution = 1 /\ v_dependency = FALSE /\ v_phase = "Live")
A_Cancel ==
    /\ (v_phase = "Live")
    /\ UNCHANGED v_normal
    /\ UNCHANGED v_slot
    /\ UNCHANGED v_execution
    /\ UNCHANGED v_dependency
    /\ v_phase' = "Pending"
A_EnqueueCleanup ==
    /\ (v_slot = 0 /\ v_phase = "Pending")
    /\ UNCHANGED v_normal
    /\ v_slot' = 1
    /\ UNCHANGED v_execution
    /\ UNCHANGED v_dependency
    /\ v_phase' = "Queued"
A_Wake ==
    /\ (v_dependency = FALSE)
    /\ UNCHANGED v_normal
    /\ UNCHANGED v_slot
    /\ UNCHANGED v_execution
    /\ v_dependency' = TRUE
    /\ UNCHANGED v_phase
A_RunCleanup ==
    /\ (v_slot = 1 /\ v_dependency = TRUE /\ v_execution = 1)
    /\ UNCHANGED v_normal
    /\ v_slot' = 0
    /\ UNCHANGED v_execution
    /\ UNCHANGED v_dependency
    /\ v_phase' = "Done"
I_Isolated == (((v_slot = 1 /\ v_phase = "Queued") \/ (((v_slot = 0) /\ (~(v_phase = "Queued"))))))
L_Drain == []<>(((v_phase = "Live") \/ (v_phase = "Done")))
Next ==
    \/ A_Cancel
    \/ A_EnqueueCleanup
    \/ A_Wake
    \/ A_RunCleanup
Spec == Init /\ [][Next]_vars
        /\ WF_vars(A_EnqueueCleanup)
        /\ WF_vars(A_Wake)
        /\ WF_vars(A_RunCleanup)
====
