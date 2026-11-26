package main

import (
	"fmt"
	"runtime"
	"sync"
	"time"
)

type totals struct{ sum, squares int64 }

func main() {
	runtime.GOMAXPROCS(4)
	first, second := make(chan int64, 64), make(chan int64, 64)
	var workers sync.WaitGroup
	var results [2]totals
	start := time.Now()
	for worker := range 4 {
		workers.Go(func() {
			if worker < 2 {
				for task := worker * 5000; task < (worker+1)*5000; task++ {
					for item := 1; item <= 10; item++ {
						value := int64(task*10 + item)
						if value%2 == 0 {
							first <- value
						} else {
							second <- value
						}
					}
				}
				return
			}
			var total totals
			for range 50000 {
				var value int64
				select {
				case value = <-first:
				case value = <-second:
				}
				if value < 1 || value > 100000 {
					panic("bad channel value")
				}
				total.sum += value
				total.squares += value * value
			}
			results[worker-2] = total
		})
	}
	workers.Wait()
	elapsed := time.Since(start).Nanoseconds()
	sum, squares := results[0].sum+results[1].sum, results[0].squares+results[1].squares
	if sum != 5000050000 || squares != 333338333350000 {
		panic("fan-in checksum mismatch")
	}
	fmt.Printf("fan_in %d 100000 %d %d\n", elapsed, sum, squares)
}
