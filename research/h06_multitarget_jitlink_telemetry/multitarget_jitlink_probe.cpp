// Cross-architecture out-of-process dual-address bare-LLVMJITLink verifier (KOV-376 / H-06).
// Relocates real ELF_x86_64, ELF_aarch64, MachO_arm64, MachO_x86_64, and COFF_x86_64 objects
// in host page-aligned WorkingMem against simulated target ExecutorAddrs > 42 TiB away,
// verifying automatic stub/GOT synthesis, COFF __ImageBase/.pdata invariants, and COFF_aarch64 fallback.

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
#include <string>
#include <sys/mman.h>
#include <unordered_map>
#include <vector>

using namespace llvm;
using namespace llvm::jitlink;

namespace {

struct ProbeResult {
    std::string graph_name;
    std::string triple_str;
    uint64_t total_slab_bytes = 0;
    uint64_t entry_remote_addr = 0;
    uint32_t section_count = 0;
    uint32_t defined_sym_count = 0;
    bool has_stub_or_got = false;
    bool has_unwind_info = false;
    uint32_t non_zero_code_bytes = 0;
};

class SimulatedRemoteMemoryManager : public JITLinkMemoryManager {
public:
    SimulatedRemoteMemoryManager(uint64_t remote_base, ProbeResult &res)
        : RemoteBase(remote_base), Res(res) {}

    void allocate(const JITLinkDylib *, LinkGraph &G, OnAllocatedFunction OnAllocated) override {
        const uint64_t PageSize = 4096;
        BasicLayout BL(G);
        auto Sizes = BL.getContiguousPageBasedLayoutSizes(PageSize);
        if (!Sizes) {
            OnAllocated(Sizes.takeError());
            return;
        }
        uint64_t Total = Sizes->total();
        if (Total == 0) Total = PageSize;
        Res.total_slab_bytes = Total;

        void *Local = ::mmap(nullptr, static_cast<size_t>(Total),
                             PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (Local == MAP_FAILED) {
            OnAllocated(make_error<StringError>("mmap failed", inconvertibleErrorCode()));
            return;
        }
        std::memset(Local, 0, static_cast<size_t>(Total));

        uint64_t Off = 0;
        for (auto &KV : BL.segments()) {
            auto &Seg = KV.second;
            uint64_t SegBytes = alignTo(Seg.ContentSize + Seg.ZeroFillSize, PageSize);
            if (SegBytes == 0) continue;
            Seg.WorkingMem = static_cast<char *>(Local) + Off;
            Seg.Addr = orc::ExecutorAddr(RemoteBase + Off);
            Off += SegBytes;
        }
        if (auto Err = BL.apply()) {
            ::munmap(Local, static_cast<size_t>(Total));
            OnAllocated(std::move(Err));
            return;
        }
        OnAllocated(std::make_unique<SimAlloc>(RemoteBase, Local, static_cast<size_t>(Total), Res));
    }

    void deallocate(std::vector<FinalizedAlloc> Allocs, OnDeallocatedFunction OnDeallocated) override {
        for (auto &A : Allocs) A.release();
        OnDeallocated(Error::success());
    }

private:
    class SimAlloc : public InFlightAlloc {
    public:
        SimAlloc(uint64_t rbase, void *lmem, size_t sz, ProbeResult &r)
            : RBase(rbase), LMem(lmem), Sz(sz), Res(r) {}
        ~SimAlloc() override {
            if (LMem) ::munmap(LMem, Sz);
        }
        void abandon(OnAbandonedFunction OnAbandoned) override { OnAbandoned(Error::success()); }
        void finalize(OnFinalizedFunction OnFinalized) override {
            const auto *bytes = static_cast<const uint8_t *>(LMem);
            uint32_t nz = 0;
            for (size_t i = 0; i < Sz; ++i) {
                if (bytes[i] != 0) nz++;
            }
            Res.non_zero_code_bytes = nz;
            ::munmap(LMem, Sz);
            LMem = nullptr;
            OnFinalized(FinalizedAlloc(orc::ExecutorAddr(RBase)));
        }
    private:
        uint64_t RBase;
        void *LMem;
        size_t Sz;
        ProbeResult &Res;
    };

    uint64_t RemoteBase;
    ProbeResult &Res;
};

class ProbeJITLinkContext : public JITLinkContext {
public:
    ProbeJITLinkContext(JITLinkMemoryManager &MM, const std::string &entry_sym,
                        uint64_t remote_base, uint64_t ext_helper_addr, ProbeResult &res, Error &err_out)
        : JITLinkContext(nullptr), MemMgr(MM), EntrySym(entry_sym),
          RBase(remote_base), ExtAddr(ext_helper_addr), Res(res), ErrOut(err_out) {}

    JITLinkMemoryManager &getMemoryManager() override { return MemMgr; }
    void notifyFailed(Error Err) override { ErrOut = joinErrors(std::move(ErrOut), std::move(Err)); }

