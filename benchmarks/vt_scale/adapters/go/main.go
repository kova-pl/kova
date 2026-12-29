// verify_cmd: go test benchmarks/vt_scale/adapters/go/main.go && python3 -B benchmarks/vt_scale/tests/test_vt_scale.py && git diff --check
// Go goroutines. The harness sets GOMAXPROCS to the worker budget.
package main

import (
	"bufio"
	"fmt"
	"io"
	"net"
	"os"
	"strconv"
	"sync"
	"time"
)

func number(name string) int {
	n, err := strconv.Atoi(os.Getenv(name))
	if err != nil || n < 1 {
		panic(name)
	}
	return n
}

func spawn(n int, live bool) {
	var jobs, ready sync.WaitGroup
	gate := make(chan struct{})
	out := make(chan int64, n)
	jobs.Add(n)
	if live {
		ready.Add(n)
	}
	start := time.Now()
	for i := 1; i <= n; i++ {
		go func(id int64) {
			defer jobs.Done()
			if live {
				ready.Done()
				<-gate
			}
			out <- id
		}(int64(i))
	}
	var release time.Time
	if live {
		ready.Wait()
		release = time.Now()
		close(gate)
	}
	jobs.Wait()
	end := time.Now()
	var teardown, sum int64
	if live {
		teardown = end.Sub(release).Nanoseconds()
	}
	close(out)
	completed := len(out)
	for id := range out {
		sum += id
	}
	fmt.Println("result", end.Sub(start).Nanoseconds(), completed, sum, teardown)
}

func ping(n int) {
	request, reply := make(chan int64, 1), make(chan int64, 1)
	go func() {
		for x := range request {
			reply <- x
		}
	}()
	defer close(request)
	samples := make([]int64, n)
	var sum int64
	start := time.Now()
	for i := range samples {
		before := time.Now()
		request <- int64(i + 1)
		value := <-reply
		samples[i] = time.Since(before).Nanoseconds()
		if value != int64(i+1) {
			panic("wrong reply")
		}
		sum += value
	}
	elapsed := time.Since(start)
	w := bufio.NewWriter(os.Stdout)
	fmt.Fprintln(w, "result", elapsed.Nanoseconds(), len(samples), sum)
	for _, t := range samples {
		fmt.Fprintln(w, t)
	}
	if err := w.Flush(); err != nil {
		panic(err)
	}
}

func echo(n, requests int) {
	ln, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		panic(err)
	}
	defer ln.Close()
	fmt.Println("ready", ln.Addr().(*net.TCPAddr).Port)
	var jobs, ready sync.WaitGroup
	jobs.Add(n)
	ready.Add(n)
	gate := make(chan struct{})
	for i := 0; i < n; i++ {
		stream, err := ln.Accept()
		if err != nil {
			panic(err)
		}
		go func(conn net.Conn) {
			defer jobs.Done()
			defer conn.Close()
			var frame [36]byte
			for turn := 0; turn <= requests; turn++ {
				if _, err := io.ReadFull(conn, frame[:]); err != nil {
					panic(err)
				}
				if string(frame[:4]) != "\x00\x00\x00\x20" {
					panic("bad length")
				}
				if _, err := conn.Write(frame[:]); err != nil {
					panic(err)
				}
				if turn == 0 {
					ready.Done()
					<-gate
				}
			}
		}(stream)
	}
	ready.Wait()
	close(gate)
	jobs.Wait()
}

func main() {
	n := number("VT_N")
	switch os.Getenv("VT_CASE") {
	case "S1":
		spawn(n, false)
	case "S2":
		spawn(n, true)
	case "L1":
		ping(n)
	case "I1":
		echo(n, number("VT_REQUESTS"))
	default:
		panic("unknown workload")
	}
}
