; Finite remaining work across waiting and queued tasks.
(set-logic QF_LIA)
(declare-const slots Int)
(declare-const execution Int)
(declare-const q Int)
(declare-const waiting Int)
(declare-const work Int)
(define-fun inv ((n Int) (w Int) (r Int)) Bool
 (and (<= 0 n slots) (<= 0 w) (<= (+ n w) r) (<= 0 execution)))
(assert (inv q waiting work))

(echo "enqueue")
(push)
(assert (and (> waiting 0) (< q slots) (not (inv (+ q 1) (- waiting 1) work))))
(check-sat)
(pop)

(echo "finite-step")
(push)
(assert (and (> execution 0) (> q 0) (> work (+ q waiting)) (not (inv q waiting (- work 1)))))
(check-sat)
(pop)

(echo "completion")
(push)
(assert (and (> execution 0) (> q 0) (not (inv (- q 1) waiting (- work 1)))))
(check-sat)
(pop)

(echo "rank")
(push)
(assert (and (> q 0) (not (and (<= 0 (- work 1)) (< (- work 1) work)))))
(check-sat)
(pop)
