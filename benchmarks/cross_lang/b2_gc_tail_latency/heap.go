package main

import (
	"bufio"
	"fmt"
	"os"
	"runtime"
	"strings"
	"time"
	"unsafe"
)

type node struct {
	next    *node
	id      int64
	payload [126]int64
}

func runHeap() {
	if unsafe.Sizeof(node{}) != 1024 {
		panic("unexpected node layout")
	}
	var head *node
	var payload [126]int64
	for i := range payload {
		payload[i] = int64(i + 1)
	}
	for i := range 262144 {
		head = &node{head, int64(i), payload}
	}
	var fixtures [32]string
	sku := "sku-" + strings.Repeat("abcdefghijkl", 21)
	for i := range fixtures {
		fixtures[i] = orderFixture(100000+i, sku, 10+i%9, 10000+i)
	}
	latencies := make([]int64, 50000)
	var beforeGC, afterGC runtime.MemStats
	runtime.ReadMemStats(&beforeGC)
	var checksum int64
	start := time.Now()
	for request := range latencies {
		before := time.Now()
		var requestChecksum int64
		for line := range 32 {
			parsed, ok := parseOrder(fixtures[(request+line)%32])
			if !ok {
				panic("bad fixture")
			}
			body := formatOrder(parsed)
			var hash uint32
			for i := range len(body) {
				hash = hash*31 + uint32(body[i])
			}
			requestChecksum += int64(hash)
		}
		latencies[request] = time.Since(before).Nanoseconds()
		checksum += requestChecksum
	}
	elapsed := time.Since(start).Nanoseconds()
	runtime.ReadMemStats(&afterGC)
	var graphChecksum int64
	count := 0
	for n := head; n != nil; n = n.next {
		graphChecksum += n.id + n.payload[n.id%126]
		count++
	}
	if count != 262144 {
		panic("incomplete graph")
	}
	out := bufio.NewWriter(os.Stdout)
	fmt.Fprintf(out, "heap %d %d %d %d\n", elapsed, graphChecksum, checksum, afterGC.NumGC-beforeGC.NumGC)
	for _, latency := range latencies {
		fmt.Fprintln(out, latency)
	}
	if err := out.Flush(); err != nil {
		panic(err)
	}
}