    void lookup(const LookupMap &Symbols, std::unique_ptr<JITLinkAsyncLookupContinuation> LC) override {
        AsyncLookupResult Out;
        for (const auto &KV : Symbols) {
            std::string Name = (*KV.first).str();
            // Windows COFF .pdata RUNTIME_FUNCTION RVAs are 32-bit offsets relative to __ImageBase == RemoteSlabBase!
            uint64_t TargetAddr = (Name == "__ImageBase") ? RBase : ExtAddr;
            Out[KV.first] = orc::ExecutorSymbolDef(orc::ExecutorAddr(TargetAddr),
                                                   JITSymbolFlags::Exported | JITSymbolFlags::Callable);
        }
        LC->run(std::move(Out));
    }

    Error notifyResolved(LinkGraph &G) override {
        Res.graph_name = G.getName();
        Res.triple_str = G.getTargetTriple().str();
        uint32_t secs = 0;
        for (auto &Sec : G.sections()) {
            secs++;
            StringRef SN = Sec.getName();
            if (SN.contains("stub") || SN.contains("got") || SN.contains("GOT") || SN.contains("PLT")) {
                if (!Sec.blocks().empty()) Res.has_stub_or_got = true;
            }
            if (SN.contains("eh_frame") || SN.contains("pdata") || SN.contains("xdata") || SN.contains("unwind")) {
                if (!Sec.blocks().empty()) Res.has_unwind_info = true;
            }
        }
        Res.section_count = secs;

        uint32_t dsyms = 0;
        for (Symbol *S : G.defined_symbols()) {
            dsyms++;
            if (S->hasName()) {
                std::string N = (*S->getName()).str();
                if (N == EntrySym || N == ("_" + EntrySym)) {
                    Res.entry_remote_addr = S->getAddress().getValue();
                }
            }
        }
        Res.defined_sym_count = dsyms;
        return Error::success();
    }

    void notifyFinalized(JITLinkMemoryManager::FinalizedAlloc FA) override { FA.release(); }
    LinkGraphPassFunction getMarkLivePass(const Triple &) const override { return markAllSymbolsLive; }

private:
    JITLinkMemoryManager &MemMgr;
    std::string EntrySym;
    uint64_t RBase;
    uint64_t ExtAddr;
    ProbeResult &Res;
    Error &ErrOut;
};

} // namespace

int main(int argc, char **argv) {
    InitLLVM X(argc, argv);
    if (argc < 5) {
        std::cerr << "usage: " << argv[0] << " <obj> <entry_sym> <remote_slab_hex> <ext_fn_hex>\n";
        return 2;
    }
    std::string obj_path = argv[1];
    std::string entry_sym = argv[2];
    uint64_t remote_slab = std::strtoull(argv[3], nullptr, 0);
    uint64_t ext_addr = std::strtoull(argv[4], nullptr, 0);

    auto t0 = std::chrono::steady_clock::now();
    auto Buf = MemoryBuffer::getFile(obj_path);
    if (!Buf) {
        std::cout << "{\"status\":\"err_io\"}\n";
        return 1;
    }

    auto ssp = std::make_shared<orc::SymbolStringPool>();
    auto GraphOrErr = createLinkGraphFromObject((*Buf)->getMemBufferRef(), ssp);
    if (!GraphOrErr) {
        std::string msg = toString(GraphOrErr.takeError());
        std::cout << "{\"status\":\"fallback_required\",\"fallback_mode\":\"HOTPATCH_FALLBACK_DOUBLE_BUFFERED_DLL\",\"reason\":\""
                  << msg << "\"}\n";
        return 0;
    }

    ProbeResult res;
    SimulatedRemoteMemoryManager mm(remote_slab, res);
    Error link_err = Error::success();
    ErrorAsOutParameter eop(&link_err);
    auto ctx = std::make_unique<ProbeJITLinkContext>(mm, entry_sym, remote_slab, ext_addr, res, link_err);
    llvm::jitlink::link(std::move(*GraphOrErr), std::move(ctx));

    auto t1 = std::chrono::steady_clock::now();
    double us = std::chrono::duration<double, std::micro>(t1 - t0).count();

    if (link_err) {
        std::string msg = toString(std::move(link_err));
        std::cout << "{\"status\":\"link_error\",\"reason\":\"" << msg << "\"}\n";
        return 0;
    }

    std::cout << "{\"status\":\"jitlink_ok\""
              << ",\"triple\":\"" << res.triple_str << "\""
              << ",\"link_us\":" << us
              << ",\"slab_bytes\":" << res.total_slab_bytes
              << ",\"entry_addr\":\"0x" << std::hex << res.entry_remote_addr << std::dec << "\""
              << ",\"sections\":" << res.section_count
              << ",\"defined_syms\":" << res.defined_sym_count
              << ",\"has_stub_or_got\":" << (res.has_stub_or_got ? "true" : "false")
              << ",\"has_unwind_info\":" << (res.has_unwind_info ? "true" : "false")
              << ",\"non_zero_bytes\":" << res.non_zero_code_bytes
              << "}\n";
    return 0;
}
