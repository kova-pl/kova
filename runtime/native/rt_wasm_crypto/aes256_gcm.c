/* FIPS 197 AES-256 and SP 800-38D GCM with a 96-bit IV and 128-bit tag. */
#include "crypto_internal.h"

static uint8_t aes_xtime(uint8_t x) {
    return (uint8_t)((x << 1) ^ (0x1b & (0u - (x >> 7))));
}

static uint8_t aes_multiply(uint8_t a, uint8_t b) {
    uint8_t result = 0;
    for (unsigned i = 0; i < 8; ++i) {
        result ^= a & (uint8_t)(0u - (b & 1u));
        a = aes_xtime(a);
        b >>= 1;
    }
    return result;
}

static uint8_t aes_rotate(uint8_t x, unsigned n) {
    return (uint8_t)((x << n) | (x >> (8 - n)));
}

/* The multiplicative inverse x^254, including 0 -> 0, followed by the
 * affine S-box transform. There are no state-indexed tables. */
static uint8_t aes_sbox(uint8_t x) {
    const uint8_t x2 = aes_multiply(x, x);
    const uint8_t x3 = aes_multiply(x2, x);
    const uint8_t x6 = aes_multiply(x3, x3);
    const uint8_t x12 = aes_multiply(x6, x6);
    const uint8_t x15 = aes_multiply(x12, x3);
    const uint8_t x30 = aes_multiply(x15, x15);
    const uint8_t x60 = aes_multiply(x30, x30);
    const uint8_t x120 = aes_multiply(x60, x60);
    const uint8_t x240 = aes_multiply(x120, x120);
    const uint8_t x252 = aes_multiply(x240, x12);
    const uint8_t y = aes_multiply(x252, x2);
    return y ^ aes_rotate(y, 1) ^ aes_rotate(y, 2) ^ aes_rotate(y, 3) ^ aes_rotate(y, 4) ^ 0x63;
}

static void aes_expand(const uint8_t* key, uint8_t schedule[240]) {
    for (size_t i = 0; i < 32; ++i) schedule[i] = key[i];
    uint8_t rcon = 1;
    for (size_t i = 32; i < 240; i += 4) {
        uint8_t word[4];
        for (size_t j = 0; j < 4; ++j) word[j] = schedule[i - 4 + j];
        if (i % 32 == 0) {
            const uint8_t first = word[0];
            word[0] = aes_sbox(word[1]) ^ rcon;
            word[1] = aes_sbox(word[2]);
            word[2] = aes_sbox(word[3]);
            word[3] = aes_sbox(first);
            rcon = aes_xtime(rcon);
        } else if (i % 32 == 16) {
            for (size_t j = 0; j < 4; ++j) word[j] = aes_sbox(word[j]);
        }
        for (size_t j = 0; j < 4; ++j) schedule[i + j] = schedule[i - 32 + j] ^ word[j];
        keel_rt_crypto_zeroize(word, sizeof(word));
    }
}

static void aes_encrypt(const uint8_t schedule[240], const uint8_t in[16], uint8_t out[16]) {
    uint8_t state[16];
    for (size_t i = 0; i < 16; ++i) state[i] = in[i] ^ schedule[i];
    for (size_t round = 1; round <= 14; ++round) {
        uint8_t shifted[16];
        for (size_t column = 0; column < 4; ++column) {
            uint8_t* c = shifted + 4 * column;
            for (size_t row = 0; row < 4; ++row)
                c[row] = aes_sbox(state[4 * ((column + row) % 4) + row]);
            if (round < 14) {
                const uint8_t first = c[0];
                const uint8_t sum = c[0] ^ c[1] ^ c[2] ^ c[3];
                c[0] ^= sum ^ aes_xtime(c[0] ^ c[1]);
                c[1] ^= sum ^ aes_xtime(c[1] ^ c[2]);
                c[2] ^= sum ^ aes_xtime(c[2] ^ c[3]);
                c[3] ^= sum ^ aes_xtime(c[3] ^ first);
            }
        }
        for (size_t i = 0; i < 16; ++i) state[i] = shifted[i] ^ schedule[round * 16 + i];
        keel_rt_crypto_zeroize(shifted, sizeof(shifted));
    }
    for (size_t i = 0; i < 16; ++i) out[i] = state[i];
    keel_rt_crypto_zeroize(state, sizeof(state));
}

typedef struct { uint64_t high, low; } gcm_word;

