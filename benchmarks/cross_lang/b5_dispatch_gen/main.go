package main

import (
	"fmt"
	"os"
	"time"
)

const iterations = 5_000_000

type stepper interface {
	step(value, index uint64) uint64
}
type low struct{}
type high struct{}

func advance(value, index, salt uint64) uint64 {
	return ((value^(value>>7))*33 + index + salt) & 0x7fffffff
}
func (low) step(value, index uint64) uint64  { return advance(value, index, 19) }
func (high) step(value, index uint64) uint64 { return advance(value, index, 43) }

//go:noinline
func dynamic(engine stepper, seed uint64) uint64 {
	acc := seed
	for i := range uint64(iterations) {
		acc = engine.step(acc, i)
	}
	return acc
}

func direct(seed uint64) uint64 {
	acc := seed
	if seed%2 == 0 {
		engine := low{}
		for i := range uint64(iterations) {
			acc = engine.step(acc, i)
		}
	} else {
		engine := high{}
		for i := range uint64(iterations) {
			acc = engine.step(acc, i)
		}
	}
	return acc
}

func indices(yield func(uint64) bool) {
	for i := range uint64(iterations) {
		if !yield(i) {
			return
		}
	}
}

func generated(seed, salt uint64) uint64 {
	acc := seed
	for i := range indices {
		acc = advance(acc, i, salt)
	}
	return acc
}

func plain(seed, salt uint64) uint64 {
	acc := seed
	for i := range uint64(iterations) {
		acc = advance(acc, i, salt)
	}
	return acc
}

func main() {
	var input [1]byte
	if n, err := os.Stdin.Read(input[:]); n != 1 || err != nil {
		panic("missing dispatch seed")
	}
	seed := uint64(input[0])
	var engine stepper = low{}
	salt := uint64(19)
	if seed%2 != 0 {
		engine, salt = high{}, 43
	}

	cases := [...]struct {
		name string
		run  func() uint64
	}{
		{"dynamic", func() uint64 { return dynamic(engine, seed) }},
		{"direct", func() uint64 { return direct(seed) }},
		{"generator", func() uint64 { return generated(seed, salt) }},
		{"plain", func() uint64 { return plain(seed, salt) }},
	}
	var checksum uint64
	for i, item := range cases {
		start := time.Now()
		value := item.run()
		ns := time.Since(start).Nanoseconds()
		if i == 0 {
			checksum = value
		}
		if value != checksum {
			panic("dispatch checksum mismatch")
		}
		fmt.Printf("%s %d %d\n", item.name, ns, value)
	}
}
