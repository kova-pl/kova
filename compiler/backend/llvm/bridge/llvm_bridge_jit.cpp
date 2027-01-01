// Optional LLVM JITLink hotpatch and forked ORC JIT execution unit (kova_llvm_jit).
#include "llvm_bridge.h"
#include <hotpatch_reloc_core.h>
#include <llvm/Config/llvm-config.h>
#include <llvm/ADT/SmallVector.h>
#include <llvm/ADT/StringRef.h>
#include <llvm/Support/Error.h>
#include <llvm/Support/FileSystem.h>
#include <llvm/Support/MemoryBuffer.h>
#include <cerrno>
#include <cstring>
#include <exception>
#include <memory>
#include <string>
#include <unordered_map>
#include <utility>
#include <vector>

#ifndef _WIN32
#include <unistd.h>
#if defined(KOVA_LLVM_BRIDGE_HAS_JITLINK)
#include <llvm/ExecutionEngine/JITLink/EHFrameSupport.h>
#include <llvm/ExecutionEngine/JITLink/JITLink.h>
#include <llvm/ExecutionEngine/JITLink/JITLinkMemoryManager.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/un.h>
#if (defined(__APPLE__) && defined(LLVM_BUILD_LLVM_DYLIB)) || defined(KOVA_LLVM_BRIDGE_HAS_ORCJIT)
#define KOVA_LLVM_BRIDGE_HAS_ORC_JIT_RUN 1
#include <llvm/BinaryFormat/ELF.h>
#include <llvm/BinaryFormat/MachO.h>
#include <llvm/ExecutionEngine/Orc/ExecutionUtils.h>
#include <llvm/ExecutionEngine/Orc/LLJIT.h>
#include <llvm/Object/ELFObjectFile.h>
#include <llvm/Object/MachO.h>
#include <llvm/Object/ObjectFile.h>
#include <climits>
#include <cstdio>
#include <dlfcn.h>
#include <sys/wait.h>
#if defined(__APPLE__)
#include <mach-o/dyld.h>
#include <mach-o/nlist.h>
#endif
#endif
#endif
#endif

namespace kova_llvm_bridge_internal {
void initialize_targets();
}

namespace {
using Status = kova_llvm_bridge_status;
using Error = kova_llvm_bridge_error;

bool nonempty(const char* text) {
    return text && *text;
}

Status fail(Error* error, Status status, llvm::StringRef message) noexcept {
    if (error) {
        const auto prefix = message.take_front(sizeof(error->message) - 1);
        if (!prefix.empty())
            std::memcpy(error->message, prefix.data(), prefix.size());
        error->message[prefix.size()] = '\0';
    }
    return status;
}

template <typename Call>
Status call_bridge(Error* error, Call call) noexcept {
    if (error)
        error->message[0] = '\0';
    try {
        return call();
    } catch (const std::exception& exception) {
        return fail(error, KOVA_LLVM_BRIDGE_INTERNAL_ERROR, exception.what());
    } catch (...) {
        return fail(error, KOVA_LLVM_BRIDGE_INTERNAL_ERROR, "unexpected LLVM bridge exception");
    }
}

#if defined(KOVA_LLVM_BRIDGE_HAS_JITLINK) && !defined(_WIN32)
struct BridgeHotpatchMeta {
    uint32_t slot_index = 0;
    uint64_t addr_hint = 0;
    std::string entry_symbol;
    uint64_t resolved_entry_addr = 0;
    uint64_t eh_frame_addr = 0;
    uint64_t eh_frame_size = 0;
    uint64_t active_epoch = 0;
};

class BridgeUdsMemoryManager final : public llvm::jitlink::JITLinkMemoryManager {
public:
    BridgeUdsMemoryManager(int uds_fd, BridgeHotpatchMeta& meta)
        : UdsFd(uds_fd), Meta(meta) {}

