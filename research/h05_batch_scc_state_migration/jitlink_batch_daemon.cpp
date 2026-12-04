// Multi-object mutual-recursion SCC & state-projector bare-LLVMJITLink daemon (KOV-344 / H-05).
// Links N .o files simultaneously into a single contiguous slab using continuation-parking
// cross-graph lookup (zero ExecutionSession, zero LLJIT, zero ld -r subprocesses!).

#include "keel_hotpatch_rt_v2.h"

#include "llvm/ExecutionEngine/JITLink/EHFrameSupport.h"
#include "llvm/ExecutionEngine/JITLink/JITLink.h"
#include "llvm/ExecutionEngine/JITLink/JITLinkMemoryManager.h"
#include "llvm/Support/Error.h"
#include "llvm/Support/InitLLVM.h"
#include "llvm/Support/MemoryBuffer.h"

#include <chrono>
#include <cstdint>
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

bool txAll(int fd, const void *buf, size_t len) {
    const auto *p = static_cast<const uint8_t *>(buf);
    for (size_t s = 0; s < len;) {
        ssize_t n = ::send(fd, p + s, len - s, MSG_NOSIGNAL);
        if (n <= 0) {
            if (n < 0 && errno == EINTR) continue;
            return false;
        }
        s += static_cast<size_t>(n);
    }
    return true;
}

bool rxAll(int fd, void *buf, size_t len) {
    auto *p = static_cast<uint8_t *>(buf);
    for (size_t g = 0; g < len;) {
        ssize_t n = ::recv(fd, p + g, len - g, 0);
        if (n <= 0) {
            if (n < 0 && errno == EINTR) continue;
            return false;
        }
        g += static_cast<size_t>(n);
    }
    return true;
}

struct ParkedLookup {
    JITLinkContext::LookupMap Symbols;
    std::unique_ptr<JITLinkAsyncLookupContinuation> Continuation;
};

struct BatchArena {
    uint32_t slab_id = 0;
    uint64_t remote_base = 0;
    uint64_t total_bytes = 0;
    uint64_t cursor = 0;
    void *local_mem = nullptr;
    std::vector<keel_hp2_seg_desc_t> segs;
    std::vector<keel_hp2_eh_desc_t> ehs;
    std::unordered_map<std::string, uint64_t> symbol_addrs;
    std::vector<ParkedLookup> parked;

    ~BatchArena() {
        if (local_mem && total_bytes > 0) {
            ::munmap(local_mem, static_cast<size_t>(total_bytes));
        }
    }
};

class SharedSlabMemoryManager : public JITLinkMemoryManager {
public:
    explicit SharedSlabMemoryManager(BatchArena &arena) : Arena(arena) {}

    void allocate(const JITLinkDylib *, LinkGraph &G, OnAllocatedFunction OnAllocated) override {
        const uint64_t PageSize = 4096;
        BasicLayout BL(G);
        for (auto &KV : BL.segments()) {
            const auto &AG = KV.first;
            auto &Seg = KV.second;
            uint64_t SegBytes = alignTo(Seg.ContentSize + Seg.ZeroFillSize, PageSize);
            if (SegBytes == 0) continue;

            Seg.WorkingMem = static_cast<char *>(Arena.local_mem) + Arena.cursor;
            Seg.Addr = orc::ExecutorAddr(Arena.remote_base + Arena.cursor);

            uint32_t pk = KEEL_HP2_PROT_RO;
            auto Prot = AG.getMemProt();
            if ((Prot & orc::MemProt::Exec) != orc::MemProt::None) pk = KEEL_HP2_PROT_RX;
            else if ((Prot & orc::MemProt::Write) != orc::MemProt::None) pk = KEEL_HP2_PROT_RW;

            Arena.segs.push_back(keel_hp2_seg_desc_t{Arena.cursor, SegBytes, pk, 0});
            Arena.cursor += SegBytes;
        }
        if (auto Err = BL.apply()) {
            OnAllocated(std::move(Err));
            return;
        }
        // Record defined symbols immediately after layout so sibling .o graphs in the batch can resolve mutual calls!
        for (Symbol *S : G.defined_symbols()) {
            if (S->hasName()) {
                std::string N = (*S->getName()).str();
                Arena.symbol_addrs[N] = S->getAddress().getValue();
                if (!N.empty() && N[0] == '_') Arena.symbol_addrs[N.substr(1)] = S->getAddress().getValue();
            }
        }
        if (Section *EHF = getEHFrameSection(G)) {
            SectionRange R(*EHF);
            if (!R.empty()) {
                uint64_t Start = R.getFirstBlock()->getAddress().getValue();
                uint64_t End = R.getLastBlock()->getAddress().getValue() + R.getLastBlock()->getSize();
                Arena.ehs.push_back(keel_hp2_eh_desc_t{Start, End - Start});
            }
        }
        OnAllocated(std::make_unique<SliceAlloc>(Arena.remote_base));
    }

