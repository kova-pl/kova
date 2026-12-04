// Host-side keelc dev bare-LLVMJITLink daemon (zero LLJIT, zero ExecutionSession, zero orc-rt).
// Relocates ELF/Mach-O/COFF .o files in host WorkingMem against target-process ExecutorAddrs
// reserved over AF_UNIX UDS, synthesizes 64-bit GOT/PLT jump islands, and commits W^X slabs.

#include "keel_hotpatch_rt.h"

#include "llvm/ExecutionEngine/JITLink/EHFrameSupport.h"
#include "llvm/ExecutionEngine/JITLink/JITLink.h"
#include "llvm/ExecutionEngine/JITLink/JITLinkMemoryManager.h"
#include "llvm/Support/Error.h"
#include "llvm/Support/InitLLVM.h"
#include "llvm/Support/MemoryBuffer.h"

#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <iostream>
#include <sstream>
#include <string>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#include <unordered_map>
#include <vector>

using namespace llvm;
using namespace llvm::jitlink;

namespace {

bool sendAll(int fd, const void *buf, size_t len) {
    const auto *p = static_cast<const uint8_t *>(buf);
    size_t sent = 0;
    while (sent < len) {
        ssize_t n = ::send(fd, p + sent, len - sent, MSG_NOSIGNAL);
        if (n <= 0) {
            if (n < 0 && errno == EINTR) continue;
            return false;
        }
        sent += static_cast<size_t>(n);
    }
    return true;
}

bool recvAll(int fd, void *buf, size_t len) {
    auto *p = static_cast<uint8_t *>(buf);
    size_t got = 0;
    while (got < len) {
        ssize_t n = ::recv(fd, p + got, len - got, 0);
        if (n <= 0) {
            if (n < 0 && errno == EINTR) continue;
            return false;
        }
        got += static_cast<size_t>(n);
    }
    return true;
}

struct PatchSessionMeta {
    uint32_t slot_index = 0;
    uint64_t addr_hint = 0;
    std::string entry_symbol;
    uint64_t resolved_entry_addr = 0;
    uint64_t eh_frame_addr = 0;
    uint64_t eh_frame_size = 0;
    uint64_t active_epoch = 0;
    uint32_t committed_slab_id = 0;
};

class OutOfProcessUdsMemoryManager : public JITLinkMemoryManager {
public:
    OutOfProcessUdsMemoryManager(int uds_fd, PatchSessionMeta &meta)
        : UdsFd(uds_fd), Meta(meta) {}

