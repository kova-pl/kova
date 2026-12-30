---- MODULE System ----
EXTENDS Naturals
VARIABLES v_target, v_obligation, v_generation
vars == <<v_target, v_obligation, v_generation>>
TypeOK ==
    /\ v_target \in {0, 1}
    /\ v_obligation \in {"Free", "Reserved", "Lease", "Stale"}
    /\ v_generation \in {"Current", "Retired"}
Init == TypeOK /\ (v_target = 1 /\ v_obligation = "Free" /\ v_generation = "Current")
A_Reserve ==
    /\ (v_target = 1 /\ v_obligation = "Free" /\ v_generation = "Current")
    /\ UNCHANGED v_target
    /\ v_obligation' = "Reserved"
    /\ UNCHANGED v_generation
A_Transfer ==
    /\ (v_obligation = "Reserved" /\ v_generation = "Current")
    /\ UNCHANGED v_target
    /\ v_obligation' = "Lease"
    /\ UNCHANGED v_generation
A_FailSpawn ==
    /\ (v_obligation = "Reserved")
    /\ UNCHANGED v_target
    /\ v_obligation' = "Free"
    /\ UNCHANGED v_generation
A_Adjust ==
    /\ (v_target = 1)
    /\ v_target' = 0
    /\ UNCHANGED v_obligation
    /\ UNCHANGED v_generation
A_RetireGeneration ==
    /\ (v_generation = "Current" /\ v_obligation = "Lease")
    /\ UNCHANGED v_target
    /\ v_obligation' = "Stale"
    /\ v_generation' = "Retired"
A_Release ==
    /\ (((v_obligation = "Lease") \/ (v_obligation = "Stale")))
    /\ UNCHANGED v_target
    /\ v_obligation' = "Free"
    /\ UNCHANGED v_generation
A_DuplicateRelease ==
    /\ (v_obligation = "Free")
    /\ UNCHANGED v_target
    /\ v_obligation' = "Free"
    /\ UNCHANGED v_generation
I_StaleOnlyAfterRetirement == (((~(v_obligation = "Stale")) \/ (v_generation = "Retired")))
I_NoLiveLeaseAfterRetirement == (((~(v_generation = "Retired")) \/ (~(v_obligation = "Lease"))))
Next ==
    \/ A_Reserve
    \/ A_Transfer
    \/ A_FailSpawn
    \/ A_Adjust
    \/ A_RetireGeneration
    \/ A_Release
    \/ A_DuplicateRelease
Spec == Init /\ [][Next]_vars
====
