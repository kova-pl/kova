---------------- MODULE Points ----------------
EXTENDS Naturals
VARIABLES effect, mask, borrows, locks, pins, running, cleanup_active, fuel, requested, executed
inputs == <<effect,mask,borrows,locks,pins,running,cleanup_active,fuel,requested>>
vars == <<inputs,executed>>
Kinds == {"Poll","Yield","Migrate","Cancel"}
Effects == {"Known","Drop","Extern","Unknown"}
\* Counts distinguish zero from positive. Fuel zero represents all due values.
Init == /\ effect \in Effects /\ mask \in SUBSET Kinds
        /\ borrows \in 0..1 /\ locks \in 0..1 /\ pins \in 0..1
        /\ running \in BOOLEAN /\ cleanup_active \in BOOLEAN
        /\ fuel \in 0..1 /\ requested \in BOOLEAN /\ executed = "None"
Observe == executed' = "None" /\ UNCHANGED inputs
Compiler == IF effect = "Known" THEN mask ELSE {}
Runtime == IF ~running \/ borrows + locks > 0 THEN {} ELSE
    (IF cleanup_active THEN {"Poll"} ELSE Kinds)
    \cap (IF fuel > 0 THEN {"Migrate","Cancel"} ELSE Kinds)
    \cap (IF pins > 0 THEN Kinds \ {"Migrate"} ELSE Kinds)
    \cap (IF requested THEN Kinds ELSE Kinds \ {"Cancel"})
ExecutePoint(k) == /\ k \in (Compiler \cap Runtime)
                   /\ executed' = k /\ UNCHANGED inputs
Poll == ExecutePoint("Poll")
Yield == ExecutePoint("Yield")
Migrate == ExecutePoint("Migrate")
Cancel == ExecutePoint("Cancel")
Next == Observe \/ Poll \/ Yield \/ Migrate \/ Cancel
Spec == Init /\ [][Next]_vars
Cap(k) == effect = "Known" /\ k \in mask
MVS_OK(k) == borrows = 0 /\ locks = 0 /\ (k # "Migrate" \/ pins = 0)
Guard_OK(k) == /\ running /\ (k = "Poll" \/ ~cleanup_active)
               /\ (k \in {"Poll","Yield"} => fuel = 0)
               /\ (k = "Cancel" => requested)
PointSafety == \A k \in Kinds : executed = k => Cap(k) /\ MVS_OK(k) /\ Guard_OK(k)
================================================
