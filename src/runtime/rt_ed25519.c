#include "keel/runtime/rt_ed25519.h"

static void wipe(void* buffer, size_t len) {
    volatile uint8_t* bytes = buffer;
    for (size_t i = 0; i < len; ++i) bytes[i] = 0;
}

static bool bytes_equal(const uint8_t* a, const uint8_t* b, size_t len) {
    uint32_t difference = 0;
    for (size_t i = 0; i < len; ++i) difference |= a[i] ^ b[i];
    return difference == 0;
}

/* SHA-512, FIPS 180-4 §6.4. */
typedef struct {
    uint64_t state[8];
    uint64_t bits_high;
    uint64_t bits_low;
    uint8_t block[128];
    size_t used;
} Sha512;

static const uint64_t sha512_round[80] = {
    0x428a2f98d728ae22ULL, 0x7137449123ef65cdULL, 0xb5c0fbcfec4d3b2fULL, 0xe9b5dba58189dbbcULL,
    0x3956c25bf348b538ULL, 0x59f111f1b605d019ULL, 0x923f82a4af194f9bULL, 0xab1c5ed5da6d8118ULL,
    0xd807aa98a3030242ULL, 0x12835b0145706fbeULL, 0x243185be4ee4b28cULL, 0x550c7dc3d5ffb4e2ULL,
    0x72be5d74f27b896fULL, 0x80deb1fe3b1696b1ULL, 0x9bdc06a725c71235ULL, 0xc19bf174cf692694ULL,
    0xe49b69c19ef14ad2ULL, 0xefbe4786384f25e3ULL, 0x0fc19dc68b8cd5b5ULL, 0x240ca1cc77ac9c65ULL,
    0x2de92c6f592b0275ULL, 0x4a7484aa6ea6e483ULL, 0x5cb0a9dcbd41fbd4ULL, 0x76f988da831153b5ULL,
    0x983e5152ee66dfabULL, 0xa831c66d2db43210ULL, 0xb00327c898fb213fULL, 0xbf597fc7beef0ee4ULL,
    0xc6e00bf33da88fc2ULL, 0xd5a79147930aa725ULL, 0x06ca6351e003826fULL, 0x142929670a0e6e70ULL,
    0x27b70a8546d22ffcULL, 0x2e1b21385c26c926ULL, 0x4d2c6dfc5ac42aedULL, 0x53380d139d95b3dfULL,
    0x650a73548baf63deULL, 0x766a0abb3c77b2a8ULL, 0x81c2c92e47edaee6ULL, 0x92722c851482353bULL,
    0xa2bfe8a14cf10364ULL, 0xa81a664bbc423001ULL, 0xc24b8b70d0f89791ULL, 0xc76c51a30654be30ULL,
    0xd192e819d6ef5218ULL, 0xd69906245565a910ULL, 0xf40e35855771202aULL, 0x106aa07032bbd1b8ULL,
    0x19a4c116b8d2d0c8ULL, 0x1e376c085141ab53ULL, 0x2748774cdf8eeb99ULL, 0x34b0bcb5e19b48a8ULL,
    0x391c0cb3c5c95a63ULL, 0x4ed8aa4ae3418acbULL, 0x5b9cca4f7763e373ULL, 0x682e6ff3d6b2b8a3ULL,
    0x748f82ee5defb2fcULL, 0x78a5636f43172f60ULL, 0x84c87814a1f0ab72ULL, 0x8cc702081a6439ecULL,
    0x90befffa23631e28ULL, 0xa4506cebde82bde9ULL, 0xbef9a3f7b2c67915ULL, 0xc67178f2e372532bULL,
    0xca273eceea26619cULL, 0xd186b8c721c0c207ULL, 0xeada7dd6cde0eb1eULL, 0xf57d4f7fee6ed178ULL,
    0x06f067aa72176fbaULL, 0x0a637dc5a2c898a6ULL, 0x113f9804bef90daeULL, 0x1b710b35131c471bULL,
    0x28db77f523047d84ULL, 0x32caab7b40c72493ULL, 0x3c9ebe0a15c9bebcULL, 0x431d67c49c100d4cULL,
    0x4cc5d4becb3e42b6ULL, 0x597f299cfc657e2aULL, 0x5fcb6fab3ad6faecULL, 0x6c44198c4a475817ULL,
};

