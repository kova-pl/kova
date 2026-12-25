// One wakeup means "rescan this root". A full pipe already represents a
// pending rescan, including dropped OS events. Root ownership is in Kova.
#define _GNU_SOURCE
#include <stdint.h>
#if defined(__APPLE__) || defined(__linux__)
#include <errno.h>
#include <fcntl.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <stdatomic.h>
#include <pthread.h>
#include <sys/stat.h>
#ifdef __APPLE__
#include <CoreServices/CoreServices.h>
#include <dispatch/dispatch.h>
#include <dlfcn.h>
#else
#include <ftw.h>
#include <poll.h>
#include <sys/inotify.h>
#endif

typedef struct {
    int wake[2];
    // Low four bits describe the batch. The upper bits count OS records.
    _Atomic uint32_t pending;
    uint32_t limit;
#ifdef __APPLE__
    FSEventStreamRef stream;
    dispatch_queue_t queue;
#else
    int notify, stop[2];
    pthread_t thread;
    char *path;
#endif
} Root;

enum { CREATED = 1, MODIFIED = 2, REMOVED = 4, RESCAN = 8 };

// One producer per root. Only the empty-to-pending transition needs a byte.
// A concurrent drain may leave a stale byte, never a lost batch.
static void signal_change(Root *r, uint32_t flags, size_t count) {
    uint32_t old = atomic_load(&r->pending), next;
    do {
        size_t total = (old >> 4) + count;
        next = (old & 15) | flags;
        if (total > r->limit) next |= RESCAN;
        else next |= (uint32_t)total << 4;
    } while (!atomic_compare_exchange_weak(&r->pending, &old, next));
    if (old) return;
    char byte = 1;
    while (write(r->wake[1], &byte, 1) < 0 && errno == EINTR) {}
}

#ifdef __APPLE__
// Resolve the framework lazily. Non-daemon programs have no framework dependency.
#define FS_API(X) X(CFStringCreateWithCString) X(CFArrayCreate) X(CFRelease) \
    X(FSEventStreamCreate) X(FSEventStreamSetDispatchQueue) X(FSEventStreamStart) \
    X(FSEventStreamStop) X(FSEventStreamInvalidate) X(FSEventStreamRelease)
#define DECLARE(name) static __typeof__(&name) api_##name;
FS_API(DECLARE)

static void changed(ConstFSEventStreamRef stream, void *ctx, size_t n, void *paths,
                    const FSEventStreamEventFlags *flags, const FSEventStreamEventId *ids) {
    (void)stream; (void)paths; (void)ids;
    uint32_t bits = 0;
    for (size_t i = 0; i < n; ++i) {
        uint32_t f = flags[i];
        if (f & kFSEventStreamEventFlagItemCreated) bits |= CREATED;
        if (f & kFSEventStreamEventFlagItemModified) bits |= MODIFIED;
        if (f & kFSEventStreamEventFlagItemRemoved) bits |= REMOVED;
        if (f & kFSEventStreamEventFlagItemRenamed) bits |= CREATED | REMOVED;
        if (f & (kFSEventStreamEventFlagMustScanSubDirs | kFSEventStreamEventFlagUserDropped |
                 kFSEventStreamEventFlagKernelDropped | kFSEventStreamEventFlagRootChanged)) bits |= RESCAN;
    }
    if (n) signal_change(ctx, bits ? bits : RESCAN, n);
}
static void barrier(void *p) { (void)p; }

static pthread_once_t load_once = PTHREAD_ONCE_INIT;
static int loaded;
static void load_framework(void) {
    void *lib = dlopen("/System/Library/Frameworks/CoreServices.framework/CoreServices", RTLD_LAZY);
    if (!lib) return;
#define LOAD(name) if (!(api_##name = dlsym(lib, #name))) return;
    FS_API(LOAD)
    loaded = 1;
}

