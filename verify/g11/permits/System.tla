---- MODULE System ----
EXTENDS Naturals
VARIABLES v_target, v_generation, v_parent, v_child, v_outstanding, v_origin
vars == <<v_target, v_generation, v_parent, v_child, v_outstanding, v_origin>>
TypeOK ==
    /\ v_target \in {0, 2}
    /\ v_generation \in {1, 2}
    /\ v_parent \in {"Free", "Reserved", "Lease"}
    /\ v_child \in {"Free", "Reserved"}
    /\ v_outstanding \in {0, 1, 2}
    /\ v_origin \in {1, 2}
Init == TypeOK /\ (v_target = 2 /\ v_generation = 1 /\ v_parent = "Free" /\ v_child = "Free" /\ v_outstanding = 0 /\ v_origin = 1)
A_Reserve ==
    /\ (v_generation = 1 /\ v_target = 2 /\ v_outstanding = 0)
    /\ UNCHANGED v_target
    /\ UNCHANGED v_generation
    /\ v_parent' = "Reserved"
    /\ v_child' = "Reserved"
    /\ v_outstanding' = 2
    /\ UNCHANGED v_origin
A_Transfer ==
    /\ (v_generation = 1 /\ v_parent = "Reserved")
    /\ UNCHANGED v_target
    /\ UNCHANGED v_generation
    /\ v_parent' = "Lease"
    /\ UNCHANGED v_child
    /\ UNCHANGED v_outstanding
    /\ UNCHANGED v_origin
A_FailSpawn ==
    /\ (v_child = "Reserved")
    /\ UNCHANGED v_target
    /\ UNCHANGED v_generation
    /\ UNCHANGED v_parent
    /\ v_child' = "Free"
    /\ v_outstanding' = 1
    /\ UNCHANGED v_origin
A_Adjust ==
    /\ TRUE
    /\ v_target' = 0
    /\ UNCHANGED v_generation
    /\ UNCHANGED v_parent
    /\ UNCHANGED v_child
    /\ UNCHANGED v_outstanding
    /\ UNCHANGED v_origin
A_RetireGeneration ==
    /\ (v_generation = 1)
    /\ UNCHANGED v_target
    /\ v_generation' = 2
    /\ UNCHANGED v_parent
    /\ UNCHANGED v_child
    /\ UNCHANGED v_outstanding
    /\ UNCHANGED v_origin
A_Release ==
    /\ (v_child = "Free" /\ v_origin = 1)
    /\ UNCHANGED v_target
    /\ UNCHANGED v_generation
    /\ v_parent' = "Free"
    /\ UNCHANGED v_child
    /\ v_outstanding' = 0
    /\ UNCHANGED v_origin
A_Finish ==
    /\ (v_origin = 2)
    /\ UNCHANGED v_target
    /\ UNCHANGED v_generation
    /\ v_parent' = "Free"
    /\ UNCHANGED v_child
    /\ v_outstanding' = 0
    /\ UNCHANGED v_origin
A_Publish ==
    /\ (v_generation = 2 /\ v_target = 2 /\ v_outstanding = 0)
    /\ UNCHANGED v_target
    /\ UNCHANGED v_generation
    /\ v_parent' = "Lease"
    /\ UNCHANGED v_child
    /\ v_outstanding' = 1
    /\ v_origin' = 2
I_Conservation == (((v_parent = "Free" /\ v_child = "Free" /\ v_outstanding = 0) \/ (((v_child = "Free" /\ v_outstanding = 1) /\ (~(v_parent = "Free")))) \/ (((v_child = "Reserved" /\ v_outstanding = 2) /\ (~(v_parent = "Free"))))))
I_Origin == (((v_origin = 1) \/ (v_generation = 2)))
Next ==
    \/ A_Reserve
    \/ A_Transfer
    \/ A_FailSpawn
    \/ A_Adjust
    \/ A_RetireGeneration
    \/ A_Release
    \/ A_Finish
    \/ A_Publish
Spec == Init /\ [][Next]_vars
====
