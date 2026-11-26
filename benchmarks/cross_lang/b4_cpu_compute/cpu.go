package main

import (
	"fmt"
	"os"
	"time"
)

var shaK = [64]uint32{
	0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
	0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
	0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
	0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
	0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
	0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
	0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
	0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
}

type digest [8]uint32

var iv = digest{0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
	0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19}

func rotr(x uint32, n uint) uint32 { return x>>n | x<<(32-n) }

func sha256(input digest) digest {
	w := [16]uint32{input[0], input[1], input[2], input[3], input[4], input[5], input[6], input[7],
		0x80000000, 0, 0, 0, 0, 0, 0, 256}
	a, b, c, d := iv[0], iv[1], iv[2], iv[3]
	e, f, g, h := iv[4], iv[5], iv[6], iv[7]
	for i := range 64 {
		slot := i % 16
		if i >= 16 {
			x, y := w[(slot+1)%16], w[(slot+14)%16]
			s0 := rotr(x, 7) ^ rotr(x, 18) ^ (x >> 3)
			s1 := rotr(y, 17) ^ rotr(y, 19) ^ (y >> 10)
			w[slot] += s0 + w[(slot+9)%16] + s1
		}
		s1 := rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)
		choose := (e & f) ^ (^e & g)
		t1 := h + s1 + choose + shaK[i] + w[slot]
		s0 := rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)
		majority := (a & b) ^ (a & c) ^ (b & c)
		t2 := s0 + majority
		h, g, f, e, d, c, b, a = g, f, e, d+t1, c, b, a, t1+t2
	}
	return digest{iv[0] + a, iv[1] + b, iv[2] + c, iv[3] + d, iv[4] + e, iv[5] + f, iv[6] + g, iv[7] + h}
}

func mix(v *[16]uint32, ai, bi, ci, di int, x, y uint32) {
	a, b, c, d := v[ai], v[bi], v[ci], v[di]
	a += b + x
	d = rotr(d^a, 16)
	c += d
	b = rotr(b^c, 12)
	a += b + y
	d = rotr(d^a, 8)
	c += d
	b = rotr(b^c, 7)
	v[ai], v[bi], v[ci], v[di] = a, b, c, d
}

func blake3(input digest) digest {
	permutation := [16]int{2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8}
	lanes := [8][4]int{{0, 4, 8, 12}, {1, 5, 9, 13}, {2, 6, 10, 14}, {3, 7, 11, 15},
		{0, 5, 10, 15}, {1, 6, 11, 12}, {2, 7, 8, 13}, {3, 4, 9, 14}}
	v := [16]uint32{iv[0], iv[1], iv[2], iv[3], iv[4], iv[5], iv[6], iv[7],
		iv[0], iv[1], iv[2], iv[3], 0, 0, 32, 11}
	m := [16]uint32{input[0], input[1], input[2], input[3], input[4], input[5], input[6], input[7]}
	for round := range 7 {
		for i, lane := range lanes {
			mix(&v, lane[0], lane[1], lane[2], lane[3], m[2*i], m[2*i+1])
		}
		if round < 6 {
			previous := m
			for i, slot := range permutation {
				m[i] = previous[slot]
			}
		}
	}
	var sum digest
	for i := range sum {
		sum[i] = v[i] ^ v[i+8]
	}
	return sum
}

func reverseBytes(x uint32) uint32 {
	return ((x & 255) << 24) | ((x & 65280) << 8) | ((x >> 8) & 65280) | (x >> 24)
}

type nfa struct {
	symbols, first, second [6]int
	accept                 int
}

var nested = nfa{[6]int{'a', 0, 0, 'b', -1, -1}, [6]int{1, 0, 0, 4, 0, 0}, [6]int{0, 2, 3, 0, 0, 0}, 4}
var alternative = nfa{[6]int{0, 'a', 'b', 'a', 'c', -1}, [6]int{1, 2, 4, 4, 5, 0}, [6]int{3, 0, 0, 0, 0, 0}, 5}

func closure(graph nfa, states uint) uint {
	for previous := uint(0); previous != states; {
		previous = states
		for s, symbol := range graph.symbols {
			if previous&(1<<s) != 0 && symbol == 0 {
				states |= (1 << graph.first[s]) | (1 << graph.second[s])
			}
		}
	}
	return states
}

func regexMatch(graph nfa, sample int, alternate bool) bool {
	length := 128 + sample%64
	if alternate {
		length = 2 + sample%2
	}
	states := closure(graph, 1)
	for pos := range length {
		ch := int('a')
		if pos == length-1 {
			ch = 'b'
			if alternate {
				ch = 'c'
			}
			if sample%5 == 0 {
				ch = 'x'
			}
		} else if alternate && pos == 1 {
			ch = 'b'
		}
		var next uint
		for s, symbol := range graph.symbols {
			if states&(1<<s) != 0 && symbol == ch {
				next |= 1 << graph.first[s]
			}
		}
		states = closure(graph, next)
	}
	return states&(1<<graph.accept) != 0
}

func printDigest(sum digest, littleEndian bool) {
	for _, word := range sum {
		if littleEndian {
			word = reverseBytes(word)
		}
		fmt.Printf("%08x", word)
	}
}

func runCPU() {
	var input [1]byte
	if n, err := os.Stdin.Read(input[:]); n != 1 || err != nil {
		panic("missing CPU seed")
	}
	seed := int(input[0])
	start := time.Now()
	sha := digest{uint32(seed)<<24 | 0x00313233, 0x34353637, 0x38396162, 0x63646566,
		0x30313233, 0x34353637, 0x38396162, 0x63646566}
	var blake digest
	for i := range blake {
		blake[i] = reverseBytes(sha[i])
	}
	for range 2000 {
		sha = sha256(sha)
		blake = blake3(blake)
	}
	checksum := 0
	for i := range 5000 {
		alternate := i%2 != 0
		graph := nested
		if alternate {
			graph = alternative
		}
		if regexMatch(graph, i+seed, alternate) {
			checksum += i + 1
		}
	}
	fmt.Printf("cpu %d ", time.Since(start).Nanoseconds())
	printDigest(sha, false)
	fmt.Print(" ")
	printDigest(blake, true)
	fmt.Printf(" %d\n", checksum)
}