    void allocate(const llvm::jitlink::JITLinkDylib*, llvm::jitlink::LinkGraph& G,
                  OnAllocatedFunction OnAllocated) override {
        constexpr uint64_t PageSize = 4096;
        llvm::jitlink::BasicLayout BL(G);
        auto SizesOrErr = BL.getContiguousPageBasedLayoutSizes(PageSize);
        if (!SizesOrErr) {
            OnAllocated(SizesOrErr.takeError());
            return;
        }
        uint64_t TotalBytes = SizesOrErr->total();
        if (TotalBytes == 0) TotalBytes = PageSize;

        struct { uint64_t total_bytes; uint64_t page_size; uint64_t addr_hint; } Req{
            TotalBytes, PageSize, Meta.addr_hint};
        keel_hp_wire_hdr_t Hdr{KEEL_HP_MAGIC, KEEL_HP_OP_RESERVE_SLAB, 0, sizeof(Req)};
        if (keel_hp_send_all(UdsFd, &Hdr, sizeof(Hdr)) != 0 ||
            keel_hp_send_all(UdsFd, &Req, sizeof(Req)) != 0) {
            OnAllocated(llvm::make_error<llvm::StringError>(
                "UDS RESERVE_SLAB send failed", llvm::inconvertibleErrorCode()));
            return;
        }
        struct { uint32_t status; uint32_t slab_id; uint64_t remote_base; } Resp{};
        if (keel_hp_recv_all(UdsFd, &Resp, sizeof(Resp)) != 0 || Resp.status != 0) {
            OnAllocated(llvm::make_error<llvm::StringError>(
                "UDS RESERVE_SLAB rejected", llvm::inconvertibleErrorCode()));
            return;
        }
        void* LocalSlab = ::mmap(nullptr, static_cast<size_t>(TotalBytes),
                                 PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (LocalSlab == MAP_FAILED) {
            OnAllocated(llvm::make_error<llvm::StringError>(
                "Local WorkingMem mmap failed", llvm::inconvertibleErrorCode()));
            return;
        }
        std::memset(LocalSlab, 0, static_cast<size_t>(TotalBytes));
        std::vector<keel_hp_wire_seg_t> SegDescs;
        uint64_t Offset = 0;
        for (auto& KV : BL.segments()) {
            const auto& AG = KV.first;
            auto& Seg = KV.second;
            uint64_t SegBytes = llvm::alignTo(Seg.ContentSize + Seg.ZeroFillSize, PageSize);
            if (SegBytes == 0) continue;
            Seg.WorkingMem = static_cast<char*>(LocalSlab) + Offset;
            Seg.Addr = llvm::orc::ExecutorAddr(Resp.remote_base + Offset);
            uint32_t ProtKind = KEEL_HP_PROT_RO;
            auto Prot = AG.getMemProt();
            using MemProt = decltype(Prot);
            using llvm::operator&;
            if ((Prot & MemProt::Exec) != MemProt::None) {
                ProtKind = KEEL_HP_PROT_RX;
            } else if ((Prot & MemProt::Write) != MemProt::None) {
                ProtKind = KEEL_HP_PROT_RW;
            }
            SegDescs.push_back(keel_hp_wire_seg_t{Offset, SegBytes, ProtKind, 0});
            Offset += SegBytes;
        }
        if (auto Err = BL.apply()) {
            ::munmap(LocalSlab, static_cast<size_t>(TotalBytes));
            OnAllocated(std::move(Err));
            return;
        }
        OnAllocated(std::make_unique<UdsAlloc>(
            UdsFd, Meta, Resp.slab_id, Resp.remote_base,
            LocalSlab, static_cast<size_t>(TotalBytes), std::move(SegDescs)));
    }

    void deallocate(std::vector<FinalizedAlloc> Allocs,
                    OnDeallocatedFunction OnDeallocated) override {
        for (auto& A : Allocs) A.release();
        OnDeallocated(llvm::Error::success());
    }

private:
    class UdsAlloc final : public InFlightAlloc {
    public:
        UdsAlloc(int fd, BridgeHotpatchMeta& meta, uint32_t slab_id, uint64_t remote_base,
                 void* local_slab, size_t total_bytes, std::vector<keel_hp_wire_seg_t> segs)
            : UdsFd(fd), Meta(meta), SlabId(slab_id), RemoteBase(remote_base),
              LocalSlab(local_slab), TotalBytes(total_bytes), Segs(std::move(segs)) {}

        ~UdsAlloc() override {
            if (LocalSlab) ::munmap(LocalSlab, TotalBytes);
        }

        void abandon(OnAbandonedFunction OnAbandoned) override {
            if (LocalSlab) {
                ::munmap(LocalSlab, TotalBytes);
                LocalSlab = nullptr;
            }
            OnAbandoned(llvm::Error::success());
        }

        void finalize(OnFinalizedFunction OnFinalized) override {
            struct {
                uint32_t slab_id;
                uint32_t slot_index;
                uint64_t entry_addr;
                uint64_t eh_frame_addr;
                uint64_t eh_frame_size;
                uint32_t num_segs;
                uint32_t pad;
            } CommitMeta{SlabId, Meta.slot_index, Meta.resolved_entry_addr,
                         Meta.eh_frame_addr, Meta.eh_frame_size,
                         static_cast<uint32_t>(Segs.size()), 0};
            uint32_t PayloadLen = static_cast<uint32_t>(
                sizeof(CommitMeta) + Segs.size() * sizeof(keel_hp_wire_seg_t) + TotalBytes);
            keel_hp_wire_hdr_t Hdr{KEEL_HP_MAGIC, KEEL_HP_OP_COMMIT_SLAB, 0, PayloadLen};
            bool ok = keel_hp_send_all(UdsFd, &Hdr, sizeof(Hdr)) == 0 &&
                      keel_hp_send_all(UdsFd, &CommitMeta, sizeof(CommitMeta)) == 0 &&
                      (Segs.empty() || keel_hp_send_all(UdsFd, Segs.data(),
                          Segs.size() * sizeof(keel_hp_wire_seg_t)) == 0) &&
                      keel_hp_send_all(UdsFd, LocalSlab, TotalBytes) == 0;
            ::munmap(LocalSlab, TotalBytes);
            LocalSlab = nullptr;
            if (!ok) {
                OnFinalized(llvm::make_error<llvm::StringError>(
                    "UDS COMMIT_SLAB send failed", llvm::inconvertibleErrorCode()));
                return;
            }
            struct { uint32_t status; uint32_t pad; uint64_t active_epoch; } Ack{};
            if (keel_hp_recv_all(UdsFd, &Ack, sizeof(Ack)) != 0 || Ack.status != 0) {
                OnFinalized(llvm::make_error<llvm::StringError>(
                    "UDS COMMIT_SLAB rejected", llvm::inconvertibleErrorCode()));
                return;
            }
            Meta.active_epoch = Ack.active_epoch;
            OnFinalized(FinalizedAlloc(llvm::orc::ExecutorAddr(RemoteBase)));
        }

    private:
        int UdsFd;
        BridgeHotpatchMeta& Meta;
        uint32_t SlabId;
        uint64_t RemoteBase;
        void* LocalSlab;
        size_t TotalBytes;
        std::vector<keel_hp_wire_seg_t> Segs;
    };

    int UdsFd;
    BridgeHotpatchMeta& Meta;
};

class BridgeUdsJITLinkContext final : public llvm::jitlink::JITLinkContext {
public:
    BridgeUdsJITLinkContext(llvm::jitlink::JITLinkMemoryManager& MM,
                            const std::unordered_map<std::string, uint64_t>& Syms,
                            BridgeHotpatchMeta& Meta, llvm::Error& OutErr)
        : JITLinkContext(nullptr), MemMgr(MM), RemoteSyms(Syms),
          SessionMeta(Meta), FinalErr(OutErr) {}