static uint64_t rotate_right(uint64_t value, unsigned bits) {
    return (value >> bits) | (value << (64 - bits));
}

static uint64_t load_be64(const uint8_t bytes[8]) {
    uint64_t value = 0;
    for (size_t i = 0; i < 8; ++i) value = (value << 8) | bytes[i];
    return value;
}

static void store_be64(uint8_t bytes[8], uint64_t value) {
    for (size_t i = 0; i < 8; ++i) bytes[i] = (uint8_t)(value >> (56 - 8 * i));
}

static void sha512_compress(Sha512* hash, const uint8_t block[128]) {
    uint64_t words[80];
    for (size_t i = 0; i < 16; ++i) words[i] = load_be64(block + 8 * i);
    for (size_t i = 16; i < 80; ++i) {
        uint64_t x = words[i - 15];
        uint64_t y = words[i - 2];
        uint64_t s0 = rotate_right(x, 1) ^ rotate_right(x, 8) ^ (x >> 7);
        uint64_t s1 = rotate_right(y, 19) ^ rotate_right(y, 61) ^ (y >> 6);
        words[i] = words[i - 16] + s0 + words[i - 7] + s1;
    }

    uint64_t a = hash->state[0], b = hash->state[1], c = hash->state[2], d = hash->state[3];
    uint64_t e = hash->state[4], f = hash->state[5], g = hash->state[6], h = hash->state[7];
    for (size_t i = 0; i < 80; ++i) {
        uint64_t sum0 = rotate_right(a, 28) ^ rotate_right(a, 34) ^ rotate_right(a, 39);
        uint64_t sum1 = rotate_right(e, 14) ^ rotate_right(e, 18) ^ rotate_right(e, 41);
        uint64_t choice = (e & f) ^ (~e & g);
        uint64_t majority = (a & b) ^ (a & c) ^ (b & c);
        uint64_t t1 = h + sum1 + choice + sha512_round[i] + words[i];
        uint64_t t2 = sum0 + majority;
        h = g;
        g = f;
        f = e;
        e = d + t1;
        d = c;
        c = b;
        b = a;
        a = t1 + t2;
    }
    hash->state[0] += a;
    hash->state[1] += b;
    hash->state[2] += c;
    hash->state[3] += d;
    hash->state[4] += e;
    hash->state[5] += f;
    hash->state[6] += g;
    hash->state[7] += h;
    wipe(words, sizeof words);
}

static void sha512_init(Sha512* hash) {
    static const uint64_t initial[8] = {
        0x6a09e667f3bcc908ULL, 0xbb67ae8584caa73bULL, 0x3c6ef372fe94f82bULL, 0xa54ff53a5f1d36f1ULL,
        0x510e527fade682d1ULL, 0x9b05688c2b3e6c1fULL, 0x1f83d9abfb41bd6bULL, 0x5be0cd19137e2179ULL,
    };
    for (size_t i = 0; i < 8; ++i) hash->state[i] = initial[i];
    hash->bits_high = 0;
    hash->bits_low = 0;
    hash->used = 0;
}

static void sha512_update(Sha512* hash, const uint8_t* input, size_t len) {
    uint64_t low = hash->bits_low + ((uint64_t)len << 3);
    hash->bits_high += ((uint64_t)len >> 61) + (low < hash->bits_low);
    hash->bits_low = low;

    while (len != 0) {
        if (hash->used == 0 && len >= sizeof hash->block) {
            sha512_compress(hash, input);
            input += sizeof hash->block;
            len -= sizeof hash->block;
            continue;
        }
        size_t take = sizeof hash->block - hash->used;
        if (take > len) take = len;
        for (size_t i = 0; i < take; ++i) hash->block[hash->used + i] = input[i];
        hash->used += take;
        input += take;
        len -= take;
        if (hash->used == sizeof hash->block) {
            sha512_compress(hash, hash->block);
            hash->used = 0;
        }
    }
}

static void sha512_finish(Sha512* hash, uint8_t digest[64]) {
    hash->block[hash->used++] = 0x80;
    if (hash->used > 112) {
        while (hash->used < sizeof hash->block) hash->block[hash->used++] = 0;
        sha512_compress(hash, hash->block);
        hash->used = 0;
    }
    while (hash->used < 112) hash->block[hash->used++] = 0;
    store_be64(hash->block + 112, hash->bits_high);
    store_be64(hash->block + 120, hash->bits_low);
    sha512_compress(hash, hash->block);
    for (size_t i = 0; i < 8; ++i) store_be64(digest + 8 * i, hash->state[i]);
    wipe(hash, sizeof *hash);
}

