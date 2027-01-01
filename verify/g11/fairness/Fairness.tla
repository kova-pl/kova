---------------- MODULE Fairness ----------------
EXTENDS Naturals
CONSTANT Tasks
ASSUME Tasks = {1,2}
VARIABLES turn, bypass, ticks, last
vars == <<turn,bypass,ticks,last>>
Init == /\ turn = 1 /\ bypass = 1 /\ ticks = 2 /\ last = 0
Eligible(t) == t \in Tasks
Served(t) == last = t
\* Bounded work until the next enabled point. Clear the service pulse.
Poll == /\ ticks > 0 /\ ticks' = ticks - 1 /\ last' = 0
        /\ UNCHANGED <<turn,bypass>>
\* The executor may bypass the cursor once. Fairness is on the whole
\* dispatch operation and does not constrain its choice of task.
Yield == /\ ticks = 0 /\ ticks' = 2
         /\ \E t \in Tasks :
               /\ t = turn \/ bypass > 0
               /\ last' = t
               /\ turn' = IF t = turn THEN 3 - turn ELSE turn
               /\ bypass' = IF t = turn THEN 1 ELSE bypass - 1
Next == Poll \/ Yield
UnfairSpec == Init /\ [][Next]_vars /\ WF_vars(Poll)
Spec == UnfairSpec /\ WF_vars(Yield)
TypeOK == /\ turn \in Tasks /\ last \in Tasks \cup {0}
          /\ bypass \in 0..1 /\ ticks \in 0..2
EventuallyServed == \A t \in Tasks : Eligible(t) ~> Served(t)
================================================