    llvm::jitlink::JITLinkMemoryManager& getMemoryManager() override { return MemMgr; }

    void notifyFailed(llvm::Error Err) override {
        FinalErr = llvm::joinErrors(std::move(FinalErr), std::move(Err));
    }

    void lookup(const LookupMap& Symbols,
                std::unique_ptr<llvm::jitlink::JITLinkAsyncLookupContinuation> LC) override {
        llvm::jitlink::AsyncLookupResult Res;
        for (const auto& KV : Symbols) {
            std::string Name = (*KV.first).str();
            auto It = RemoteSyms.find(Name);
            if (It == RemoteSyms.end() && !Name.empty() && Name[0] == '_') {
                It = RemoteSyms.find(Name.substr(1));
            }
            if (It == RemoteSyms.end()) {
                LC->run(llvm::make_error<llvm::StringError>(
                    "unresolved target symbol: " + Name, llvm::inconvertibleErrorCode()));
                return;
            }
            Res[KV.first] = llvm::orc::ExecutorSymbolDef(
                llvm::orc::ExecutorAddr(It->second),
                llvm::JITSymbolFlags::Exported | llvm::JITSymbolFlags::Callable);
        }
        LC->run(std::move(Res));
    }

    llvm::Error notifyResolved(llvm::jitlink::LinkGraph& G) override {
        for (llvm::jitlink::Symbol* S : G.defined_symbols()) {
            if (S->hasName() && (*S->getName() == SessionMeta.entry_symbol ||
                                 *S->getName() == ("_" + SessionMeta.entry_symbol))) {
                SessionMeta.resolved_entry_addr = S->getAddress().getValue();
            }
        }
        if (llvm::jitlink::Section* EHF = llvm::jitlink::getEHFrameSection(G)) {
            llvm::jitlink::SectionRange R(*EHF);
            if (!R.empty()) {
                uint64_t Start = R.getFirstBlock()->getAddress().getValue();
                uint64_t End = R.getLastBlock()->getAddress().getValue() +
                               R.getLastBlock()->getSize();
                SessionMeta.eh_frame_addr = Start;
                SessionMeta.eh_frame_size = End - Start;
            }
        }
        if (SessionMeta.resolved_entry_addr == 0) {
            return llvm::make_error<llvm::StringError>(
                "entry symbol not found: " + SessionMeta.entry_symbol,
                llvm::inconvertibleErrorCode());
        }
        return llvm::Error::success();
    }

