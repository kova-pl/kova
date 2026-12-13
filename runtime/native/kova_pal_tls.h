#ifndef KOVA_PAL_TLS_H
#define KOVA_PAL_TLS_H

/* Register once per cell on this OS thread. Failure is fatal because the
 * compiler relies on registration for the declared destruction semantics. */
void keel_tls_register(void *cell, void (*destroy)(void *));

#endif