/* Field elements are canonical radix-2^16 limbs modulo p = 2^255 - 19.
 * The top limb has 15 bits. Products need only unsigned 64-bit arithmetic. */
typedef uint32_t Field[16];

static const Field field_zero = {0};
static const Field field_one = {1};
static const Field field_prime = {
    0xffed, 0xffff, 0xffff, 0xffff, 0xffff, 0xffff, 0xffff, 0xffff,
    0xffff, 0xffff, 0xffff, 0xffff, 0xffff, 0xffff, 0xffff, 0x7fff,
};

static void field_copy(Field out, const Field in) {
    for (size_t i = 0; i < 16; ++i) out[i] = in[i];
}

static uint32_t field_subtract_prime(Field out, const Field in) {
    uint32_t borrow = 0;
    for (size_t i = 0; i < 16; ++i) {
        uint32_t difference = in[i] - field_prime[i] - borrow;
        out[i] = difference & 0xffffu;
        borrow = difference >> 31;
    }
    return borrow;
}

static void field_reduce(Field out, uint64_t limbs[16]) {
    /* A folded product fits in 42 bits per limb. After one pass only limb
     * zero can exceed its radix. After the second it is at most 0xffff+19.
     * If that pass wrapped bit 255, all other limbs are zero. */
    for (size_t pass = 0; pass < 3; ++pass) {
        for (size_t i = 0; i < 15; ++i) {
            limbs[i + 1] += limbs[i] >> 16;
            limbs[i] &= 0xffffu;
        }
        limbs[0] += 19 * (limbs[15] >> 15);
        limbs[15] &= 0x7fffu;
    }
    for (size_t i = 0; i < 16; ++i) out[i] = (uint32_t)limbs[i];
    Field difference;
    volatile uint32_t keep_original = 0u - field_subtract_prime(difference, out);
    uint32_t mask = keep_original;
    for (size_t i = 0; i < 16; ++i) out[i] = (out[i] & mask) | (difference[i] & ~mask);
}

static void field_add(Field out, const Field a, const Field b) {
    uint64_t limbs[16];
    for (size_t i = 0; i < 16; ++i) limbs[i] = a[i] + b[i];
    field_reduce(out, limbs);
}

static void field_sub(Field out, const Field a, const Field b) {
    uint64_t limbs[16];
    for (size_t i = 0; i < 16; ++i) limbs[i] = a[i] + 2 * field_prime[i] - b[i];
    field_reduce(out, limbs);
}

static void field_mul(Field out, const Field a, const Field b) {
    uint64_t product[31];
    for (size_t i = 0; i < 31; ++i) product[i] = 0;
    for (size_t i = 0; i < 16; ++i) {
        for (size_t j = 0; j < 16; ++j) product[i + j] += (uint64_t)a[i] * b[j];
    }
    /* 2^256 = 38 mod p. */
    for (size_t i = 0; i < 15; ++i) product[i] += 38 * product[i + 16];
    field_reduce(out, product);
}

static bool field_equal(const Field a, const Field b) {
    uint32_t difference = 0;
    for (size_t i = 0; i < 16; ++i) difference |= a[i] ^ b[i];
    return difference == 0;
}

/* The caller supplies one of two fixed, public exponents. */
static void field_pow(Field out, const Field base, size_t bits, uint8_t low_byte) {
    Field value;
    field_copy(value, field_one);
    for (size_t i = bits; i-- > 0;) {
        field_mul(value, value, value);
        if (i >= 8 || ((low_byte >> i) & 1u)) field_mul(value, value, base);
    }
    field_copy(out, value);
}

typedef uint32_t Scalar[8];

static const Scalar scalar_order = {
    0x5cf5d3ed, 0x5812631a, 0xa2f79cd6, 0x14def9de, 0, 0, 0, 0x10000000,
};

static uint32_t load_le32(const uint8_t bytes[4]) {
    return (uint32_t)bytes[0] | ((uint32_t)bytes[1] << 8) |
           ((uint32_t)bytes[2] << 16) | ((uint32_t)bytes[3] << 24);
}

static void scalar_load(Scalar out, const uint8_t bytes[32]) {
    for (size_t i = 0; i < 8; ++i) out[i] = load_le32(bytes + 4 * i);
}

