package main

import (
	"errors"
	"fmt"
	"os"
	"strconv"
	"time"
)

var errExpected = errors.New("expected")

//go:noinline
func leaf(index int64, fail bool) (int64, error) {
	if fail {
		return 0, errExpected
	}
	return index*3 + 7, nil
}

//go:noinline
func middle(index int64, fail bool) (int64, error) {
	value, err := leaf(index, fail)
	if err != nil {
		return 0, err
	}
	return value, nil
}

//go:noinline
func root(index int64, fail bool) (int64, error) {
	value, err := middle(index, fail)
	if err != nil {
		return 0, err
	}
	return value, nil
}

func number(name string) int64 {
	value, err := strconv.ParseInt(os.Getenv(name), 10, 64)
	if err != nil {
		fmt.Fprintf(os.Stderr, "invalid or missing %s\n", name)
		os.Exit(2)
	}
	return value
}

func main() {
	calls := number("BENCH_ERR_CALLS")
	rate := number("BENCH_ERR_RATE")
	if calls < 0 || rate < 0 || rate > 100 {
		os.Exit(2)
	}

	var ok, errorsSeen, checksum int64
	start := time.Now()
	for index := int64(0); index < calls; index++ {
		fail := index%100 < rate
		value, err := root(index, fail)
		if err != nil {
			errorsSeen++
			checksum++
			continue
		}
		ok++
		checksum += value
	}
	elapsed := time.Since(start).Nanoseconds()
	fmt.Printf("calls=%d rate=%d ok=%d err=%d checksum=%d elapsed_ns=%d\n",
		calls, rate, ok, errorsSeen, checksum, elapsed)
}