    void allocate(const JITLinkDylib *, LinkGraph &G,
                  OnAllocatedFunction OnAllocated) override {
        const uint64_t PageSize = 4096;
        BasicLayout BL(G);
        auto SizesOrErr = BL.getContiguousPageBasedLayoutSizes(PageSize);
        if (!SizesOrErr) {
            OnAllocated(SizesOrErr.takeError());
            return;
        }
        uint64_t TotalBytes = SizesOrErr->total();
        if (TotalBytes == 0) TotalBytes = PageSize;

        struct {
            uint64_t total_bytes;
            uint64_t page_size;
            uint64_t addr_hint;
        } ReserveReq{TotalBytes, PageSize, Meta.addr_hint};
        keel_hp_msg_hdr_t Hdr{KEEL_HP_MAGIC, KEEL_HP_OP_RESERVE_SLAB, 0, sizeof(ReserveReq)};
        if (!sendAll(UdsFd, &Hdr, sizeof(Hdr)) || !sendAll(UdsFd, &ReserveReq, sizeof(ReserveReq))) {
            OnAllocated(make_error<StringError>("UDS RESERVE_SLAB send failed", inconvertibleErrorCode()));
            return;
        }
        struct {
            uint32_t status;
            uint32_t slab_id;
            uint64_t remote_base;
        } ReserveResp{};
        if (!recvAll(UdsFd, &ReserveResp, sizeof(ReserveResp)) || ReserveResp.status != 0) {
            OnAllocated(make_error<StringError>("UDS RESERVE_SLAB rejected", inconvertibleErrorCode()));
            return;
        }

        // Allocate page-aligned local WorkingMem so WorkingMem and remote_base are congruent mod PageSize.
        void *LocalSlab = ::mmap(nullptr, static_cast<size_t>(TotalBytes),
                                 PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (LocalSlab == MAP_FAILED) {
            OnAllocated(make_error<StringError>("Local WorkingMem mmap failed", inconvertibleErrorCode()));
            return;
        }
        std::memset(LocalSlab, 0, static_cast<size_t>(TotalBytes));

        std::vector<keel_hp_seg_desc_t> SegDescs;
        uint64_t Offset = 0;
        for (auto &KV : BL.segments()) {
            const auto &AG = KV.first;
            auto &Seg = KV.second;
            uint64_t SegBytes = alignTo(Seg.ContentSize + Seg.ZeroFillSize, PageSize);
            if (SegBytes == 0) continue;

            Seg.WorkingMem = static_cast<char *>(LocalSlab) + Offset;
            Seg.Addr = orc::ExecutorAddr(ReserveResp.remote_base + Offset);

            uint32_t ProtKind = KEEL_HP_PROT_RO;
            auto Prot = AG.getMemProt();
            if ((Prot & orc::MemProt::Exec) != orc::MemProt::None) {
                ProtKind = KEEL_HP_PROT_RX;
            } else if ((Prot & orc::MemProt::Write) != orc::MemProt::None) {
                ProtKind = KEEL_HP_PROT_RW;
            }
            SegDescs.push_back(keel_hp_seg_desc_t{Offset, SegBytes, ProtKind, 0});
            Offset += SegBytes;
        }

        if (auto Err = BL.apply()) {
            ::munmap(LocalSlab, static_cast<size_t>(TotalBytes));
            OnAllocated(std::move(Err));
            return;
        }

        OnAllocated(std::make_unique<UdsInFlightAlloc>(
            UdsFd, Meta, ReserveResp.slab_id, ReserveResp.remote_base,
            LocalSlab, static_cast<size_t>(TotalBytes), std::move(SegDescs)));
    }

    void deallocate(std::vector<FinalizedAlloc> Allocs,
                    OnDeallocatedFunction OnDeallocated) override {
        for (auto &A : Allocs) {
            A.release();
        }
        OnDeallocated(Error::success());
    }

private:
    class UdsInFlightAlloc : public InFlightAlloc {
    public:
        UdsInFlightAlloc(int fd, PatchSessionMeta &meta, uint32_t slab_id,
                         uint64_t remote_base, void *local_slab, size_t total_bytes,
                         std::vector<keel_hp_seg_desc_t> segs)
            : UdsFd(fd), Meta(meta), SlabId(slab_id), RemoteBase(remote_base),
              LocalSlab(local_slab), TotalBytes(total_bytes), Segs(std::move(segs)) {}

        ~UdsInFlightAlloc() override {
            if (LocalSlab) {
                ::munmap(LocalSlab, TotalBytes);
                LocalSlab = nullptr;
            }
        }

        void abandon(OnAbandonedFunction OnAbandoned) override {
            if (LocalSlab) {
                ::munmap(LocalSlab, TotalBytes);
                LocalSlab = nullptr;
            }
            OnAbandoned(Error::success());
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
            } CommitMeta{
                SlabId,
                Meta.slot_index,
                Meta.resolved_entry_addr,
                Meta.eh_frame_addr,
                Meta.eh_frame_size,
                static_cast<uint32_t>(Segs.size()),
                0
            };

            uint32_t PayloadLen = static_cast<uint32_t>(
                sizeof(CommitMeta) + Segs.size() * sizeof(keel_hp_seg_desc_t) + TotalBytes);
            keel_hp_msg_hdr_t Hdr{KEEL_HP_MAGIC, KEEL_HP_OP_COMMIT_SLAB, 0, PayloadLen};

            bool ok = sendAll(UdsFd, &Hdr, sizeof(Hdr)) &&
                      sendAll(UdsFd, &CommitMeta, sizeof(CommitMeta)) &&
                      (Segs.empty() || sendAll(UdsFd, Segs.data(), Segs.size() * sizeof(keel_hp_seg_desc_t))) &&
                      sendAll(UdsFd, LocalSlab, TotalBytes);
            ::munmap(LocalSlab, TotalBytes);
            LocalSlab = nullptr;

            if (!ok) {
                OnFinalized(make_error<StringError>("UDS COMMIT_SLAB send failed", inconvertibleErrorCode()));
                return;
            }

            struct {
                uint32_t status;
                uint32_t pad;
                uint64_t active_epoch;
            } Ack{};
            if (!recvAll(UdsFd, &Ack, sizeof(Ack)) || Ack.status != 0) {
                OnFinalized(make_error<StringError>("UDS COMMIT_SLAB NACK", inconvertibleErrorCode()));
                return;
            }
            Meta.active_epoch = Ack.active_epoch;
            Meta.committed_slab_id = SlabId;
            OnFinalized(FinalizedAlloc(orc::ExecutorAddr(RemoteBase)));
        }

    private:
        int UdsFd;
        PatchSessionMeta &Meta;
        uint32_t SlabId;
        uint64_t RemoteBase;
        void *LocalSlab;
        size_t TotalBytes;
        std::vector<keel_hp_seg_desc_t> Segs;
    };