    void deallocate(std::vector<FinalizedAlloc> Allocs, OnDeallocatedFunction OnDeallocated) override {
        for (auto &A : Allocs) A.release();
        OnDeallocated(Error::success());
    }

private:
    class SliceAlloc : public InFlightAlloc {
    public:
        explicit SliceAlloc(uint64_t base) : Base(base) {}
        void abandon(OnAbandonedFunction OnAbandoned) override { OnAbandoned(Error::success()); }
        void finalize(OnFinalizedFunction OnFinalized) override {
            OnFinalized(FinalizedAlloc(orc::ExecutorAddr(Base)));
        }
    private:
        uint64_t Base;
    };

    BatchArena &Arena;
};

class BatchGraphContext : public JITLinkContext {
public:
    BatchGraphContext(JITLinkMemoryManager &MM, BatchArena &A, Error &OutErr)
        : JITLinkContext(nullptr), MemMgr(MM), Arena(A), ErrOut(OutErr) {}

    JITLinkMemoryManager &getMemoryManager() override { return MemMgr; }
    void notifyFailed(Error Err) override { ErrOut = joinErrors(std::move(ErrOut), std::move(Err)); }

    void lookup(const LookupMap &Symbols, std::unique_ptr<JITLinkAsyncLookupContinuation> LC) override {
        // Park external lookup until every .o in the SCC batch has completed layout!
        Arena.parked.push_back(ParkedLookup{Symbols, std::move(LC)});
    }

    Error notifyResolved(LinkGraph &) override { return Error::success(); }
    void notifyFinalized(JITLinkMemoryManager::FinalizedAlloc FA) override { FA.release(); }
    LinkGraphPassFunction getMarkLivePass(const Triple &) const override { return markAllSymbolsLive; }

private:
    JITLinkMemoryManager &MemMgr;
    BatchArena &Arena;
    Error &ErrOut;
};

} // namespace