    void notifyFinalized(llvm::jitlink::JITLinkMemoryManager::FinalizedAlloc FA) override {
        FA.release();
    }

    llvm::jitlink::LinkGraphPassFunction getMarkLivePass(const llvm::Triple&) const override {
        return llvm::jitlink::markAllSymbolsLive;
    }

private:
    llvm::jitlink::JITLinkMemoryManager& MemMgr;
    const std::unordered_map<std::string, uint64_t>& RemoteSyms;
    BridgeHotpatchMeta& SessionMeta;
    llvm::Error& FinalErr;
};

Status run_jitlink_uds(const char* object_path, const char* uds_socket_path,
                       const char* entry_symbol, uint32_t slot_index, uint64_t addr_hint,
                       uint64_t* out_entry_addr, uint64_t* out_epoch, Error* error) {
    auto BufOrErr = llvm::MemoryBuffer::getFile(object_path);
    if (!BufOrErr)
        return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, "cannot open hotpatch object");
    auto SSP = std::make_shared<llvm::orc::SymbolStringPool>();
    auto GraphOrErr = llvm::jitlink::createLinkGraphFromObject((*BufOrErr)->getMemBufferRef(), SSP);
    if (!GraphOrErr)
        return fail(error, KOVA_LLVM_BRIDGE_EMIT_FAILED, llvm::toString(GraphOrErr.takeError()));

    int fd = ::socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0)
        return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, "socket(AF_UNIX) failed");
    sockaddr_un addr{};
    addr.sun_family = AF_UNIX;
    if (std::strlen(uds_socket_path) >= sizeof(addr.sun_path)) {
        ::close(fd);
        return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "UDS socket path too long");
    }
    std::memcpy(addr.sun_path, uds_socket_path, std::strlen(uds_socket_path));
    if (::connect(fd, reinterpret_cast<const sockaddr*>(&addr), sizeof(addr)) != 0) {
        ::close(fd);
        return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, "cannot connect to UDS hotpatch listener");
    }

    keel_hp_wire_hdr_t qhdr{KEEL_HP_MAGIC, KEEL_HP_OP_QUERY_SYMBOLS, 0, 0};
    uint32_t sym_count = 0;
    if (keel_hp_send_all(fd, &qhdr, sizeof(qhdr)) != 0 ||
        keel_hp_recv_all(fd, &sym_count, sizeof(sym_count)) != 0 || sym_count > 4096u) {
        ::close(fd);
        return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, "KLHP QUERY_SYMBOLS failed");
    }
    std::unordered_map<std::string, uint64_t> remote_syms;
    for (uint32_t i = 0; i < sym_count; ++i) {
        keel_hp_wire_export_t es{};
        if (keel_hp_recv_all(fd, &es, sizeof(es)) != 0) {
            ::close(fd);
            return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, "KLHP QUERY_SYMBOLS payload failed");
        }
        remote_syms[std::string(es.name, strnlen(es.name, sizeof(es.name)))] = es.addr;
    }

    BridgeHotpatchMeta meta;
    meta.slot_index = slot_index;
    meta.addr_hint = addr_hint;
    meta.entry_symbol = entry_symbol;
    BridgeUdsMemoryManager mem_mgr(fd, meta);
    llvm::Error link_err = llvm::Error::success();
    llvm::ErrorAsOutParameter eop(&link_err);
    auto ctx = std::make_unique<BridgeUdsJITLinkContext>(mem_mgr, remote_syms, meta, link_err);
    llvm::jitlink::link(std::move(*GraphOrErr), std::move(ctx));
    ::close(fd);

    if (link_err)
        return fail(error, KOVA_LLVM_BRIDGE_LINK_FAILED, llvm::toString(std::move(link_err)));
    if (out_entry_addr) *out_entry_addr = meta.resolved_entry_addr;
    if (out_epoch) *out_epoch = meta.active_epoch;
    return KOVA_LLVM_BRIDGE_OK;
}
#endif

#if defined(KOVA_LLVM_BRIDGE_HAS_ORC_JIT_RUN)
struct OrcJitChildError {
    Status status;
    char message[sizeof(Error::message)];
};