    int UdsFd;
    PatchSessionMeta &Meta;
};

class BareUdsJITLinkContext : public JITLinkContext {
public:
    BareUdsJITLinkContext(const JITLinkDylib *JD, JITLinkMemoryManager &MM,
                          const std::unordered_map<std::string, uint64_t> &RemoteSyms,
                          PatchSessionMeta &Meta, Error &OutErr)
        : JITLinkContext(JD), MemMgr(MM), Syms(RemoteSyms), SessionMeta(Meta), FinalErr(OutErr) {}

    JITLinkMemoryManager &getMemoryManager() override { return MemMgr; }

    void notifyFailed(Error Err) override {
        FinalErr = joinErrors(std::move(FinalErr), std::move(Err));
    }

    void lookup(const LookupMap &Symbols,
                std::unique_ptr<JITLinkAsyncLookupContinuation> LC) override {
        AsyncLookupResult Res;
        for (const auto &KV : Symbols) {
            std::string Name = (*KV.first).str();
            auto It = Syms.find(Name);
            if (It == Syms.end() && !Name.empty() && Name[0] == '_') {
                It = Syms.find(Name.substr(1));
            }
            if (It == Syms.end()) {
                LC->run(make_error<StringError>("Unresolved target symbol: " + Name,
                                                inconvertibleErrorCode()));
                return;
            }
            Res[KV.first] = orc::ExecutorSymbolDef(orc::ExecutorAddr(It->second),
                                                   JITSymbolFlags::Exported | JITSymbolFlags::Callable);
        }
        LC->run(std::move(Res));
    }

    Error notifyResolved(LinkGraph &G) override {
        for (Symbol *S : G.defined_symbols()) {
            if (S->hasName() && (*S->getName() == SessionMeta.entry_symbol ||
                                 *S->getName() == ("_" + SessionMeta.entry_symbol))) {
                SessionMeta.resolved_entry_addr = S->getAddress().getValue();
            }
        }
        if (Section *EHF = getEHFrameSection(G)) {
            SectionRange R(*EHF);
            if (!R.empty()) {
                uint64_t Start = R.getFirstBlock()->getAddress().getValue();
                uint64_t End = R.getLastBlock()->getAddress().getValue() + R.getLastBlock()->getSize();
                SessionMeta.eh_frame_addr = Start;
                SessionMeta.eh_frame_size = End - Start;
            }
        }
        if (SessionMeta.resolved_entry_addr == 0) {
            return make_error<StringError>("Entry symbol not found: " + SessionMeta.entry_symbol,
                                           inconvertibleErrorCode());
        }
        return Error::success();
    }

    void notifyFinalized(JITLinkMemoryManager::FinalizedAlloc FA) override {
        FA.release();
    }

    LinkGraphPassFunction getMarkLivePass(const Triple &) const override {
        return markAllSymbolsLive;
    }

private:
    JITLinkMemoryManager &MemMgr;
    const std::unordered_map<std::string, uint64_t> &Syms;
    PatchSessionMeta &SessionMeta;
    Error &FinalErr;
};

} // namespace

