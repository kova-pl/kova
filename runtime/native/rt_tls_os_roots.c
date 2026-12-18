// Pulled from the runtime archive only by the Sans-IO TLS backend.
// The callbacks use the caller's OpenSSL instance, including static builds.
#include <stdbool.h>
#include <stddef.h>
#include <stdlib.h>

typedef bool (*add_der_fn)(void*, const unsigned char*, size_t);
typedef bool (*load_paths_fn)(void*, const char*, const char*);

#if defined(__APPLE__)
#include <CoreFoundation/CoreFoundation.h>
#include <dlfcn.h>

static bool load_anchors(void* ctx, add_der_fn add_der) {
    void* security = dlopen("/System/Library/Frameworks/Security.framework/Security",
                            RTLD_LOCAL | RTLD_NOW);
    if (!security) return false;
    // Security re-exports these types but the CF functions live in its dependency.
    int32_t (*anchors)(CFArrayRef*) = dlsym(security, "SecTrustCopyAnchorCertificates");
    CFDataRef (*copy_data)(const void*) = dlsym(security, "SecCertificateCopyData");
    CFIndex (*count)(CFArrayRef) = dlsym(security, "CFArrayGetCount");
    const void* (*get)(CFArrayRef, CFIndex) = dlsym(security, "CFArrayGetValueAtIndex");
    CFIndex (*length)(CFDataRef) = dlsym(security, "CFDataGetLength");
    const UInt8* (*bytes)(CFDataRef) = dlsym(security, "CFDataGetBytePtr");
    void (*release)(CFTypeRef) = dlsym(security, "CFRelease");
    CFArrayRef roots = NULL;
    bool loaded = false;
    if (anchors && copy_data && count && get && length && bytes && release &&
        anchors(&roots) == 0 && roots) {
        CFIndex n = count(roots);
        for (CFIndex i = 0; i < n; ++i) {
            CFDataRef der = copy_data(get(roots, i));
            if (!der) continue;
            if (add_der(ctx, bytes(der), (size_t)length(der))) loaded = true;
            release(der);
        }
    }
    if (roots) release(roots);
    dlclose(security);
    return loaded;
}
#elif defined(_WIN32)
#include <windows.h>
#include <wincrypt.h>

static bool load_anchors(void* ctx, add_der_fn add_der) {
    HMODULE mod = LoadLibraryExA("crypt32.dll", NULL, LOAD_LIBRARY_SEARCH_SYSTEM32);
    if (!mod) return false;
    HCERTSTORE (WINAPI *open_store)(HCRYPTPROV_LEGACY, LPCWSTR) =
        (void*)GetProcAddress(mod, "CertOpenSystemStoreW");
    PCCERT_CONTEXT (WINAPI *next)(HCERTSTORE, PCCERT_CONTEXT) =
        (void*)GetProcAddress(mod, "CertEnumCertificatesInStore");
    BOOL (WINAPI *close_store)(HCERTSTORE, DWORD) =
        (void*)GetProcAddress(mod, "CertCloseStore");
    bool loaded = false;
    if (open_store && next && close_store) {
        HCERTSTORE store = open_store(0, L"ROOT");
        if (store) {
            // Each call releases the previous certificate, including at EOF.
            PCCERT_CONTEXT cert = NULL;
            while ((cert = next(store, cert)) != NULL) {
                if (add_der(ctx, cert->pbCertEncoded, cert->cbCertEncoded)) loaded = true;
            }
            close_store(store, 0);
        }
    }
    FreeLibrary(mod);
    return loaded;
}
#endif

bool keel_tls_os_roots_load(void* ctx, load_paths_fn paths, add_der_fn add_der) {
    const char* file = getenv("SSL_CERT_FILE");
    const char* dir = getenv("SSL_CERT_DIR");
    // An explicit trust boundary must not be broadened by fallback roots.
    if (file || dir) {
        if (file && !*file) file = NULL;
        if (dir && !*dir) dir = NULL;
        return (file || dir) && paths(ctx, file, dir);
    }
#if defined(__APPLE__)
    bool loaded = load_anchors(ctx, add_der);
    return paths(ctx, "/etc/ssl/cert.pem", NULL) || loaded;
#elif defined(_WIN32)
    return load_anchors(ctx, add_der);
#else
    (void)add_der;
    bool defaults = paths(ctx, NULL, NULL);
    static const char* const bundles[] = {
        "/etc/ssl/certs/ca-certificates.crt",
        "/etc/pki/tls/certs/ca-bundle.crt",
        "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",
        "/etc/ssl/ca-bundle.pem",
        "/etc/ssl/cert.pem",
    };
    for (size_t i = 0; i < sizeof(bundles) / sizeof(bundles[0]); ++i) {
        if (paths(ctx, bundles[i], NULL)) return true;
    }
    // OpenSSL also supports lazy lookup in hashed certificate directories.
    return defaults;
#endif
}