static void scalar_store(uint8_t bytes[32], const Scalar in) {
    for (size_t i = 0; i < 32; ++i) bytes[i] = (uint8_t)(in[i / 4] >> (8 * (i % 4)));
}

static uint32_t scalar_subtract_order(Scalar out, const Scalar in) {
    uint64_t borrow = 0;
    for (size_t i = 0; i < 8; ++i) {
        uint64_t difference = (uint64_t)in[i] - scalar_order[i] - borrow;
        out[i] = (uint32_t)difference;
        borrow = difference >> 63;
    }
    return (uint32_t)borrow;
}

/* Binary long division with a fixed schedule. Before the subtraction the
 * partial remainder is less than 2L, so it fits in eight limbs. */
static void scalar_reduce(Scalar out, const uint32_t wide[16]) {
    Scalar difference;
    for (size_t i = 0; i < 8; ++i) out[i] = 0;
    for (size_t i = 512; i-- > 0;) {
        uint32_t carry = (wide[i / 32] >> (i % 32)) & 1u;
        for (size_t j = 0; j < 8; ++j) {
            uint32_t next = out[j] >> 31;
            out[j] = (out[j] << 1) | carry;
            carry = next;
        }
        volatile uint32_t keep_original = 0u - scalar_subtract_order(difference, out);
        uint32_t mask = keep_original;
        for (size_t j = 0; j < 8; ++j) out[j] = (out[j] & mask) | (difference[j] & ~mask);
    }
    wipe(difference, sizeof difference);
}

static void scalar_finish_hash(Scalar out, Sha512* hash) {
    uint8_t digest[64];
    uint32_t wide[16];
    sha512_finish(hash, digest);
    for (size_t i = 0; i < 16; ++i) wide[i] = load_le32(digest + 4 * i);
    scalar_reduce(out, wide);
    wipe(digest, sizeof digest);
    wipe(wide, sizeof wide);
}

static void scalar_muladd(Scalar out, const Scalar a, const Scalar b, const Scalar addend) {
    uint32_t wide[16];
    for (size_t i = 0; i < 8; ++i) wide[i] = addend[i];
    for (size_t i = 0; i < 8; ++i) {
        uint64_t carry = 0;
        for (size_t j = 0; j < 8; ++j) {
            uint64_t word = (uint64_t)a[i] * b[j] + wide[i + j] + carry;
            wide[i + j] = (uint32_t)word;
            carry = word >> 32;
        }
        wide[i + 8] = (uint32_t)carry;
    }
    scalar_reduce(out, wide);
    wipe(wide, sizeof wide);
}

/* Extended Edwards coordinates satisfy x = X/Z, y = Y/Z and XY = ZT. */
typedef struct {
    Field x, y, z, t;
} Point;

static const Field curve_d = {
    0x78a3, 0x1359, 0x4dca, 0x75eb, 0xd8ab, 0x4141, 0x0a4d, 0x0070,
    0xe898, 0x7779, 0x4079, 0x8cc7, 0xfe73, 0x2b6f, 0x6cee, 0x5203,
};
static const Field curve_2d = {
    0xf159, 0x26b2, 0x9b94, 0xebd6, 0xb156, 0x8283, 0x149a, 0x00e0,
    0xd130, 0xeef3, 0x80f2, 0x198e, 0xfce7, 0x56df, 0xd9dc, 0x2406,
};
static const Field sqrt_minus_one = {
    0xa0b0, 0x4a0e, 0x1b27, 0xc4ee, 0xe478, 0xad2f, 0x1806, 0x2f43,
    0xd7a7, 0x3dfb, 0x0099, 0x2b4d, 0xdf0b, 0x4fc1, 0x2480, 0x2b83,
};
static const Point base_point = {
    {0xd51a, 0x8f25, 0x2d60, 0xc956, 0xa7b2, 0x9525, 0xc760, 0x692c,
     0xdc5c, 0xfdd6, 0xe231, 0xc0a4, 0x53fe, 0xcd6e, 0x36d3, 0x2169},
    {0x6658, 0x6666, 0x6666, 0x6666, 0x6666, 0x6666, 0x6666, 0x6666,
     0x6666, 0x6666, 0x6666, 0x6666, 0x6666, 0x6666, 0x6666, 0x6666},
    {1},
    {0xdda3, 0xa5b7, 0x8ab3, 0x6dde, 0x52f5, 0x7751, 0x9f80, 0x20f0,
     0xe37d, 0x64ab, 0x4e8e, 0x66ea, 0x7665, 0xd78b, 0x5f0f, 0x6787},
};