static int start(Root *r, const char *path) {
    pthread_once(&load_once, load_framework);
    if (!loaded) return -1;
    CFStringRef str = api_CFStringCreateWithCString(NULL, path, kCFStringEncodingUTF8);
    if (!str) return -1;
    CFArrayRef paths = api_CFArrayCreate(NULL, (const void **)&str, 1, NULL);
    FSEventStreamContext ctx = {0, r, NULL, NULL, NULL};
    if (paths) {
        r->stream = api_FSEventStreamCreate(NULL, changed, &ctx, paths,
            kFSEventStreamEventIdSinceNow, 0.005,
            kFSEventStreamCreateFlagFileEvents | kFSEventStreamCreateFlagNoDefer);
        api_CFRelease(paths);
    }
    api_CFRelease(str);
    if (!r->stream) return -1;
    r->queue = dispatch_queue_create("kova.watch", DISPATCH_QUEUE_SERIAL);
    api_FSEventStreamSetDispatchQueue(r->stream, r->queue);
    if (api_FSEventStreamStart(r->stream)) return 0;
    api_FSEventStreamInvalidate(r->stream);
    api_FSEventStreamRelease(r->stream);
    dispatch_release(r->queue);
    return -1;
}
static void stop(Root *r) {
    api_FSEventStreamStop(r->stream);
    api_FSEventStreamInvalidate(r->stream);
    dispatch_sync_f(r->queue, NULL, barrier);
    api_FSEventStreamRelease(r->stream);
    dispatch_release(r->queue);
}
#else
static _Thread_local int notify_fd;
static int add_dir(const char *p, const struct stat *s, int type, struct FTW *info) {
    (void)s;
    if (type != FTW_D) return 0;
    if (inotify_add_watch(notify_fd, p, IN_CREATE | IN_DELETE | IN_MOVED_FROM |
        IN_MOVED_TO | IN_CLOSE_WRITE | IN_DELETE_SELF | IN_MOVE_SELF) < 0) {
        if (info->level == 0 || errno == ENOSPC || errno == ENOMEM) return -1;
        if (errno == ENOENT || errno == ENOTDIR || errno == EACCES || errno == ELOOP) return 0;
        return -1;
    }
    return 0;
}
static int scan(Root *r) {
    notify_fd = r->notify;
    return nftw(r->path, add_dir, 16, FTW_PHYS);
}
static void *watch(void *data) {
    Root *r = data;
    struct pollfd fds[] = {{r->notify, POLLIN, 0}, {r->stop[0], POLLIN, 0}};
    for (;;) {
        if (poll(fds, 2, -1) < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (fds[1].revents) break;
        _Alignas(struct inotify_event) char buf[16384];
        ssize_t n = read(r->notify, buf, sizeof buf);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) { signal_change(r, RESCAN, 1); break; }
        int refresh = 0;
        uint32_t bits = 0;
        size_t count = 0;
        for (ssize_t i = 0; i < n;) {
            struct inotify_event *ev = (void *)(buf + i);
            ++count;
            if (ev->mask & (IN_CREATE | IN_MOVED_TO)) bits |= CREATED;
            if (ev->mask & IN_CLOSE_WRITE) bits |= MODIFIED;
            if (ev->mask & (IN_DELETE | IN_MOVED_FROM)) bits |= REMOVED;
            if (ev->mask & (IN_Q_OVERFLOW | IN_MOVE_SELF | IN_DELETE_SELF)) bits |= RESCAN;
            if ((ev->mask & IN_Q_OVERFLOW) || ((ev->mask & IN_ISDIR) && (ev->mask & (IN_CREATE | IN_MOVED_TO)))) refresh = 1;
            i += sizeof *ev + ev->len;
        }
        if (refresh && scan(r)) bits |= RESCAN;
        signal_change(r, bits ? bits : RESCAN, count);
    }
    return NULL;
}
static int start(Root *r, const char *path) {
    r->notify = inotify_init1(IN_CLOEXEC);
    if (r->notify < 0) return -1;
    r->path = strdup(path);
    if (r->path && !scan(r) && !pipe2(r->stop, O_CLOEXEC)) {
        if (!pthread_create(&r->thread, NULL, watch, r)) return 0;
        close(r->stop[0]); close(r->stop[1]);
    }
    free(r->path);
    close(r->notify);
    return -1;
}
static void stop(Root *r) {
    close(r->stop[1]);
    pthread_join(r->thread, NULL);
    close(r->stop[0]); close(r->notify);
    free(r->path);
}
#endif

static intptr_t open_root(const char *path, uint32_t limit) {
    Root *r = calloc(1, sizeof *r);
    if (!r) return 0;
    r->limit = limit;
    atomic_init(&r->pending, 0);
#ifdef __linux__
    if (!pipe2(r->wake, O_CLOEXEC | O_NONBLOCK)) {
#else
    if (!pipe(r->wake)) {
#endif
        if (!fcntl(r->wake[0], F_SETFD, FD_CLOEXEC) && !fcntl(r->wake[1], F_SETFD, FD_CLOEXEC) &&
            !fcntl(r->wake[0], F_SETFL, O_NONBLOCK) && !fcntl(r->wake[1], F_SETFL, O_NONBLOCK) &&
            !start(r, path)) return (intptr_t)r;
        close(r->wake[0]); close(r->wake[1]);
    }
    free(r);
    return 0;
}
intptr_t kd_watch(const char *path) { return open_root(path, UINT32_MAX >> 4); }
int kd_watch_fd(Root *r) { return r->wake[0]; }

intptr_t kova_pal_watch_open(const char *path, uint32_t limit) {
    struct stat st;
    if (!limit || limit > (UINT32_MAX >> 4) || stat(path, &st) || !S_ISDIR(st.st_mode)) return 0;
    return open_root(path, limit);
}
int kova_pal_watch_fd(Root *r) { return kd_watch_fd(r); }
int kova_pal_watch_take(Root *r) {
    char buf[256];
    ssize_t n;
    do { n = read(r->wake[0], buf, sizeof buf); } while (n > 0 || (n < 0 && errno == EINTR));
    return atomic_exchange(&r->pending, 0) & 15;
}
void kd_drain(Root *r) { (void)kova_pal_watch_take(r); }

// Quiesce the producer before handing the read end back to the reactor.
int kova_pal_watch_stop(Root *r) {
    stop(r);
    int fd = r->wake[0];
    close(r->wake[1]);
    free(r);
    return fd;
}
void kd_unwatch(Root *r) { close(kova_pal_watch_stop(r)); }
#else
intptr_t kova_pal_watch_open(const char *p, uint32_t limit) { return -3; }
int kova_pal_watch_fd(intptr_t r) { return -3; }
int kova_pal_watch_take(intptr_t r) { return -3; }
int kova_pal_watch_stop(intptr_t r) { return -3; }
intptr_t kd_watch(const char *p) { return 0; }
int kd_watch_fd(intptr_t r) { return -1; }
void kd_drain(intptr_t r) {}
void kd_unwatch(intptr_t r) {}
#endif
