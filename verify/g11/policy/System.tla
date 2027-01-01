---- MODULE System ----
EXTENDS Naturals
VARIABLES v_owner, v_proposal, v_queued
vars == <<v_owner, v_proposal, v_queued>>
TypeOK ==
    /\ v_owner \in {"Queue", "One", "Two", "Parked"}
    /\ v_proposal \in {0, 1, 2}
    /\ v_queued \in BOOLEAN
Init == TypeOK /\ (v_owner = "Queue" /\ v_proposal = 0 /\ v_queued = TRUE)
A_Observe ==
    /\ TRUE
    /\ UNCHANGED v_owner
    /\ v_proposal' = 1
    /\ UNCHANGED v_queued
A_Publish ==
    /\ TRUE
    /\ UNCHANGED v_owner
    /\ v_proposal' = 2
    /\ UNCHANGED v_queued
A_Migrate ==
    /\ (v_queued = TRUE /\ v_proposal = 1)
    /\ v_owner' = "One"
    /\ UNCHANGED v_proposal
    /\ v_queued' = FALSE
A_Adjust ==
    /\ (((v_proposal = 2) \/ (v_queued = FALSE)))
    /\ UNCHANGED v_owner
    /\ v_proposal' = 0
    /\ UNCHANGED v_queued
A_Park ==
    /\ (v_owner = "One")
    /\ v_owner' = "Parked"
    /\ UNCHANGED v_proposal
    /\ UNCHANGED v_queued
A_Wake ==
    /\ (v_owner = "Parked")
    /\ v_owner' = "Queue"
    /\ UNCHANGED v_proposal
    /\ v_queued' = TRUE
A_Yield ==
    /\ (v_owner = "One")
    /\ v_owner' = "Queue"
    /\ UNCHANGED v_proposal
    /\ v_queued' = TRUE
I_Isolation == (~(v_owner = "Two"))
I_Unique == (((v_owner = "Queue" /\ v_queued = TRUE) \/ (((v_queued = FALSE) /\ (~(v_owner = "Queue"))))))
Next ==
    \/ A_Observe
    \/ A_Publish
    \/ A_Migrate
    \/ A_Adjust
    \/ A_Park
    \/ A_Wake
    \/ A_Yield
Spec == Init /\ [][Next]_vars
====
