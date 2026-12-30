---- MODULE System ----
EXTENDS Naturals
VARIABLES v_turn, v_phase
vars == <<v_turn, v_phase>>
TypeOK ==
    /\ v_turn \in {1, 2}
    /\ v_phase \in {"Poll", "Ready", "Dispatched"}
Init == TypeOK /\ (v_turn = 1 /\ v_phase = "Poll")
A_Poll ==
    /\ (v_phase = "Poll")
    /\ UNCHANGED v_turn
    /\ v_phase' = "Ready"
A_Yield ==
    /\ (v_phase = "Ready")
    /\ UNCHANGED v_turn
    /\ v_phase' = "Dispatched"
A_Finish ==
    /\ (v_phase = "Dispatched" /\ v_turn = 1)
    /\ v_turn' = 2
    /\ v_phase' = "Poll"
A_Adjust ==
    /\ (v_phase = "Dispatched" /\ v_turn = 2)
    /\ v_turn' = 1
    /\ v_phase' = "Poll"
L_RecurringOne == []<>(v_phase = "Dispatched" /\ v_turn = 1)
L_RecurringTwo == []<>(v_phase = "Dispatched" /\ v_turn = 2)
Next ==
    \/ A_Poll
    \/ A_Yield
    \/ A_Finish
    \/ A_Adjust
Spec == Init /\ [][Next]_vars
        /\ WF_vars(A_Poll)
        /\ WF_vars(A_Yield)
        /\ WF_vars(A_Finish)
        /\ WF_vars(A_Adjust)
====