#if defined(__APPLE__)
void populate_macho_symtab(const std::string& dylib_path,
                           llvm::DenseMap<llvm::StringRef, uint64_t>& out) {
    char target_buf[PATH_MAX];
    std::string target_real =
        ::realpath(dylib_path.c_str(), target_buf) ? std::string(target_buf) : dylib_path;
    const uint32_t count = ::_dyld_image_count();
    for (uint32_t idx = count; idx > 0; --idx) {
        const uint32_t i = idx - 1;
        const char* img_name = ::_dyld_get_image_name(i);
        if (!img_name) continue;
        bool matched = (target_real == img_name);
        if (!matched) {
            char img_buf[PATH_MAX];
            if (::realpath(img_name, img_buf) && target_real == img_buf)
                matched = true;
        }
        if (!matched) continue;
        const auto* hdr = reinterpret_cast<const struct mach_header_64*>(::_dyld_get_image_header(i));
        if (!hdr || hdr->magic != MH_MAGIC_64) return;
        const intptr_t slide = ::_dyld_get_image_vmaddr_slide(i);
        const struct segment_command_64* linkedit_seg = nullptr;
        const struct symtab_command* symtab_cmd = nullptr;
        const uint8_t* cmd_ptr = reinterpret_cast<const uint8_t*>(hdr + 1);
        for (uint32_t c = 0; c < hdr->ncmds; ++c) {
            const auto* lc = reinterpret_cast<const struct load_command*>(cmd_ptr);
            if (lc->cmd == LC_SEGMENT_64) {
                const auto* seg = reinterpret_cast<const struct segment_command_64*>(cmd_ptr);
                if (std::strcmp(seg->segname, SEG_LINKEDIT) == 0)
                    linkedit_seg = seg;
            } else if (lc->cmd == LC_SYMTAB) {
                symtab_cmd = reinterpret_cast<const struct symtab_command*>(cmd_ptr);
            }
            cmd_ptr += lc->cmdsize;
        }
        if (!linkedit_seg || !symtab_cmd || symtab_cmd->nsyms == 0) return;
        const uintptr_t linkedit_base = static_cast<uintptr_t>(
            static_cast<intptr_t>(linkedit_seg->vmaddr) + slide -
            static_cast<intptr_t>(linkedit_seg->fileoff));
        const auto* syms = reinterpret_cast<const struct nlist_64*>(linkedit_base + symtab_cmd->symoff);
        const char* strtab = reinterpret_cast<const char*>(linkedit_base + symtab_cmd->stroff);
        out.reserve(symtab_cmd->nsyms / 2);
        for (uint32_t s = 0; s < symtab_cmd->nsyms; ++s) {
            const uint8_t ntype = syms[s].n_type;
            if ((ntype & N_STAB) != 0) continue;
            if ((ntype & N_TYPE) != N_SECT) continue;
            if ((ntype & (N_EXT | N_PEXT)) == 0) continue;
            if (syms[s].n_un.n_strx == 0 || syms[s].n_un.n_strx >= symtab_cmd->strsize) continue;
            const char* name = strtab + syms[s].n_un.n_strx;
            if (!*name) continue;
            const uint64_t addr = static_cast<uint64_t>(static_cast<intptr_t>(syms[s].n_value) + slide);
            out.try_emplace(llvm::StringRef(name), addr);
        }
        return;
    }
}
#endif

class OrcRuntimeDylibGenerator final : public llvm::orc::DefinitionGenerator {
public:
    OrcRuntimeDylibGenerator(void* dl_handle, char global_prefix,
                             llvm::DenseMap<llvm::StringRef, uint64_t> symtab)
        : dl_handle_(dl_handle), global_prefix_(global_prefix), symtab_(std::move(symtab)) {}

    static llvm::Expected<std::unique_ptr<OrcRuntimeDylibGenerator>>
    load(const std::string& dylib_path, char global_prefix) {
        void* handle = ::dlopen(dylib_path.c_str(), RTLD_LAZY | RTLD_LOCAL);
        if (!handle) {
            const char* err = ::dlerror();
            return llvm::make_error<llvm::StringError>(
                std::string("dlopen failed: ") + (err ? err : "unknown error"),
                llvm::inconvertibleErrorCode());
        }
        llvm::DenseMap<llvm::StringRef, uint64_t> symtab;
#if defined(__APPLE__)
        populate_macho_symtab(dylib_path, symtab);
#endif
        return std::make_unique<OrcRuntimeDylibGenerator>(handle, global_prefix, std::move(symtab));
    }

