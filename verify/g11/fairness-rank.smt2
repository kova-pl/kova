; Arbitrary bounded bypass budget b, positive point interval d+1.
; Rank to next service of a continuously eligible task.
(set-logic QF_NIA)
(declare-const b Int)
(declare-const d Int)
(declare-const remaining Int)
(declare-const ticks Int)
(assert (and (<= 0 remaining b) (<= 0 ticks d)))
(define-fun rank ((n Int) (t Int)) Int (+ (* n (+ d 1)) t))

(echo "nonnegative")
(push)
(assert (< (rank remaining ticks) 0))
(check-sat)
(pop)

(echo "progress-point")
(push)
(assert (and (> ticks 0) (>= (rank remaining (- ticks 1)) (rank remaining ticks))))
(check-sat)
(pop)

(echo "interference")
(push)
(assert (and (= ticks 0) (> remaining 0) (>= (rank (- remaining 1) d) (rank remaining ticks))))
(check-sat)
(pop)

(echo "forced-turn")
(push)
(assert (and (= (rank remaining ticks) 0) (or (> remaining 0) (> ticks 0))))
(check-sat)
(pop)
