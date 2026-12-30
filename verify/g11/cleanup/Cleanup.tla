---------------- MODULE Cleanup ----------------
EXTENDS Naturals, FiniteSets
CONSTANTS Slots, Execution
Tasks == {1,2}
VARIABLES normal, pending, queue, work, available
vars == <<normal,pending,queue,work,available>>
CleanupPending(t) == t \in pending
CleanupDone(t) == work[t] = 0
Init == /\ normal = 2 /\ pending = {} /\ queue = {}
        /\ work \in [Tasks -> 1..2] /\ available = FALSE
Cancel == /\ \E t \in Tasks : work[t] > 0 /\ pending' = pending \cup {t}
          /\ UNCHANGED <<normal,queue,work,available>>
EnqueueCleanup == /\ Cardinality(queue) < Slots
                  /\ \E t \in pending \ queue : queue' = queue \cup {t}
                  /\ UNCHANGED <<normal,pending,work,available>>
Wake == /\ ~available /\ available' = TRUE
        /\ UNCHANGED <<normal,pending,queue,work>>
RunCleanup == /\ available /\ Execution > 0
              /\ \E t \in queue :
                    /\ work' = [work EXCEPT ![t] = @ - 1]
                    /\ pending' = IF work[t] = 1 THEN pending \ {t} ELSE pending
                    /\ queue' = IF work[t] = 1 THEN queue \ {t} ELSE queue
              /\ UNCHANGED <<normal,available>>
Next == Cancel \/ EnqueueCleanup \/ Wake \/ RunCleanup
Spec == Init /\ [][Next]_vars /\ WF_vars(Wake)
        /\ WF_vars(EnqueueCleanup) /\ WF_vars(RunCleanup)
Isolated == /\ normal = 2 /\ Cardinality(queue) <= Slots /\ queue \subseteq pending
            /\ \A t \in pending : work[t] \in 1..2
Drain == \A t \in Tasks : CleanupPending(t) ~> CleanupDone(t)
================================================