int main(int argc, char **argv) {
    InitLLVM X(argc, argv);
    if (argc < 2) {
        std::cerr << "usage: " << argv[0] << " <uds_socket_path>\n";
        return 2;
    }

    int fd = ::socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return 1;
    sockaddr_un addr{};
    addr.sun_family = AF_UNIX;
    std::strncpy(addr.sun_path, argv[1], sizeof(addr.sun_path) - 1);
    if (::connect(fd, reinterpret_cast<sockaddr *>(&addr), sizeof(addr)) != 0) {
        std::cerr << "connect failed\n";
        ::close(fd);
        return 1;
    }

    keel_hp_msg_hdr_t qhdr{KEEL_HP_MAGIC, KEEL_HP_OP_QUERY_SYMBOLS, 0, 0};
    uint32_t sym_count = 0;
    if (!sendAll(fd, &qhdr, sizeof(qhdr)) || !recvAll(fd, &sym_count, sizeof(sym_count))) {
        ::close(fd);
        return 1;
    }
    std::unordered_map<std::string, uint64_t> remote_syms;
    for (uint32_t i = 0; i < sym_count; ++i) {
        keel_hp_export_sym_t es{};
        if (!recvAll(fd, &es, sizeof(es))) {
            ::close(fd);
            return 1;
        }
        remote_syms[es.name] = es.addr;
    }

    auto ssp = std::make_shared<orc::SymbolStringPool>();
    std::cout << "DAEMON_READY exports=" << remote_syms.size() << std::endl;

    std::string line;
    while (std::getline(std::cin, line)) {
        if (line.empty()) continue;
        if (line == "QUIT") break;

        std::istringstream iss(line);
        std::string cmd, obj_path, entry_sym, hint_str;
        uint32_t slot_idx = 0;
        iss >> cmd >> obj_path >> entry_sym >> slot_idx >> hint_str;
        if (cmd == "HOLD_INFLIGHT") {
            struct { uint64_t total_bytes; uint64_t page_size; uint64_t addr_hint; } req{4096, 4096, 0};
            keel_hp_msg_hdr_t rhdr{KEEL_HP_MAGIC, KEEL_HP_OP_RESERVE_SLAB, 0, sizeof(req)};
            struct { uint32_t status; uint32_t slab_id; uint64_t remote_base; } resp{};
            sendAll(fd, &rhdr, sizeof(rhdr));
            sendAll(fd, &req, sizeof(req));
            recvAll(fd, &resp, sizeof(resp));
            std::cout << "INFLIGHT_HELD slab_id=" << resp.slab_id
                      << " remote_base=0x" << std::hex << resp.remote_base << std::dec << std::endl;
            continue;
        }
        if (cmd != "PATCH") continue;

        uint64_t addr_hint = std::strtoull(hint_str.c_str(), nullptr, 0);
        auto t0 = std::chrono::steady_clock::now();

        auto BufOrErr = MemoryBuffer::getFile(obj_path);
        if (!BufOrErr) {
            std::cout << "PATCH_ERR cannot_open_obj" << std::endl;
            continue;
        }

        auto GraphOrErr = createLinkGraphFromObject((*BufOrErr)->getMemBufferRef(), ssp);
        if (!GraphOrErr) {
            std::cout << "PATCH_ERR create_graph_failed: " << toString(GraphOrErr.takeError()) << std::endl;
            continue;
        }

        PatchSessionMeta meta;
        meta.slot_index = slot_idx;
        meta.addr_hint = addr_hint;
        meta.entry_symbol = entry_sym;

        OutOfProcessUdsMemoryManager mem_mgr(fd, meta);
        Error link_err = Error::success();
        ErrorAsOutParameter eop(&link_err);
        auto ctx = std::make_unique<BareUdsJITLinkContext>(nullptr, mem_mgr, remote_syms, meta, link_err);
        llvm::jitlink::link(std::move(*GraphOrErr), std::move(ctx));

        auto t1 = std::chrono::steady_clock::now();
        double us = std::chrono::duration<double, std::micro>(t1 - t0).count();

        if (link_err) {
            std::cout << "PATCH_ERR " << toString(std::move(link_err)) << std::endl;
        } else {
            std::cout << "PATCH_OK us=" << us
                      << " slab_id=" << meta.committed_slab_id
                      << " entry=0x" << std::hex << meta.resolved_entry_addr
                      << " eh_frame=0x" << meta.eh_frame_addr << std::dec
                      << " eh_size=" << meta.eh_frame_size
                      << " epoch=" << meta.active_epoch << std::endl;
        }
    }

    ::close(fd);
    return 0;
}
