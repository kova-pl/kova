package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"runtime"
	"slices"
	"strconv"
	"time"
)

type item struct {
	SKU     string  `json:"sku"`
	Qty     int64   `json:"qty"`
	Keep    bool    `json:"keep"`
	Payload string  `json:"payload"`
	Zones   []int64 `json:"zones"`
}

type record struct {
	ID          int64    `json:"id"`
	Status      string   `json:"status"`
	Currency    string   `json:"currency"`
	Description string   `json:"description"`
	Active      bool     `json:"active"`
	Tags        []string `json:"tags"`
	Items       []item   `json:"items"`
}

func transform(r *record) int64 {
	if r.Status == "new" && r.Active {
		r.Status = "processed"
	} else {
		r.Status = "queued"
	}
	r.Description += " | validated"
	r.Active = !r.Active
	r.Tags = append(r.Tags, "audited")
	sum := r.ID
	kept := r.Items[:0]
	for _, row := range r.Items {
		if row.Keep {
			row.Qty += r.ID % 7
			row.Payload += " | checked"
			sum += row.Qty
			for _, zone := range row.Zones {
				sum += zone
			}
			kept = append(kept, row)
		}
	}
	clear(r.Items[len(kept):])
	r.Items = append(kept, item{"audit", 1, true, r.Description, []int64{}})
	return sum + 1
}

func jsonWork(path string, count int) {
	var before, after runtime.MemStats
	runtime.ReadMemStats(&before)
	start := time.Now()
	fixture, err := os.ReadFile(path)
	check(err)
	scanner := bufio.NewScanner(bytes.NewReader(fixture))
	var hash uint64 = 14695981039346656037
	var sum int64
	records := 0
	for scanner.Scan() {
		var r record
		check(json.Unmarshal(scanner.Bytes(), &r))
		sum += transform(&r)
		encoded, err := json.Marshal(r)
		check(err)
		for _, b := range encoded {
			hash = (hash ^ uint64(b)) * 1099511628211
		}
		hash = (hash ^ 10) * 1099511628211
		records++
	}
	check(scanner.Err())
	if records != count {
		panic("wrong fixture record count")
	}
	elapsed := time.Since(start).Nanoseconds()
	runtime.ReadMemStats(&after)
	fmt.Printf("json %d %d %d %d\n", hash, sum, elapsed, after.Mallocs-before.Mallocs)
}

func sample(values []int64, payload []string, index int) int64 {
	s := payload[index%256]
	return values[index] + int64(len(s)) + int64(s[len(s)-1])
}

var forkSnapshotSink []int64

//go:noinline
func keepForkSnapshot(snapshot []int64) {
	forkSnapshotSink = snapshot
}

func cloneForkValues(values []int64) []int64 {
	return slices.Clone(values)
}

//go:noinline
func forkWrite(values []int64, payload []string, index int, delta int64) int64 {
	snapshot := cloneForkValues(values)
	snapshot[index] += delta
	keepForkSnapshot(snapshot)
	return sample(snapshot, payload, index) + snapshot[(index+1)%1024]
}

func validateForkSnapshot(values []int64) {
	expected := slices.Clone(values)
	snapshot := cloneForkValues(values)
	const changed = 17
	const delta = int64(7)
	snapshot[changed] += delta
	keepForkSnapshot(snapshot)
	for i := range snapshot {
		want := expected[i]
		if i == changed {
			want += delta
		}
		if snapshot[i] != want {
			panic("fork snapshot did not copy every element")
		}
	}
	for i := range values {
		if values[i] != expected[i] {
			panic("fork changed the original")
		}
	}
}

func cowWork(phase string, count int) {
	if phase != "unique_inplace" && phase != "shared_read" && phase != "fork_write" {
		panic("unknown phase")
	}
	values := make([]int64, 1024)
	for i := range values {
		values[i] = int64(3*i + 1)
	}
	payload := make([]string, 256)
	for i := range payload {
		payload[i] = "slot-" + strconv.Itoa(i)
		if i%2 != 0 {
			payload[i] += "-retained warehouse payload for inventory reconciliation and carrier handoff"
		}
	}
	if phase == "fork_write" {
		validateForkSnapshot(values)
	}

	var before, after runtime.MemStats
	runtime.ReadMemStats(&before)
	start := time.Now()
	var sum int64
	for i := 0; i < count; i++ {
		index := (i*17 + 5) % 1024
		delta := int64(i%13 + 1)
		switch phase {
		case "unique_inplace":
			values[index] += delta
			sum += sample(values, payload, index)
		case "shared_read":
			for consumer := 0; consumer < 4; consumer++ {
				sum += sample(values, payload, (index+consumer*257)%1024)
			}
		case "fork_write":
			original := values[index]
			sum += forkWrite(values, payload, index, delta) + values[index]
			if values[index] != original {
				panic("fork changed the original")
			}
		}
	}
	elapsed := time.Since(start).Nanoseconds()
	runtime.ReadMemStats(&after)
	fmt.Printf("%s %d %d %d\n", phase, sum, elapsed, after.Mallocs-before.Mallocs)
}

func check(err error) {
	if err != nil {
		panic(err)
	}
}

func main() {
	if len(os.Args) < 3 {
		panic("expected phase and count")
	}
	count, err := strconv.Atoi(os.Args[2])
	check(err)
	if count <= 0 {
		panic("count must be positive")
	}
	if os.Args[1] == "json" {
		if len(os.Args) != 4 {
			panic("expected JSON fixture path")
		}
		jsonWork(os.Args[3], count)
	} else {
		cowWork(os.Args[1], count)
	}
}
