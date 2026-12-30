---------------- MODULE Policy ----------------
EXTENDS Naturals, Sequences, FiniteSets
Tasks == 1..3
Workers == 1..2
VARIABLES ready, owner, runnable, proposal, rejected
vars == <<ready,owner,runnable,proposal,rejected>>
Queued == {ready[i] : i \in DOMAIN ready}
Running == {t \in Tasks : owner[t] # 0}
Affinity(t,w) == t # 1 \/ w = 1
Isolation(t,w) == t # 3 \/ w = 2
Init == /\ ready = <<1,2,3>> /\ owner = [t \in Tasks |-> 0]
        /\ runnable = Tasks /\ proposal = <<0,0>> /\ rejected = FALSE
\* Proposals can be delayed across park, wake and yield, or out of range.
Observe == /\ proposal' \in (0..4) \X (0..3)
           /\ UNCHANGED <<ready,owner,runnable,rejected>>
Valid(t,w) == /\ t \in Queued /\ t \in runnable /\ w \in Workers
              /\ Affinity(t,w) /\ Isolation(t,w)
              /\ \A u \in Tasks : owner[u] # w
Migrate == LET t == proposal[1] w == proposal[2] IN
    /\ UNCHANGED <<proposal,runnable>>
    /\ rejected' = ~Valid(t,w)
    /\ IF Valid(t,w)
       THEN /\ ready' = SelectSeq(ready, LAMBDA x : x # t)
            /\ owner' = [owner EXCEPT ![t] = w]
       ELSE UNCHANGED <<owner,ready>>
Park(t) == /\ t \in Running /\ owner' = [owner EXCEPT ![t] = 0]
           /\ runnable' = runnable \ {t} /\ UNCHANGED <<ready,proposal,rejected>>
Wake(t) == /\ runnable' = runnable \cup {t}
           /\ ready' = IF t \in runnable THEN ready ELSE Append(ready,t)
           /\ UNCHANGED <<owner,proposal,rejected>>
Yield(t) == /\ t \in Running /\ ready' = Append(ready,t)
            /\ owner' = [owner EXCEPT ![t] = 0]
            /\ UNCHANGED <<runnable,proposal,rejected>>
Next == Observe \/ Migrate \/ (\E t \in Tasks : Park(t) \/ Wake(t) \/ Yield(t))
Spec == Init /\ [][Next]_vars
Integrity == /\ Len(ready) = Cardinality(Queued) /\ Queued \cap Running = {}
             /\ Queued \cup Running = runnable /\ runnable \subseteq Tasks
             /\ Len(ready) + Cardinality(Running) <= 3 /\ Cardinality(Running) <= 2
             /\ \A t \in Running :
                   /\ owner[t] \in Workers /\ Affinity(t,owner[t]) /\ Isolation(t,owner[t])
                   /\ \A u \in Running : owner[u] = owner[t] => t = u
================================================