int main(int argc, char **argv) {
    InitLLVM X(argc, argv);
    if (argc < 2) return 2;

    int fd = ::socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return 1;
    sockaddr_un addr{};
    addr.sun_family = AF_UNIX;
    std::strncpy(addr.sun_path, argv[1], sizeof(addr.sun_path) - 1);
    if (::connect(fd, reinterpret_cast<sockaddr *>(&addr), sizeof(addr)) != 0) return 1;

    keel_hp2_msg_hdr_t qhdr{KEEL_HP2_MAGIC, KEEL_HP2_OP_QUERY_SYMBOLS, 0, 0};
    uint32_t exp_cnt = 0;
    if (!txAll(fd, &qhdr, sizeof(qhdr)) || !rxAll(fd, &exp_cnt, sizeof(exp_cnt))) return 1;
    std::unordered_map<std::string, uint64_t> base_exports;
    for (uint32_t i = 0; i < exp_cnt; ++i) {
        keel_hp2_export_t e{};
        if (!rxAll(fd, &e, sizeof(e))) return 1;
        base_exports[e.name] = e.addr;
    }

    auto ssp = std::make_shared<orc::SymbolStringPool>();
    std::cout << "BATCH_DAEMON_READY exports=" << base_exports.size() << std::endl;

    std::string line;
    while (std::getline(std::cin, line)) {
        if (line.empty()) continue;
        if (line == "QUIT") break;

        // Format: <BATCH|NONATOMIC> <hint_hex> <proj_obj_or_NONE> <new_state_bytes> <num_objs> (<obj> <sym> <slot>)...
        std::istringstream iss(line);
        std::string mode, hint_s, proj_obj;
        uint64_t new_state_bytes = 0;
        size_t num_objs = 0;
        iss >> mode >> hint_s >> proj_obj >> new_state_bytes >> num_objs;
        uint64_t hint = std::strtoull(hint_s.c_str(), nullptr, 0);

        struct ObjSpec { std::string path; std::string sym; int32_t slot; };
        std::vector<ObjSpec> specs;
        for (size_t i = 0; i < num_objs; ++i) {
            ObjSpec s;
            iss >> s.path >> s.sym >> s.slot;
            specs.push_back(s);
        }
        if (proj_obj != "NONE") {
            specs.push_back(ObjSpec{proj_obj, "keel_state_projector", -1});
        }

        auto t0 = std::chrono::steady_clock::now();
        std::vector<std::unique_ptr<MemoryBuffer>> bufs;
        std::vector<std::unique_ptr<LinkGraph>> graphs;
        uint64_t est_pages_bytes = 0;
        bool parse_ok = true;

        for (const auto &sp : specs) {
            auto b = MemoryBuffer::getFile(sp.path);
            if (!b) { parse_ok = false; break; }
            auto g = createLinkGraphFromObject((*b)->getMemBufferRef(), ssp);
            if (!g) { consumeError(g.takeError()); parse_ok = false; break; }
            // Generously reserve 4 pages (16 KiB) per object to accommodate synthesized GOT/PLT stub blocks!
            BasicLayout probe(**g);
            auto sz = probe.getContiguousPageBasedLayoutSizes(4096);
            if (!sz) { consumeError(sz.takeError()); parse_ok = false; break; }
            est_pages_bytes += sz->total() + 8192;
            bufs.push_back(std::move(*b));
            graphs.push_back(std::move(*g));
        }
        if (!parse_ok || est_pages_bytes == 0) {
            std::cout << "BATCH_ERR parse_failed" << std::endl;
            continue;
        }

        struct { uint64_t total_bytes, page_size, addr_hint; } rreq{est_pages_bytes, 4096, hint};
        keel_hp2_msg_hdr_t rhdr{KEEL_HP2_MAGIC, KEEL_HP2_OP_RESERVE_SLAB, 0, sizeof(rreq)};
        struct { uint32_t status, slab_id; uint64_t remote_base; } rresp{};
        if (!txAll(fd, &rhdr, sizeof(rhdr)) || !txAll(fd, &rreq, sizeof(rreq)) ||
            !rxAll(fd, &rresp, sizeof(rresp)) || rresp.status != 0) {
            std::cout << "BATCH_ERR reserve_failed" << std::endl;
            continue;
        }

        BatchArena arena;
        arena.slab_id = rresp.slab_id;
        arena.remote_base = rresp.remote_base;
        arena.total_bytes = est_pages_bytes;
        arena.symbol_addrs = base_exports;
        arena.local_mem = ::mmap(nullptr, static_cast<size_t>(est_pages_bytes),
                                 PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        std::memset(arena.local_mem, 0, static_cast<size_t>(est_pages_bytes));

        SharedSlabMemoryManager mm(arena);
        Error link_err = Error::success();
        ErrorAsOutParameter eop(&link_err);

        // Phase 1: Start all graphs — allocates segments into shared slab & parks cross-object lookups!
        for (auto &g : graphs) {
            auto ctx = std::make_unique<BatchGraphContext>(mm, arena, link_err);
            llvm::jitlink::link(std::move(g), std::move(ctx));
        }

        // Phase 2: Resume all parked lookups now that every symbol across the SCC batch has its ExecutorAddr!
        auto parked = std::move(arena.parked);
        for (auto &pl : parked) {
            AsyncLookupResult res;
            bool missing = false;
            for (const auto &kv : pl.Symbols) {
                std::string nm = (*kv.first).str();
                auto it = arena.symbol_addrs.find(nm);
                if (it == arena.symbol_addrs.end() && !nm.empty() && nm[0] == '_') {
                    it = arena.symbol_addrs.find(nm.substr(1));
                }
                if (it == arena.symbol_addrs.end()) {
                    pl.Continuation->run(make_error<StringError>("Unresolved: " + nm, inconvertibleErrorCode()));
                    missing = true;
                    break;
                }
                res[kv.first] = orc::ExecutorSymbolDef(orc::ExecutorAddr(it->second),
                                                       JITSymbolFlags::Exported | JITSymbolFlags::Callable);
            }
            if (!missing) pl.Continuation->run(std::move(res));
        }

        if (link_err) {
            std::cout << "BATCH_ERR " << toString(std::move(link_err)) << std::endl;
            continue;
        }

        std::vector<keel_hp2_slot_bind_t> binds;
        uint64_t proj_addr = 0;
        for (const auto &sp : specs) {
            uint64_t addr = arena.symbol_addrs[sp.sym];
            if (sp.slot >= 0) {
                binds.push_back(keel_hp2_slot_bind_t{static_cast<uint32_t>(sp.slot), 0, addr});
            } else {
                proj_addr = addr;
            }
        }

        struct {
            uint32_t slab_id, num_segs, num_binds, num_ehs;
            uint64_t projector_addr, new_state_bytes;
        } cmeta{
            arena.slab_id,
            static_cast<uint32_t>(arena.segs.size()),
            static_cast<uint32_t>(binds.size()),
            static_cast<uint32_t>(arena.ehs.size()),
            proj_addr,
            new_state_bytes
        };
        uint16_t op = (mode == "NONATOMIC") ? KEEL_HP2_OP_NONATOMIC_CONTROL : KEEL_HP2_OP_COMMIT_BATCH;
        uint32_t plen = static_cast<uint32_t>(
            sizeof(cmeta) +
            arena.segs.size() * sizeof(keel_hp2_seg_desc_t) +
            binds.size() * sizeof(keel_hp2_slot_bind_t) +
            arena.ehs.size() * sizeof(keel_hp2_eh_desc_t) +
            arena.total_bytes);
        keel_hp2_msg_hdr_t chdr{KEEL_HP2_MAGIC, op, 0, plen};

        txAll(fd, &chdr, sizeof(chdr));
        txAll(fd, &cmeta, sizeof(cmeta));
        if (!arena.segs.empty()) txAll(fd, arena.segs.data(), arena.segs.size() * sizeof(keel_hp2_seg_desc_t));
        if (!binds.empty()) txAll(fd, binds.data(), binds.size() * sizeof(keel_hp2_slot_bind_t));
        if (!arena.ehs.empty()) txAll(fd, arena.ehs.data(), arena.ehs.size() * sizeof(keel_hp2_eh_desc_t));
        txAll(fd, arena.local_mem, static_cast<size_t>(arena.total_bytes));

        struct { uint32_t status, pad; uint64_t epoch; } ack{};
        rxAll(fd, &ack, sizeof(ack));
        auto t1 = std::chrono::steady_clock::now();
        double us = std::chrono::duration<double, std::micro>(t1 - t0).count();

        std::cout << "BATCH_OK us=" << us << " epoch=" << ack.epoch
                  << " binds=" << binds.size() << " proj=0x" << std::hex << proj_addr << std::dec << std::endl;
    }

    ::close(fd);
    return 0;
}