/* SP 800-38D algorithm 1, with MSB first and masked reduction. */
static gcm_word gcm_multiply(gcm_word input, gcm_word h) {
    gcm_word result = {0, 0};
    for (unsigned i = 0; i < 128; ++i) {
        const uint64_t select = 0 - (input.high >> 63);
        result.high ^= h.high & select;
        result.low ^= h.low & select;
        input.high = (input.high << 1) | (input.low >> 63);
        input.low <<= 1;

        const uint64_t carry = 0 - (h.low & 1);
        h.low = (h.low >> 1) | (h.high << 63);
        h.high = (h.high >> 1) ^ (UINT64_C(0xe100000000000000) & carry);
    }
    return result;
}

static gcm_word gcm_update(gcm_word state, gcm_word h, const uint8_t* bytes, size_t len) {
    while (len >= 16) {
        state.high ^= crypto_load64_be(bytes);
        state.low ^= crypto_load64_be(bytes + 8);
        state = gcm_multiply(state, h);
        bytes += 16;
        len -= 16;
    }
    if (len) {
        uint8_t tail[16] = {0};
        for (size_t i = 0; i < len; ++i) tail[i] = bytes[i];
        state.high ^= crypto_load64_be(tail);
        state.low ^= crypto_load64_be(tail + 8);
        state = gcm_multiply(state, h);
    }
    return state;
}

static void gcm_tag(const uint8_t schedule[240], const uint8_t j0[16],
                    const uint8_t* aad, size_t aad_len, const uint8_t* ciphertext,
                    size_t len, uint8_t tag[16]) {
    uint8_t block[16] = {0};
    aes_encrypt(schedule, block, block);
    gcm_word h = {crypto_load64_be(block), crypto_load64_be(block + 8)};
    gcm_word state = gcm_update((gcm_word){0, 0}, h, aad, aad_len);
    state = gcm_update(state, h, ciphertext, len);
    state.high ^= (uint64_t)aad_len * 8;
    state.low ^= (uint64_t)len * 8;
    state = gcm_multiply(state, h);
    aes_encrypt(schedule, j0, block);
    crypto_store64_be(tag, state.high ^ crypto_load64_be(block));
    crypto_store64_be(tag + 8, state.low ^ crypto_load64_be(block + 8));
    keel_rt_crypto_zeroize(block, sizeof(block));
    keel_rt_crypto_zeroize((uint8_t*)&h, sizeof(h));
    keel_rt_crypto_zeroize((uint8_t*)&state, sizeof(state));
}

static void gcm_xor(const uint8_t schedule[240], uint8_t counter_block[16],
                    const uint8_t* in, uint8_t* out, size_t len) {
    uint8_t stream[16];
    uint32_t counter = 2;
    while (len) {
        for (unsigned i = 0; i < 4; ++i) counter_block[15 - i] = (uint8_t)(counter >> (8 * i));
        ++counter;
        aes_encrypt(schedule, counter_block, stream);
        size_t count = len < sizeof(stream) ? len : sizeof(stream);
        for (size_t i = 0; i < count; ++i) out[i] = in[i] ^ stream[i];
        in += count;
        out += count;
        len -= count;
    }
    keel_rt_crypto_zeroize(stream, sizeof(stream));
}

int32_t keel_rt_crypto_aes256_gcm(int32_t seal, const uint8_t* key,
    const uint8_t* nonce, const uint8_t* aad, size_t aad_len,
    const uint8_t* input, size_t input_len, uint8_t* output, size_t output_len) {
    if ((uint64_t)aad_len > UINT64_MAX / 8 ||
        !crypto_aead_valid(seal, key, nonce, aad, aad_len, input, input_len, output, output_len,
                           UINT64_C(16) * (UINT32_MAX - 1u)))
        return KEEL_PROVIDER_INVALID;

    uint8_t schedule[240];
    aes_expand(key, schedule);
    uint8_t j0[16] = {0};
    for (size_t i = 0; i < KEEL_CRYPTO_NONCE_BYTES; ++i) j0[i] = nonce[i];
    j0[15] = 1;
    int32_t status = 0;
    if (seal) {
        uint8_t counter[16];
        for (size_t i = 0; i < 16; ++i) counter[i] = j0[i];
        gcm_xor(schedule, counter, input, output, input_len);
        gcm_tag(schedule, j0, aad, aad_len, output, input_len, output + input_len);
    } else {
        uint8_t tag[16];
        gcm_tag(schedule, j0, aad, aad_len, input, output_len, tag);
        const bool valid = crypto_tag_equal(tag, input + output_len);
        keel_rt_crypto_zeroize(tag, sizeof(tag));
        if (valid) {
            gcm_xor(schedule, j0, input, output, output_len);
        } else {
            keel_rt_crypto_zeroize(output, output_len);
            status = KEEL_PROVIDER_AUTH;
        }
    }
    keel_rt_crypto_zeroize(schedule, sizeof(schedule));
    return status;
}