    llvm::Error tryToGenerate(llvm::orc::LookupState&, llvm::orc::LookupKind,
                              llvm::orc::JITDylib& jd, llvm::orc::JITDylibLookupFlags,
                              const llvm::orc::SymbolLookupSet& symbols) override {
        llvm::orc::SymbolMap found;
        for (const auto& kv : symbols) {
            llvm::StringRef mangled = *kv.first;
            llvm::StringRef unmangled = mangled;
            if (global_prefix_ != '\0' &&
                unmangled.starts_with(llvm::StringRef(&global_prefix_, 1)))
                unmangled = unmangled.drop_front(1);
            uint64_t addr = 0;
            if (void* sym = ::dlsym(dl_handle_, unmangled.str().c_str())) {
                addr = reinterpret_cast<uint64_t>(sym);
            } else {
                auto it = symtab_.find(mangled);
                if (it != symtab_.end())
                    addr = it->second;
            }
            if (addr != 0) {
                found[kv.first] = llvm::orc::ExecutorSymbolDef(
                    llvm::orc::ExecutorAddr(addr), llvm::JITSymbolFlags::Exported);
            }
        }
        if (found.empty())
            return llvm::Error::success();
        return jd.define(llvm::orc::absoluteSymbols(std::move(found)));
    }

private:
    void* dl_handle_;
    char global_prefix_;
    llvm::DenseMap<llvm::StringRef, uint64_t> symtab_;
};

bool orc_object_requires_native_link(llvm::MemoryBufferRef buf) {
    auto obj_or_err = llvm::object::ObjectFile::createObjectFile(buf);
    if (!obj_or_err) {
        llvm::consumeError(obj_or_err.takeError());
        return false;
    }
    const llvm::object::ObjectFile* obj = obj_or_err->get();
    if (const auto* macho = llvm::dyn_cast<llvm::object::MachOObjectFile>(obj)) {
        for (const auto& sec : macho->sections()) {
            const unsigned sec_type = macho->getSectionType(sec);
            // Mach-O thread-local section types: S_THREAD_LOCAL_REGULAR (0x11)
            // through S_THREAD_LOCAL_INIT_FUNCTION_POINTERS (0x15).
            if (sec_type >= 0x11u && sec_type <= 0x15u)
                return true;
        }
        // Isolated workers use runtime TLS even when the user object has no
        // TLS sections. Their arena cache teardown can crash in the forked
        // macOS JIT child. Use the driver's native executable fallback.
        for (const auto& symbol : macho->symbols()) {
            auto name = symbol.getName();
            if (!name) {
                llvm::consumeError(name.takeError());
                continue;
            }
            if (*name == "_keel_vthread_isolated_create")
                return true;
        }
        return false;
    }
    if (const auto* elf = llvm::dyn_cast<llvm::object::ELFObjectFileBase>(obj)) {
        for (const auto& sec : elf->sections()) {
            if ((llvm::object::ELFSectionRef(sec).getFlags() & llvm::ELF::SHF_TLS) != 0)
                return true;
        }
    }
    return false;
}

[[noreturn]] void orc_child_fail(int pipe_fd, Status status, llvm::StringRef message) noexcept {
    OrcJitChildError payload{};
    payload.status = status;
    const auto prefix = message.take_front(sizeof(payload.message) - 1);
    if (!prefix.empty())
        std::memcpy(payload.message, prefix.data(), prefix.size());
    payload.message[prefix.size()] = '\0';
    const char* ptr = reinterpret_cast<const char*>(&payload);
    size_t remaining = sizeof(payload);
    while (remaining > 0) {
        const ssize_t n = ::write(pipe_fd, ptr, remaining);
        if (n > 0) {
            ptr += n;
            remaining -= static_cast<size_t>(n);
        } else if (n < 0 && errno == EINTR) {
            continue;
        } else {
            break;
        }
    }
    ::close(pipe_fd);
    ::_exit(127);
}

