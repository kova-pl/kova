--------------------------- MODULE Fairness ---------------------------
EXTENDS Naturals, FiniteSets

CONSTANT Tasks
ASSUME Tasks = {1, 2}
VARIABLES turn, served
vars == <<turn, served>>

Init == /\ turn = 1
        /\ served = {}

\* One executor service action chooses the next task by a round-robin cursor.
\* Both tasks remain eligible throughout; no per-task fairness is assumed.
Service == \/ /\ turn = 1 /\ turn' = 2 /\ served' = served \cup {1}
           \/ /\ turn = 2 /\ turn' = 1 /\ served' = served \cup {2}
Noise == UNCHANGED vars
Next == Service \/ Noise
Spec == Init /\ [][Next]_vars /\ WF_vars(Service)
UnfairSpec == Init /\ [][Next]_vars
TypeOK == /\ turn \in Tasks /\ served \subseteq Tasks
EventuallyServed == \A t \in Tasks : (t \notin served) ~> (t \in served)
=============================================================================
