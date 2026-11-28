package main

import (
	"fmt"
	"os"
	"sync"
	"time"
)

func batch(count int) int64 {
	ready, release := make(chan struct{}, count), make(chan struct{})
	results := make(chan int64, count)
	var tasks sync.WaitGroup
	for index := range count {
		tasks.Go(func() {
			i := int64(index)
			value := (i*i*17 + i*31 + 7) % 1000003
			ready <- struct{}{}
			<-release
			results <- value
		})
	}
	for range count {
		<-ready
	}
	close(release)
	tasks.Wait()
	close(results)

	var sum int64
	for value := range results {
		sum += value
	}
	return sum
}

func main() {
	var count int
	var expected int64
	switch os.Getenv("B8_TASKS") {
	case "1000":
		count, expected = 1000, 454645343
	case "10000":
		count, expected = 10000, 4966622851
	default:
		panic("B8_TASKS must be 1000 or 10000")
	}
	start := time.Now()
	sum := batch(count)
	elapsed := time.Since(start)
	if sum != expected {
		panic(fmt.Sprintf("unexpected sum %d (expected %d)", sum, expected))
	}
	fmt.Printf("spawn %d %d %d\n", elapsed.Nanoseconds(), count, sum)
}