static void point_copy(Point* out, const Point* in) {
    field_copy(out->x, in->x);
    field_copy(out->y, in->y);
    field_copy(out->z, in->z);
    field_copy(out->t, in->t);
}

/* Complete addition formula from RFC 8032 §5.1.4, also valid for doubling. */
static void point_add(Point* out, const Point* p, const Point* q) {
    Field a, b, c, d, e, f, g, h, left, right;
    field_sub(left, p->y, p->x);
    field_sub(right, q->y, q->x);
    field_mul(a, left, right);
    field_add(left, p->y, p->x);
    field_add(right, q->y, q->x);
    field_mul(b, left, right);
    field_mul(c, p->t, q->t);
    field_mul(c, c, curve_2d);
    field_mul(d, p->z, q->z);
    field_add(d, d, d);
    field_sub(e, b, a);
    field_sub(f, d, c);
    field_add(g, d, c);
    field_add(h, b, a);
    field_mul(out->x, e, f);
    field_mul(out->y, g, h);
    field_mul(out->z, f, g);
    field_mul(out->t, e, h);
}

static void field_swap(Field a, Field b, uint32_t mask) {
    for (size_t i = 0; i < 16; ++i) {
        uint32_t difference = (a[i] ^ b[i]) & mask;
        a[i] ^= difference;
        b[i] ^= difference;
    }
}

static void point_swap(Point* a, Point* b, uint32_t bit) {
    /* Keep the compiler from rewriting the masked swap into a branch. */
    volatile uint32_t swap_mask = 0u - bit;
    uint32_t mask = swap_mask;
    field_swap(a->x, b->x, mask);
    field_swap(a->y, b->y, mask);
    field_swap(a->z, b->z, mask);
    field_swap(a->t, b->t, mask);
}

static void point_multiply(Point* out, const Point* p, const Scalar scalar) {
    Point next;
    point_copy(&next, p);
    field_copy(out->x, field_zero);
    field_copy(out->y, field_one);
    field_copy(out->z, field_one);
    field_copy(out->t, field_zero);
    /* The ladder maintains adjacent multiples for every processed prefix. */
    for (size_t i = 256; i-- > 0;) {
        uint32_t bit = (scalar[i / 32] >> (i % 32)) & 1u;
        point_swap(out, &next, bit);
        point_add(&next, out, &next);
        point_add(out, out, out);
        point_swap(out, &next, bit);
    }
    wipe(&next, sizeof next);
}

static void point_encode(uint8_t bytes[32], const Point* p) {
    Field inverse, x, y;
    field_pow(inverse, p->z, 255, 0xeb); /* p - 2 */
    field_mul(x, p->x, inverse);
    field_mul(y, p->y, inverse);
    for (size_t i = 0; i < 16; ++i) {
        bytes[2 * i] = (uint8_t)y[i];
        bytes[2 * i + 1] = (uint8_t)(y[i] >> 8);
    }
    bytes[31] |= (uint8_t)((x[0] & 1u) << 7);
}

/* Decoding and subgroup tests only process public data. */
static bool point_decode(Point* out, const uint8_t bytes[32]) {
    uint32_t sign = bytes[31] >> 7;
    for (size_t i = 0; i < 16; ++i)
        out->y[i] = (uint32_t)bytes[2 * i] | ((uint32_t)bytes[2 * i + 1] << 8);
    out->y[15] &= 0x7fffu;
    Field y_squared, u, v, x_squared, check;
    if (field_subtract_prime(check, out->y) == 0) return false;
    field_mul(y_squared, out->y, out->y);
    field_sub(u, y_squared, field_one);
    field_mul(v, curve_d, y_squared);
    field_add(v, v, field_one);

    field_pow(x_squared, v, 255, 0xeb);
    field_mul(x_squared, x_squared, u);
    field_pow(out->x, x_squared, 252, 0xfe); /* (p + 3) / 8 */
    field_mul(check, out->x, out->x);
    field_mul(check, check, v);
    if (!field_equal(check, u)) {
        field_mul(out->x, out->x, sqrt_minus_one);
        field_mul(check, out->x, out->x);
        field_mul(check, check, v);
        if (!field_equal(check, u)) return false;
    }
    if (sign != (out->x[0] & 1u)) {
        if (field_equal(out->x, field_zero)) return false;
        field_sub(out->x, field_zero, out->x);
    }
    field_copy(out->z, field_one);
    field_mul(out->t, out->x, out->y);
    return true;
}

