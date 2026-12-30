---------------- MODULE Points ----------------
EXTENDS Naturals
VARIABLES effect, mask, frame, context, executed
vars == <<effect, mask, frame, context, executed>>
Kinds == {"Poll","Yield","Migrate","Cancel"}
Effects == {"Known","Drop","Extern","Unknown"}
Frames == {"Owned","Borrow","Lock","Pinned"}
Contexts == {"Due","Cancelled","Cleanup","Parked"}
Init == /\ effect \in Effects /\ mask \in SUBSET Kinds
        /\ frame \in Frames /\ context \in Contexts /\ executed = "None"
Observe == executed' = "None" /\ UNCHANGED <<effect,mask,frame,context>>
Cap(k) == effect = "Known" /\ k \in mask
MVS_OK(k) == frame \notin {"Lock","Borrow"} /\ (k # "Migrate" \/ frame # "Pinned")
Guard_OK(k) == IF k = "Cancel" THEN context = "Cancelled" ELSE context = "Due"
ExecutePoint(k) ==
    /\ effect = "Known" /\ k \in mask /\ frame \in {"Owned","Pinned"}
    /\ IF k = "Migrate" THEN frame = "Owned" ELSE TRUE
    /\ IF k = "Cancel" THEN context = "Cancelled" ELSE context = "Due"
    /\ executed' = k /\ UNCHANGED <<effect,mask,frame,context>>
Poll == ExecutePoint("Poll")
Yield == ExecutePoint("Yield")
Migrate == ExecutePoint("Migrate")
Cancel == ExecutePoint("Cancel")
Next == Observe \/ Poll \/ Yield \/ Migrate \/ Cancel
Spec == Init /\ [][Next]_vars
\* Inputs are frozen for each task sample. Observe resets the witness.
PointSafety == \A k \in Kinds : executed = k => Cap(k) /\ MVS_OK(k) /\ Guard_OK(k)
================================================