Status run_orc_jit_objects(const char* const* object_paths, size_t object_count,
                           const char* runtime_dylib_path, int argc,
                           const char* const* argv, int* out_exit_code, Error* error) {
    std::vector<std::unique_ptr<llvm::MemoryBuffer>> buffers;
    buffers.reserve(object_count);
    for (size_t i = 0; i < object_count; ++i) {
        if (!nonempty(object_paths[i]))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "ORC JIT object path must be nonempty");
        auto buf_or_err = llvm::MemoryBuffer::getFile(object_paths[i]);
        if (!buf_or_err) {
            return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR,
                        "cannot open object " + std::string(object_paths[i]) + ": " +
                            buf_or_err.getError().message());
        }
        if (orc_object_requires_native_link((*buf_or_err)->getMemBufferRef())) {
            return fail(error, KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET,
                        "native linking required for TLS sections or macOS isolated workers");
        }
        buffers.push_back(std::move(*buf_or_err));
    }

    std::vector<std::string> dylib_paths;
    if (nonempty(runtime_dylib_path)) {
        llvm::SmallVector<llvm::StringRef, 4> parts;
        llvm::StringRef(runtime_dylib_path).split(parts, '\n', /*MaxSplit=*/-1, /*KeepEmpty=*/false);
        for (llvm::StringRef part : parts) {
            if (part.empty()) continue;
            if (!llvm::sys::fs::exists(part))
                return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR,
                            "cannot open runtime dylib: " + part.str());
            dylib_paths.push_back(part.str());
        }
    }

    std::fflush(nullptr);
    int err_pipe[2] = {-1, -1};
    if (::pipe(err_pipe) != 0)
        return fail(error, KOVA_LLVM_BRIDGE_INTERNAL_ERROR, "pipe() failed for ORC JIT child");

    const pid_t pid = ::fork();
    if (pid < 0) {
        ::close(err_pipe[0]);
        ::close(err_pipe[1]);
        return fail(error, KOVA_LLVM_BRIDGE_INTERNAL_ERROR, "fork() failed for ORC JIT child");
    }

    if (pid == 0) {
        ::close(err_pipe[0]);
        try {
            kova_llvm_bridge_internal::initialize_targets();
            auto jit_or_err = llvm::orc::LLJITBuilder().create();
            if (!jit_or_err)
                orc_child_fail(err_pipe[1], KOVA_LLVM_BRIDGE_INTERNAL_ERROR,
                               "LLJIT create failed: " + llvm::toString(jit_or_err.takeError()));
            auto jit = std::move(*jit_or_err);
            const char global_prefix = jit->getDataLayout().getGlobalPrefix();
            llvm::orc::JITDylib& main_jd = jit->getMainJITDylib();

            for (const std::string& dylib_path : dylib_paths) {
                auto gen_or_err = OrcRuntimeDylibGenerator::load(dylib_path, global_prefix);
                if (!gen_or_err)
                    orc_child_fail(err_pipe[1], KOVA_LLVM_BRIDGE_LINK_FAILED,
                                   "cannot load runtime dylib " + dylib_path + ": " +
                                       llvm::toString(gen_or_err.takeError()));
                main_jd.addGenerator(std::move(*gen_or_err));
            }

            if (!jit->getProcessSymbolsJITDylib()) {
                auto proc_or_err =
                    llvm::orc::DynamicLibrarySearchGenerator::GetForCurrentProcess(global_prefix);
                if (!proc_or_err)
                    orc_child_fail(err_pipe[1], KOVA_LLVM_BRIDGE_LINK_FAILED,
                                   "cannot attach process symbols: " +
                                       llvm::toString(proc_or_err.takeError()));
                main_jd.addGenerator(std::move(*proc_or_err));
            }

            for (auto& buf : buffers) {
                if (auto err = jit->addObjectFile(std::move(buf)))
                    orc_child_fail(err_pipe[1], KOVA_LLVM_BRIDGE_LINK_FAILED,
                                   "addObjectFile failed: " + llvm::toString(std::move(err)));
            }

            auto sym_or_err = jit->getExecutionSession().lookup(
                llvm::orc::makeJITDylibSearchOrder(
                    &main_jd, llvm::orc::JITDylibLookupFlags::MatchAllSymbols),
                jit->mangleAndIntern("main"));
            if (!sym_or_err)
                orc_child_fail(err_pipe[1], KOVA_LLVM_BRIDGE_LINK_FAILED,
                               "lookup(main) failed: " + llvm::toString(sym_or_err.takeError()));

            using MainFn = int (*)(int, char**);
            MainFn main_fn = sym_or_err->getAddress().toPtr<MainFn>();
            if (!main_fn)
                orc_child_fail(err_pipe[1], KOVA_LLVM_BRIDGE_LINK_FAILED,
                               "resolved main symbol is null");

            // Closing the error pipe signals the parent that JIT linking succeeded.
            ::close(err_pipe[1]);

            std::vector<char*> c_argv;
            char default_arg0[] = "program";
            if (argc > 0 && argv != nullptr) {
                c_argv.reserve(static_cast<size_t>(argc) + 1);
                for (int i = 0; i < argc; ++i)
                    c_argv.push_back(const_cast<char*>(argv[i] ? argv[i] : ""));
                c_argv.push_back(nullptr);
            } else {
                c_argv.push_back(default_arg0);
                c_argv.push_back(nullptr);
            }
            const int c_argc = static_cast<int>(c_argv.size()) - 1;
            const int rc = main_fn(c_argc, c_argv.data());
            std::fflush(nullptr);
            ::_exit(rc & 0xff);
        } catch (const std::exception& ex) {
            orc_child_fail(err_pipe[1], KOVA_LLVM_BRIDGE_INTERNAL_ERROR, ex.what());
        } catch (...) {
            orc_child_fail(err_pipe[1], KOVA_LLVM_BRIDGE_INTERNAL_ERROR,
                           "unexpected exception in ORC JIT child");
        }
    }

    ::close(err_pipe[1]);
    OrcJitChildError child_err{};
    char* dst = reinterpret_cast<char*>(&child_err);
    size_t received = 0;
    while (received < sizeof(child_err)) {
        const ssize_t n = ::read(err_pipe[0], dst + received, sizeof(child_err) - received);
        if (n > 0) {
            received += static_cast<size_t>(n);
        } else if (n < 0 && errno == EINTR) {
            continue;
        } else {
            break;
        }
    }
    ::close(err_pipe[0]);

    int wstatus = 0;
    pid_t waited = -1;
    do {
        waited = ::waitpid(pid, &wstatus, 0);
    } while (waited < 0 && errno == EINTR);

    if (received == sizeof(child_err)) {
        child_err.message[sizeof(child_err.message) - 1] = '\0';
        return fail(error, child_err.status, child_err.message);
    }
    if (waited < 0)
        return fail(error, KOVA_LLVM_BRIDGE_INTERNAL_ERROR, "waitpid() failed for ORC JIT child");

    if (WIFEXITED(wstatus)) {
        *out_exit_code = WEXITSTATUS(wstatus);
    } else if (WIFSIGNALED(wstatus)) {
        *out_exit_code = 128 + WTERMSIG(wstatus);
    } else {
        *out_exit_code = 1;
    }
    return KOVA_LLVM_BRIDGE_OK;
}
#endif

} // namespace