static bool point_is_identity(const Point* p) {
    return field_equal(p->x, field_zero) && field_equal(p->y, p->z);
}

static bool point_is_prime_order(const Point* p) {
    if (point_is_identity(p)) return false;
    Point multiple;
    point_multiply(&multiple, p, scalar_order);
    return point_is_identity(&multiple);
}

static void expand_seed(Scalar secret, uint8_t expanded[64], const uint8_t seed[32]) {
    Sha512 hash;
    sha512_init(&hash);
    sha512_update(&hash, seed, 32);
    sha512_finish(&hash, expanded);
    expanded[0] &= 248;
    expanded[31] &= 63;
    expanded[31] |= 64;
    scalar_load(secret, expanded);
}

static void encode_base_multiple(uint8_t bytes[32], const Scalar scalar) {
    Point p;
    point_multiply(&p, &base_point, scalar);
    point_encode(bytes, &p);
    wipe(&p, sizeof p);
}

static void hash_challenge(Scalar challenge, const uint8_t r[32], const uint8_t public_key[32],
                           const uint8_t* first, size_t first_len,
                           const uint8_t* second, size_t second_len) {
    Sha512 hash;
    sha512_init(&hash);
    sha512_update(&hash, r, 32);
    sha512_update(&hash, public_key, 32);
    sha512_update(&hash, first, first_len);
    sha512_update(&hash, second, second_len);
    scalar_finish_hash(challenge, &hash);
}

void keel_ed25519_public_key_from_seed(uint8_t public_key[32], const uint8_t seed[32]) {
    uint8_t expanded[64];
    Scalar secret;
    expand_seed(secret, expanded, seed);
    wipe(expanded, sizeof expanded);
    encode_base_multiple(public_key, secret);
    wipe(secret, sizeof secret);
}

void keel_ed25519_sign(uint8_t signature[64], const uint8_t seed[32],
                       const uint8_t* message, size_t message_len) {
    uint8_t expanded[64], public_key[32];
    Scalar secret, nonce, challenge, s;
    expand_seed(secret, expanded, seed);
    encode_base_multiple(public_key, secret);

    Sha512 hash;
    sha512_init(&hash);
    sha512_update(&hash, expanded + 32, 32);
    wipe(expanded, sizeof expanded);
    sha512_update(&hash, message, message_len);
    scalar_finish_hash(nonce, &hash);
    encode_base_multiple(signature, nonce);

    hash_challenge(challenge, signature, public_key, message, message_len, NULL, 0);
    scalar_muladd(s, challenge, secret, nonce);
    scalar_store(signature + 32, s);
    wipe(secret, sizeof secret);
    wipe(nonce, sizeof nonce);
}

bool keel_ed25519_verify_parts(const uint8_t signature[64], const uint8_t public_key[32],
                               const uint8_t* first, size_t first_len,
                               const uint8_t* second, size_t second_len) {
    Scalar s, difference, challenge;
    Point a, r, left, right;
    scalar_load(s, signature + 32);
    if (scalar_subtract_order(difference, s) == 0) return false;
    if (!point_decode(&a, public_key) || !point_decode(&r, signature)) return false;
    if (!point_is_prime_order(&a) || !point_is_prime_order(&r)) return false;

    /* RFC 8032 also permits the uncofactored equation [S]B = R + [k]A. */
    hash_challenge(challenge, signature, public_key, first, first_len, second, second_len);
    point_multiply(&left, &base_point, s);
    point_multiply(&right, &a, challenge);
    point_add(&right, &r, &right);
    uint8_t lhs[32], rhs[32];
    point_encode(lhs, &left);
    point_encode(rhs, &right);
    return bytes_equal(lhs, rhs, sizeof lhs);
}

bool keel_ed25519_verify(const uint8_t signature[64], const uint8_t public_key[32],
                         const uint8_t* message, size_t message_len) {
    return keel_ed25519_verify_parts(signature, public_key, message, message_len, NULL, 0);
}
