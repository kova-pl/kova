---- MODULE System ----
EXTENDS Naturals
VARIABLES v_turn, v_served
vars == <<v_turn, v_served>>
TypeOK ==
    /\ v_turn \in {1, 2}
    /\ v_served \in {0, 1, 2}
Init == TypeOK /\ (v_turn = 1 /\ v_served = 0)
A_Poll ==
    /\ (v_turn = 1)
    /\ v_turn' = 2
    /\ v_served' = 1
A_Yield ==
    /\ (v_turn = 2)
    /\ v_turn' = 1
    /\ v_served' = 2
I_Cursor == (((v_turn = 1 /\ v_served = 0) \/ (v_turn = 2 /\ v_served = 1) \/ (v_turn = 1 /\ v_served = 2)))
L_RecurringOne == []<>(v_served = 1)
L_RecurringTwo == []<>(v_served = 2)
Next ==
    \/ A_Poll
    \/ A_Yield
Spec == Init /\ [][Next]_vars
        /\ WF_vars(A_Poll)
        /\ WF_vars(A_Yield)
====