extern "C" Status kova_llvm_bridge_jitlink_hotpatch(
    const char* object_path, const char* uds_socket_path,
    const char* entry_symbol, uint32_t slot_index, uint64_t addr_hint,
    uint64_t* out_entry_addr, uint64_t* out_epoch, Error* error) {
    return call_bridge(error, [&]() -> Status {
        if (out_entry_addr) *out_entry_addr = 0;
        if (out_epoch) *out_epoch = 0;
        if (!nonempty(object_path) || !nonempty(uds_socket_path) || !nonempty(entry_symbol))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "invalid jitlink hotpatch argument");
#if defined(KOVA_LLVM_BRIDGE_HAS_JITLINK) && !defined(_WIN32)
        return run_jitlink_uds(object_path, uds_socket_path, entry_symbol,
                               slot_index, addr_hint, out_entry_addr, out_epoch, error);
#else
        char err_msg[512] = {0};
        const int32_t rc = keel_hp_relocate_object_uds(
            object_path, uds_socket_path, entry_symbol, slot_index, addr_hint,
            out_entry_addr, out_epoch, err_msg, sizeof(err_msg));
        if (rc != 0)
            return fail(error, rc, err_msg[0] ? err_msg : "UDS hotpatch object relocation failed");
        return KOVA_LLVM_BRIDGE_OK;
#endif
    });
}

extern "C" Status kova_llvm_bridge_jit_run_objects(
    const char* const* object_paths, size_t object_count,
    const char* runtime_dylib_path, int argc, const char* const* argv,
    int* out_exit_code, char* error_buf) {
    Error error{};
    const Status status = call_bridge(&error, [&]() -> Status {
        if (out_exit_code) *out_exit_code = 0;
        if (!object_paths || object_count == 0 || !out_exit_code || argc < 0 ||
            (argc > 0 && !argv))
            return fail(&error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT,
                        "invalid ORC JIT run arguments");
#if defined(KOVA_LLVM_BRIDGE_HAS_ORC_JIT_RUN)
        return run_orc_jit_objects(object_paths, object_count, runtime_dylib_path,
                                   argc, argv, out_exit_code, &error);
#else
        (void)runtime_dylib_path;
        return fail(&error, KOVA_LLVM_BRIDGE_UNAVAILABLE,
                    "ORC JIT execution path is unavailable on this host build");
#endif
    });
    if (error_buf) {
        const size_t len = std::strlen(error.message);
        std::memcpy(error_buf, error.message, len + 1);
    }
    return status;
}
