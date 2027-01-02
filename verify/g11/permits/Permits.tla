---------------- MODULE Permits ----------------
EXTENDS Naturals, FiniteSets
CONSTANTS H,R,P
Tasks == {1,2}
Tickets == (1..2) \X Tasks
VARIABLES generation, target, reserved, leases, spent, outstanding
vars == <<generation,target,reserved,leases,spent,outstanding>>
Live == reserved \cup leases
Retired == {x \in Live : x[1] < generation}
Init == /\ generation = 1 /\ target = H /\ outstanding = 0
        /\ reserved = {} /\ leases = {} /\ spent = {}
Adjust == /\ target' \in 0..H
          /\ UNCHANGED <<generation,reserved,leases,spent,outstanding>>
Reserve(x) == /\ x[1] = generation /\ x \notin (Live \cup spent)
              /\ outstanding < target /\ outstanding' = outstanding + 1
              /\ reserved' = reserved \cup {x}
              /\ UNCHANGED <<generation,target,leases,spent>>
Transfer(x) == /\ x \in reserved /\ x[1] = generation
               /\ reserved' = reserved \ {x} /\ leases' = leases \cup {x}
               /\ UNCHANGED <<generation,target,spent,outstanding>>
FailSpawn(x) == /\ x \in reserved /\ reserved' = reserved \ {x}
                /\ spent' = spent \cup {x} /\ outstanding' = outstanding - 1
                /\ UNCHANGED <<generation,target,leases>>
Release(x) == /\ x \in (leases \cup spent)
              /\ leases' = leases \ {x} /\ spent' = spent \cup {x}
              /\ outstanding' = IF x \in leases THEN outstanding - 1 ELSE outstanding
              /\ UNCHANGED <<generation,target,reserved>>
RetireGeneration == /\ generation = 1 /\ generation' = 2
                    /\ UNCHANGED <<target,reserved,leases,spent,outstanding>>
Next == Adjust \/ RetireGeneration \/
        (\E x \in Tickets : Reserve(x) \/ Transfer(x) \/ FailSpawn(x) \/ Release(x))
Spec == Init /\ [][Next]_vars
Conservation == /\ target \in 0..H /\ outstanding \in 0..H /\ H + R <= P
                /\ outstanding = Cardinality(Live \ Retired) + Cardinality(Retired)
                /\ reserved \cap leases = {} /\ Live \cap spent = {}
                /\ \A x \in (Live \cup spent) : x \in Tickets /\ x[1] <= generation
================================================
