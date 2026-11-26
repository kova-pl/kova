#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <time.h>

static const uint32_t SHA_K[64] = {
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
};

typedef struct { uint32_t word[8]; } Digest;
static const Digest IV = {{0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
                          0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19}};

static uint32_t rotr(uint32_t x, unsigned n) {
    return (x >> n) | (x << (32 - n));
}

static Digest sha256(Digest input) {
    uint32_t w[16] = {input.word[0], input.word[1], input.word[2], input.word[3],
                      input.word[4], input.word[5], input.word[6], input.word[7],
                      0x80000000, 0, 0, 0, 0, 0, 0, 256};
    uint32_t a = IV.word[0], b = IV.word[1], c = IV.word[2], d = IV.word[3];
    uint32_t e = IV.word[4], f = IV.word[5], g = IV.word[6], h = IV.word[7];
    for (int i = 0; i < 64; ++i) {
        const int slot = i % 16;
        if (i >= 16) {
            uint32_t x = w[(slot + 1) % 16], y = w[(slot + 14) % 16];
            uint32_t s0 = rotr(x, 7) ^ rotr(x, 18) ^ (x >> 3);
            uint32_t s1 = rotr(y, 17) ^ rotr(y, 19) ^ (y >> 10);
            w[slot] += s0 + w[(slot + 9) % 16] + s1;
        }
        uint32_t s1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
        uint32_t choose = (e & f) ^ (~e & g);
        uint32_t t1 = h + s1 + choose + SHA_K[i] + w[slot];
        uint32_t s0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
        uint32_t majority = (a & b) ^ (a & c) ^ (b & c);
        uint32_t t2 = s0 + majority;
        h = g; g = f; f = e; e = d + t1;
        d = c; c = b; b = a; a = t1 + t2;
    }
    return (Digest){{IV.word[0] + a, IV.word[1] + b, IV.word[2] + c, IV.word[3] + d,
                     IV.word[4] + e, IV.word[5] + f, IV.word[6] + g, IV.word[7] + h}};
}

static void mix(uint32_t v[16], int ai, int bi, int ci, int di, uint32_t x, uint32_t y) {
    uint32_t a = v[ai], b = v[bi], c = v[ci], d = v[di];
    a += b + x;
    d = rotr(d ^ a, 16);
    c += d;
    b = rotr(b ^ c, 12);
    a += b + y;
    d = rotr(d ^ a, 8);
    c += d;
    b = rotr(b ^ c, 7);
    v[ai] = a; v[bi] = b; v[ci] = c; v[di] = d;
}

static Digest blake3(Digest input) {
    const int permutation[16] = {2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8};
    const int lanes[8][4] = {{0,4,8,12}, {1,5,9,13}, {2,6,10,14}, {3,7,11,15},
                             {0,5,10,15}, {1,6,11,12}, {2,7,8,13}, {3,4,9,14}};
    uint32_t v[16] = {IV.word[0], IV.word[1], IV.word[2], IV.word[3],
                      IV.word[4], IV.word[5], IV.word[6], IV.word[7],
                      IV.word[0], IV.word[1], IV.word[2], IV.word[3], 0, 0, 32, 11};
    uint32_t m[16] = {input.word[0], input.word[1], input.word[2], input.word[3],
                      input.word[4], input.word[5], input.word[6], input.word[7]};
    for (int round = 0; round < 7; ++round) {
        for (int i = 0; i < 8; ++i) {
            mix(v, lanes[i][0], lanes[i][1], lanes[i][2], lanes[i][3], m[2*i], m[2*i+1]);
        }
        if (round < 6) {
            uint32_t previous[16];
            for (int i = 0; i < 16; ++i) previous[i] = m[i];
            for (int i = 0; i < 16; ++i) m[i] = previous[permutation[i]];
        }
    }
    Digest digest;
    for (int i = 0; i < 8; ++i) digest.word[i] = v[i] ^ v[i+8];
    return digest;
}

static uint32_t reverse_bytes(uint32_t x) {
    return ((x & 255) << 24) | ((x & 65280) << 8) | ((x >> 8) & 65280) | (x >> 24);
}

typedef struct { int symbols[6], first[6], second[6], accept; } Nfa;
static const Nfa NESTED = {{'a',0,0,'b',-1,-1}, {1,0,0,4,0,0}, {0,2,3,0,0,0}, 4};
static const Nfa ALTERNATIVE = {{0,'a','b','a','c',-1}, {1,2,4,4,5,0}, {3,0,0,0,0,0}, 5};

static unsigned closure(Nfa nfa, unsigned states) {
    unsigned previous = 0;
    while (previous != states) {
        previous = states;
        for (int s = 0; s < 6; ++s) {
            if ((previous & (1u << s)) && nfa.symbols[s] == 0) {
                states |= (1u << nfa.first[s]) | (1u << nfa.second[s]);
            }
        }
    }
    return states;
}

static bool regex_match(Nfa nfa, int sample, bool alternate) {
    const int length = alternate ? 2 + sample % 2 : 128 + sample % 64;
    unsigned states = closure(nfa, 1);
    for (int pos = 0; pos < length; ++pos) {
        int ch = 'a';
        if (pos == length - 1) ch = sample % 5 == 0 ? 'x' : (alternate ? 'c' : 'b');
        else if (alternate && pos == 1) ch = 'b';
        unsigned next = 0;
        for (int s = 0; s < 6; ++s) {
            if ((states & (1u << s)) && nfa.symbols[s] == ch) next |= 1u << nfa.first[s];
        }
        states = closure(nfa, next);
    }
    return (states & (1u << nfa.accept)) != 0;
}

static void print_digest(Digest digest, bool little_endian) {
    for (int i = 0; i < 8; ++i) {
        printf("%08x", little_endian ? reverse_bytes(digest.word[i]) : digest.word[i]);
    }
}

static int run_cpu(void) {
    int seed = getchar();
    if (seed == EOF) return 1;
    uint64_t start = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    Digest sha = {{((uint32_t)seed << 24) | 0x00313233, 0x34353637, 0x38396162, 0x63646566,
                   0x30313233, 0x34353637, 0x38396162, 0x63646566}};
    Digest blake;
    for (int i = 0; i < 8; ++i) blake.word[i] = reverse_bytes(sha.word[i]);
    for (int i = 0; i < 2000; ++i) {
        sha = sha256(sha);
        blake = blake3(blake);
    }
    int checksum = 0;
    for (int i = 0; i < 5000; ++i) {
        bool alternate = i % 2 != 0;
        if (regex_match(alternate ? ALTERNATIVE : NESTED, i + seed, alternate)) checksum += i + 1;
    }
    printf("cpu %llu ", clock_gettime_nsec_np(CLOCK_UPTIME_RAW) - start);
    print_digest(sha, false);
    putchar(' ');
    print_digest(blake, true);
    printf(" %d\n", checksum);
    return 0;
}
