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
#ifdef __APPLE__
#include <CoreServices/CoreServices.h>
#include <dispatch/dispatch.h>
#include <dlfcn.h>
#else
#include <ftw.h>
#include <poll.h>
#include <pthread.h>
#include <sys/inotify.h>
#endif

typedef struct {
    int wake[2];
#ifdef __APPLE__
    FSEventStreamRef stream;
    dispatch_queue_t queue;
#else
    int notify, stop[2];
    pthread_t thread;
    char *path;
#endif
} Root;

static void signal_change(Root *r) {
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
    (void)stream; (void)n; (void)paths; (void)flags; (void)ids;
    signal_change(ctx);
}
static void barrier(void *p) { (void)p; }

static int start(Root *r, const char *path) {
    static void *lib;
    if (!lib) lib = dlopen("/System/Library/Frameworks/CoreServices.framework/CoreServices", RTLD_LAZY);
    if (!lib) return -1;
#define LOAD(name) if (!api_##name && !(api_##name = dlsym(lib, #name))) return -1;
    FS_API(LOAD)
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
    (void)s; (void)info;
    if (type != FTW_D) return 0;
    return inotify_add_watch(notify_fd, p, IN_CREATE | IN_DELETE | IN_MOVED_FROM |
        IN_MOVED_TO | IN_CLOSE_WRITE | IN_DELETE_SELF | IN_MOVE_SELF) < 0 ? -1 : 0;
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
        int refresh = 0;
        for (ssize_t i = 0; i < n;) {
            struct inotify_event *ev = (void *)(buf + i);
            if (ev->mask & (IN_Q_OVERFLOW | IN_ISDIR)) refresh = 1;
            i += sizeof *ev + ev->len;
        }
        if (refresh) scan(r);
        signal_change(r);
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

intptr_t kd_watch(const char *path) {
    Root *r = calloc(1, sizeof *r);
    if (!r) return 0;
    if (!pipe(r->wake)) {
        if (!fcntl(r->wake[0], F_SETFD, FD_CLOEXEC) && !fcntl(r->wake[1], F_SETFD, FD_CLOEXEC) &&
            !fcntl(r->wake[0], F_SETFL, O_NONBLOCK) && !fcntl(r->wake[1], F_SETFL, O_NONBLOCK) &&
            !start(r, path)) return (intptr_t)r;
        close(r->wake[0]); close(r->wake[1]);
    }
    free(r);
    return 0;
}
int kd_watch_fd(Root *r) { return r->wake[0]; }
void kd_drain(Root *r) {
    char buf[4096];
    while (read(r->wake[0], buf, sizeof buf) > 0) {}
}
void kd_unwatch(Root *r) {
    stop(r);
    close(r->wake[0]); close(r->wake[1]);
    free(r);
}
#else
intptr_t kd_watch(const char *p) { return 0; }
int kd_watch_fd(intptr_t r) { return -1; }
void kd_drain(intptr_t r) {}
void kd_unwatch(intptr_t r) {}
#endif
