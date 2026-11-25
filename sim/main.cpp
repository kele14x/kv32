#include "Vkv32_sim_top.h"
#include "verilated.h"
#include "kv32_config.h"

#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <memory>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <limits>
#include <optional>
#include <set>
#include <sstream>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

namespace {

void require(bool condition, const std::string& message) {
    if (!condition) throw std::runtime_error(message);
}

uint64_t number(const std::string& text) {
    require(!text.empty(), "empty integer");
    unsigned base = 10;
    size_t pos = 0;
    if (text.size() > 2 && text[0] == '0' && (text[1] == 'x' || text[1] == 'X')) {
        base = 16;
        pos = 2;
    }
    require(pos < text.size(), "invalid integer: " + text);
    uint64_t value = 0;
    for (; pos < text.size(); ++pos) {
        const char c = text[pos];
        const unsigned digit = c >= '0' && c <= '9' ? unsigned(c - '0') :
            c >= 'a' && c <= 'f' ? unsigned(c - 'a' + 10) :
            c >= 'A' && c <= 'F' ? unsigned(c - 'A' + 10) : 255;
        require(digit < base && value <= (UINT64_MAX - digit) / base,
                "invalid or overflowing integer: " + text);
        value = value * base + digit;
    }
    return value;
}

struct Options {
    std::string elf, trace, summary, fault;
    uint64_t seed = 1, max_cycles = 1000000;
    uint32_t req_stall = 0, rsp_stall = 0;
    std::optional<uint32_t> fault_addr;
    std::optional<uint64_t> reset_after_request;
};

Options parse(int argc, char** argv) {
    Options o;
    std::set<std::string> seen;
    for (int i = 1; i < argc; ++i) {
        const std::string key = argv[i];
        require(seen.insert(key).second, "duplicate option: " + key);
        require(i + 1 < argc, "missing value for " + key);
        const std::string value = argv[++i];
        require(!value.empty(), "empty value for " + key);
        if (key == "--elf") o.elf = value;
        else if (key == "--trace") o.trace = value;
        else if (key == "--summary") o.summary = value;
        else if (key == "--fault") {
            require(value == "fetch" || value == "load" || value == "store",
                    "--fault must be fetch, load, or store");
            o.fault = value;
        } else if (key == "--seed") o.seed = number(value);
        else if (key == "--max-cycles") {
            o.max_cycles = number(value);
            require(o.max_cycles > 0, "--max-cycles must be positive");
        } else if (key == "--reset-after-request") {
            o.reset_after_request = number(value);
            require(*o.reset_after_request > 0, "--reset-after-request must be positive");
        } else if (key == "--req-stall" || key == "--rsp-stall" || key == "--fault-addr") {
            const uint64_t n = number(value);
            require(n <= UINT32_MAX, key + " exceeds uint32");
            if (key == "--req-stall") o.req_stall = uint32_t(n);
            else if (key == "--rsp-stall") o.rsp_stall = uint32_t(n);
            else o.fault_addr = uint32_t(n);
        } else throw std::runtime_error("unknown option: " + key);
    }
    require(!o.elf.empty(), "--elf PATH is required");
    require(!o.fault_addr || !o.fault.empty(), "--fault-addr requires --fault");
    std::set<std::filesystem::path> paths;
    for (const auto& path : {o.elf, o.trace, o.summary}) {
        if (path.empty()) continue;
        require(paths.insert(std::filesystem::weakly_canonical(std::filesystem::absolute(path))).second,
                "ELF, trace, and summary paths must be distinct");
    }
    for (const auto& output : {o.trace, o.summary}) {
        if (!output.empty()) {
            require(!std::filesystem::exists(output) && !std::filesystem::is_symlink(output),
                    "output must not already exist: " + output);
        }
    }
    return o;
}

std::string quote(const std::string& text) {
    std::ostringstream out;
    out << '"';
    const char* hex = "0123456789abcdef";
    for (unsigned char c : text) {
        if (c == '"' || c == '\\') out << '\\' << char(c);
        else if (c < 32) out << "\\u00" << hex[c >> 4] << hex[c & 15];
        else out << char(c);
    }
    out << '"';
    return out.str();
}

bool ram_span(uint32_t address, uint64_t length) {
    const uint64_t begin = kv32::RAM_BASE;
    const uint64_t end = begin + kv32::RAM_BYTES;
    return uint64_t(address) >= begin && uint64_t(address) <= end &&
        length <= end - uint64_t(address);
}

uint32_t word(const std::vector<uint8_t>& ram, uint32_t address) {
    require(ram_span(address, 4), "word outside RAM");
    const size_t p = size_t(uint64_t(address) - kv32::RAM_BASE);
    return uint32_t(ram[p]) | uint32_t(ram[p + 1]) << 8 |
        uint32_t(ram[p + 2]) << 16 | uint32_t(ram[p + 3]) << 24;
}

std::vector<uint8_t> load_elf(const std::string& path) {
    require(kv32::RAM_BYTES >= 0x400 && (kv32::RAM_BASE & 3) == 0 &&
            (kv32::RAM_BYTES & 3) == 0 && uint64_t(kv32::RAM_BASE) + kv32::RAM_BYTES <= (uint64_t(1) << 32),
            "invalid generated RAM configuration");
    require((kv32::RESET_PC & 3) == 0 && ram_span(kv32::RESET_PC, 4) &&
            (kv32::MTVEC_RESET & 3) == 0 && ram_span(kv32::MTVEC_RESET, 4) &&
            (kv32::TEST_TOHOST & 3) == 0 && ram_span(kv32::TEST_TOHOST, 4) && kv32::CLOCK_HZ > 0,
            "invalid generated boot/test configuration");
    std::ifstream input(path, std::ios::binary | std::ios::ate);
    require(bool(input), "cannot open ELF: " + path);
    const auto length = input.tellg();
    // Bound allocation before parsing an untrusted local image. This harness is
    // for small bare-metal programs, not arbitrary debug-heavy executables.
    constexpr uint64_t max_elf_bytes = 16 * 1024 * 1024;
    require(length >= 52 && uint64_t(length) <= max_elf_bytes &&
            uint64_t(length) <= std::numeric_limits<size_t>::max() &&
            uint64_t(length) <= uint64_t(std::numeric_limits<std::streamsize>::max()),
            "ELF is truncated or exceeds the 16 MiB harness limit");
    std::vector<uint8_t> bytes(static_cast<size_t>(length));
    input.seekg(0);
    require(bool(input.read(reinterpret_cast<char*>(bytes.data()), std::streamsize(bytes.size()))),
            "cannot read complete ELF");
    const auto bounds = [&](uint64_t p, uint64_t n) {
        return p <= bytes.size() && n <= bytes.size() - p;
    };
    const auto u16 = [&](size_t p) -> uint16_t {
        require(bounds(p, 2), "truncated ELF field");
        return uint16_t(uint16_t(bytes[p]) | uint16_t(bytes[p + 1]) << 8);
    };
    const auto u32 = [&](size_t p) -> uint32_t {
        require(bounds(p, 4), "truncated ELF field");
        return uint32_t(bytes[p]) | uint32_t(bytes[p + 1]) << 8 |
            uint32_t(bytes[p + 2]) << 16 | uint32_t(bytes[p + 3]) << 24;
    };
    require(bytes[0] == 0x7f && bytes[1] == 'E' && bytes[2] == 'L' && bytes[3] == 'F',
            "invalid ELF magic");
    require(bytes[4] == 1 && bytes[5] == 1 && bytes[6] == 1,
            "ELF must be ELF32 little-endian version 1");
    require(u16(16) == 2 && u16(18) == 243 && u32(20) == 1,
            "ELF must be an executable for RISC-V");
    require(u32(24) == kv32::RESET_PC, "ELF entry must equal RESET_PC");
    require(u32(36) == 0, "unsupported RISC-V ELF flags (including compressed/float/RVE/TSO)");
    require(u16(40) == 52, "invalid ELF header size");
    const uint32_t phoff = u32(28), shoff = u32(32);
    const uint16_t phnum = u16(44), shnum = u16(48), shstr = u16(50);
    require(phnum > 0 && phnum != 0xffff && u16(42) == 32 && phoff >= 52 &&
            bounds(phoff, uint64_t(phnum) * 32), "invalid ELF program header table");
    if (shoff == 0) {
        require(shnum == 0 && shstr == 0 && (u16(46) == 0 || u16(46) == 40),
                "invalid absent ELF section table");
    } else {
        require(shoff >= 52 && shnum > 0 && shnum < 0xff00 && u16(46) == 40 &&
                shstr < shnum && bounds(shoff, uint64_t(shnum) * 40),
                "invalid ELF section table (extended numbering unsupported)");
        for (uint32_t i = 0; i < shnum; ++i) {
            const size_t p = size_t(shoff) + size_t(i) * 40;
            const uint32_t type = u32(p + 4), align = u32(p + 32);
            require(align == 0 || (align & (align - 1)) == 0, "invalid ELF section alignment");
            if (type != 0 && type != 8)
                require(bounds(u32(p + 16), u32(p + 20)), "ELF section outside file");
        }
    }
    struct Segment { uint32_t offset, address, filesz, memsz; };
    std::vector<Segment> segments;
    bool entry_loaded = false;
    for (uint32_t i = 0; i < phnum; ++i) {
        const size_t p = size_t(phoff) + size_t(i) * 32;
        const uint32_t type = u32(p), offset = u32(p + 4), vaddr = u32(p + 8);
        const uint32_t address = u32(p + 12), filesz = u32(p + 16), memsz = u32(p + 20);
        const uint32_t flags = u32(p + 24), align = u32(p + 28);
        require(type != 2 && type != 3, "dynamic/interpreted ELF is unsupported");
        if (type == 0) continue;
        require(bounds(offset, filesz), "ELF segment outside file");
        if (type != 1) continue;
        require(filesz <= memsz, "ELF PT_LOAD filesz exceeds memsz");
        require(vaddr == address, "ELF PT_LOAD virtual/physical addresses must match");
        require(ram_span(address, memsz), "ELF PT_LOAD outside RAM or overflowing");
        require((flags & ~7u) == 0, "invalid ELF PT_LOAD flags");
        require(align <= 1 || ((align & (align - 1)) == 0 &&
                (vaddr & (align - 1)) == (offset & (align - 1))), "invalid ELF PT_LOAD alignment");
        if ((flags & 1) && address <= kv32::RESET_PC &&
            uint64_t(kv32::RESET_PC) + 4 <= uint64_t(address) + filesz) entry_loaded = true;
        segments.push_back({offset, address, filesz, memsz});
    }
    require(!segments.empty() && entry_loaded, "RESET_PC must have four file-backed executable bytes");
    std::sort(segments.begin(), segments.end(), [](const Segment& a, const Segment& b) {
        return a.address < b.address;
    });
    uint64_t previous_end = 0;
    for (const auto& s : segments) {
        if (s.memsz == 0) continue;
        require(s.address >= previous_end, "overlapping ELF PT_LOAD segments");
        previous_end = uint64_t(s.address) + s.memsz;
    }
    std::vector<uint8_t> ram(kv32::RAM_BYTES, 0);
    for (const auto& s : segments) {
        const size_t p = size_t(uint64_t(s.address) - kv32::RAM_BASE);
        std::copy_n(bytes.begin() + s.offset, s.filesz, ram.begin() + p);
        std::fill(ram.begin() + p + s.filesz, ram.begin() + p + s.memsz, 0);
    }
    return ram;
}

struct Counters {
    uint64_t cycles = 0, retirements = 0, exceptions = 0, interrupts = 0;
    uint64_t accepted_requests = 0, completed_responses = 0, successful_stores = 0;
    uint64_t resets = 0, cancelled_requests = 0, faulted_requests = 0, error_responses = 0;
    uint64_t req_stall_cycles = 0, rsp_stall_cycles = 0, stallcycles = 0, outstanding_requests = 0;
    uint32_t tohost_value = 0;
};

class Random {
    uint64_t state_;
public:
    explicit Random(uint64_t seed) : state_(seed) {}
    uint64_t delay(uint32_t maximum) {
        state_ += UINT64_C(0x9e3779b97f4a7c15);
        uint64_t z = state_;
        z = (z ^ (z >> 30)) * UINT64_C(0xbf58476d1ce4e5b9);
        z = (z ^ (z >> 27)) * UINT64_C(0x94d049bb133111eb);
        z ^= z >> 31;
        return z % (uint64_t(maximum) + 1);
    }
};

struct Request {
    uint32_t addr, data;
    uint8_t strobe, size;
    bool write, instr;
    bool operator==(const Request& b) const {
        return addr == b.addr && data == b.data && strobe == b.strobe && size == b.size &&
            write == b.write && instr == b.instr;
    }
};

struct Pending {
    Request request;
    uint64_t accepted_cycle, delay;
    uint32_t data = 0;
    bool error = false;
};

struct Effect {
    Request request;
    uint32_t data, pc, tohost;
};

class Simulator {
    const Options& o_;
    Counters& c_;
    std::FILE* trace_;
    std::vector<uint8_t> ram_;
    Random random_;
    Vkv32_sim_top top_;
    std::optional<Request> held_;
    std::optional<Pending> pending_;
    std::optional<Effect> effect_;
    uint64_t request_delay_ = 0, order_ = 0, epoch_start_cycle_ = 0;
    bool reset_pending_ = false, fetched_ = false;
    uint32_t fetched_pc_ = 0, fetched_insn_ = 0;

    void evaluate() {
        top_.eval();
        require(!Verilated::gotFinish(), "RTL requested simulation termination");
    }

    void rising() {
        Verilated::timeInc(1);
        top_.clk = 1;
        ++c_.cycles;
        evaluate();
    }

    void falling() {
        Verilated::timeInc(1);
        top_.clk = 0;
    }

    Request request() const {
        return {uint32_t(top_.req_addr), uint32_t(top_.req_wdata), uint8_t(top_.req_wstrb),
                uint8_t(top_.req_size), bool(top_.req_write), bool(top_.req_instr)};
    }

    Pending accept(const Request& r) {
        Pending p{r, c_.cycles + 1, random_.delay(o_.rsp_stall), 0, false};
        const uint32_t width = r.size <= 2 ? 1u << r.size : 0;
        const uint32_t lane = r.addr & 3;
        const uint32_t mask = width ? ((1u << width) - 1) << lane : 0;
        p.error = !width || (r.addr & (width - 1)) != 0 || lane + width > 4 ||
            !ram_span(r.addr, width) || (r.instr && (r.write || r.size != 2)) ||
            (r.write ? r.strobe != mask : r.strobe != 0);
        const std::string kind = r.instr ? "fetch" : r.write ? "store" : "load";
        if (o_.fault == kind && (!o_.fault_addr || *o_.fault_addr == r.addr)) {
            p.error = true;
            ++c_.faulted_requests;
        }
        if (!p.error && !r.write) {
            const size_t offset = size_t(uint64_t(r.addr) - kv32::RAM_BASE);
            for (uint32_t i = 0; i < width; ++i)
                p.data |= uint32_t(ram_[offset + i]) << (8 * (lane + i));
        }
        ++c_.accepted_requests;
        c_.outstanding_requests = 1;
        if (o_.reset_after_request && c_.resets == 0 &&
            c_.accepted_requests == *o_.reset_after_request) reset_pending_ = true;
        return p;
    }

    void complete() {
        require(pending_.has_value(), "response without outstanding request");
        const Pending p = *pending_;
        require(c_.cycles + 1 > p.accepted_cycle, "zero-clock response latency");
        ++c_.completed_responses;
        if (p.error) ++c_.error_responses;
        else if (p.request.instr) {
            require(!fetched_, "instruction fetch before previous instruction event");
            fetched_ = true;
            fetched_pc_ = p.request.addr;
            fetched_insn_ = p.data;
        } else {
            require(fetched_ && !effect_, "data completion without a unique fetched instruction");
            const auto& r = p.request;
            uint32_t tohost = 0;
            if (r.write) {
                const uint32_t base = r.addr & ~3u;
                const size_t offset = size_t(uint64_t(base) - kv32::RAM_BASE);
                for (unsigned lane = 0; lane < 4; ++lane) {
                    if (r.strobe & (1u << lane)) ram_[offset + lane] = uint8_t(r.data >> (lane * 8));
                }
                ++c_.successful_stores;
                c_.tohost_value = word(ram_, kv32::TEST_TOHOST);
                if (base == kv32::TEST_TOHOST) tohost = c_.tohost_value;
            }
            effect_ = Effect{r, p.data, fetched_pc_, tohost};
        }
        pending_.reset();
        c_.outstanding_requests = 0;
    }

    void save_event() {
        if (!trace_) return;
        std::ostringstream out;
        out << "{\"cycle\":" << c_.cycles << ",\"epoch\":" << c_.resets
            << ",\"epoch_start_cycle\":" << epoch_start_cycle_;
#define KV32_FIELD(name) out << ",\"" #name "\":" << uint64_t(top_.name)
        KV32_FIELD(event_valid);
        KV32_FIELD(event_kind);
        KV32_FIELD(event_order);
        KV32_FIELD(event_pc_before);
        KV32_FIELD(event_pc_after);
        KV32_FIELD(event_insn_valid);
        KV32_FIELD(event_insn);
        KV32_FIELD(event_rs1_addr);
        KV32_FIELD(event_rs2_addr);
        KV32_FIELD(event_rs1_data);
        KV32_FIELD(event_rs2_data);
        KV32_FIELD(event_rd_write);
        KV32_FIELD(event_rd_addr);
        KV32_FIELD(event_rd_data);
        KV32_FIELD(event_mem_valid);
        KV32_FIELD(event_mem_kind);
        KV32_FIELD(event_mem_addr);
        KV32_FIELD(event_mem_rmask);
        KV32_FIELD(event_mem_wmask);
        KV32_FIELD(event_mem_rdata);
        KV32_FIELD(event_mem_wdata);
        KV32_FIELD(event_csr_valid);
        KV32_FIELD(event_csr_addr);
        KV32_FIELD(event_csr_read);
        KV32_FIELD(event_csr_write);
        KV32_FIELD(event_csr_rdata);
        KV32_FIELD(event_csr_wdata);
        KV32_FIELD(event_trap_cause);
        KV32_FIELD(event_trap_tval);
        KV32_FIELD(event_mstatus);
        KV32_FIELD(event_mepc);
        KV32_FIELD(event_mcause);
        KV32_FIELD(event_mtval);
#undef KV32_FIELD
        out << "}\n";
        require(std::fputs(out.str().c_str(), trace_) >= 0 && std::fflush(trace_) == 0,
                "cannot write event trace");
    }

    std::string event() {
        if (!top_.event_valid) return {};
        save_event();
        require(top_.event_order == order_++, "event_order is not contiguous in reset epoch");
        require(top_.event_kind <= 2, "invalid event_kind");
        require(!pending_, "architectural event while request outstanding");
        if (top_.event_kind == 0) ++c_.retirements;
        else if (top_.event_kind == 1) ++c_.exceptions;
        else ++c_.interrupts;
        if (top_.event_insn_valid) {
            require(fetched_ && top_.event_pc_before == fetched_pc_ && top_.event_insn == fetched_insn_,
                    "event does not match completed instruction fetch");
        } else require(!fetched_ && top_.event_kind != 0 && top_.event_insn == 0,
                       "invalid instruction validity in event");
        require(!top_.event_rd_write || (top_.event_kind == 0 && top_.event_rd_addr != 0),
                "trap/x0 attempted architectural GPR write");
        std::string outcome;
        if (effect_) {
            const auto& e = *effect_;
            const auto& r = e.request;
            require(top_.event_kind == 0 && top_.event_pc_before == e.pc && top_.event_mem_valid &&
                    top_.event_mem_addr == r.addr && top_.event_mem_kind == (r.write ? 2 : 1),
                    "successful data response did not retire its instruction");
            if (r.write) {
                require(top_.event_mem_wmask == r.strobe && top_.event_mem_wdata == r.data &&
                        top_.event_mem_rmask == 0, "retired store differs from committed bus effect");
            } else {
                const unsigned mask = ((1u << (1u << r.size)) - 1) << (r.addr & 3);
                require(top_.event_mem_rmask == mask && top_.event_mem_rdata == e.data &&
                        top_.event_mem_wmask == 0, "retired load differs from completed bus read");
            }
            if (e.tohost != 0) outcome = e.tohost == 1 ? "pass" : "fail";
            effect_.reset();
        } else require(top_.event_mem_rmask == 0 && top_.event_mem_wmask == 0,
                       "trace reports memory effects without successful data response");
        fetched_ = false;
        if (!outcome.empty() && o_.reset_after_request)
            require(c_.resets == 1, "program ended before requested midflight reset");
        return outcome;
    }

    bool reset(bool runtime) {
        if (runtime) {
            ++c_.resets;
            if (pending_) ++c_.cancelled_requests;
        }
        pending_.reset();
        held_.reset();
        effect_.reset();
        fetched_ = false;
        order_ = 0;
        c_.outstanding_requests = 0;
        reset_pending_ = false;
        top_.rst = 1;
        top_.req_ready = 0;
        top_.rsp_valid = 0;
        top_.rsp_rdata = 0;
        top_.rsp_error = 0;
        for (unsigned i = 0; i < 2; ++i) {
            if (c_.cycles == o_.max_cycles) return false;
            falling();
            evaluate();
            rising();
            require(!top_.req_valid && !top_.event_valid, "request/event asserted during reset");
        }
        // 仿真时钟元数据，供软件模型独立推导计数器；不读取 RTL 计数器。
        epoch_start_cycle_ = c_.cycles;
        return true;
    }

public:
    Simulator(const Options& o, Counters& c, std::FILE* trace, std::vector<uint8_t> ram)
        : o_(o), c_(c), trace_(trace), ram_(std::move(ram)), random_(o.seed) {
        c_.tohost_value = word(ram_, kv32::TEST_TOHOST);
    }
    ~Simulator() { top_.final(); }

    std::string run() {
        if (!reset(false)) return "timeout";
        while (c_.cycles < o_.max_cycles) {
            if (reset_pending_) {
                if (!reset(true)) return "timeout";
                continue;
            }
            falling();
            top_.rst = 0;
            top_.req_ready = 0;
            top_.rsp_valid = pending_ && pending_->delay == 0;
            top_.rsp_rdata = top_.rsp_valid ? pending_->data : 0;
            top_.rsp_error = top_.rsp_valid && pending_->error;
            evaluate();
            if (held_) require(top_.req_valid && request() == *held_, "request changed under backpressure");
            require(!pending_ || !top_.req_valid, "request replay/new request while outstanding");
            require(!effect_ || !top_.req_valid, "new request before completed data instruction retires");
            if (top_.req_valid && !held_) {
                held_ = request();
                request_delay_ = random_.delay(o_.req_stall);
            }
            if (held_ && !pending_) top_.req_ready = request_delay_ == 0;
            evaluate();
            if (held_) require(top_.req_valid && request() == *held_, "request depends on ready");
            require(bool(top_.rsp_ready) == pending_.has_value(), "rsp_ready must track response-wait state");
            const bool req_fire = top_.req_valid && top_.req_ready;
            const bool rsp_fire = top_.rsp_valid && top_.rsp_ready;
            require(!(req_fire && rsp_fire), "request and response on same edge");
            const bool req_wait = top_.req_valid && !top_.req_ready;
            const bool rsp_wait = pending_.has_value() && !rsp_fire;
            if (req_wait) { ++c_.req_stall_cycles; if (request_delay_) --request_delay_; }
            if (rsp_wait) { ++c_.rsp_stall_cycles; if (pending_->delay) --pending_->delay; }
            if (req_wait || rsp_wait) ++c_.stallcycles;
            if (rsp_fire) complete();
            if (req_fire) {
                require(!pending_ && held_, "invalid request handshake");
                pending_ = accept(*held_);
                held_.reset();
            }
            rising();
            const auto outcome = event();
            require(c_.accepted_requests == c_.completed_responses + c_.cancelled_requests +
                    c_.outstanding_requests, "bus accounting mismatch");
            if (!outcome.empty()) return outcome;
        }
        return "timeout";
    }
};

std::string summary(const Options& o, const Counters& c, const std::string& outcome,
                    const std::string& message, int status) {
    std::ostringstream out;
    out << "{\"schema_version\":1,\"outcome\":" << quote(outcome)
        << ",\"exit_status\":" << status << ",\"message\":" << quote(message)
        << ",\"elf\":" << quote(o.elf) << ",\"seed\":" << o.seed
        << ",\"max_cycles\":" << o.max_cycles << ",\"req_stall\":" << o.req_stall
        << ",\"rsp_stall\":" << o.rsp_stall << ",\"clock_hz\":" << kv32::CLOCK_HZ
        << ",\"test_tohost\":" << kv32::TEST_TOHOST << ",\"fault\":"
        << (o.fault.empty() ? "null" : quote(o.fault)) << ",\"fault_addr\":"
        << (o.fault_addr ? std::to_string(*o.fault_addr) : "null")
        << ",\"reset_after_request\":"
        << (o.reset_after_request ? std::to_string(*o.reset_after_request) : "null");
#define KV32_COUNT(name) out << ",\"" #name "\":" << c.name
    KV32_COUNT(cycles);
    KV32_COUNT(retirements);
    KV32_COUNT(exceptions);
    KV32_COUNT(interrupts);
    KV32_COUNT(accepted_requests);
    KV32_COUNT(completed_responses);
    KV32_COUNT(successful_stores);
    KV32_COUNT(resets);
    KV32_COUNT(cancelled_requests);
    KV32_COUNT(faulted_requests);
    KV32_COUNT(error_responses);
    KV32_COUNT(req_stall_cycles);
    KV32_COUNT(rsp_stall_cycles);
    KV32_COUNT(stallcycles);
    KV32_COUNT(outstanding_requests);
    KV32_COUNT(tohost_value);
#undef KV32_COUNT
    out << '}';
    return out.str();
}

}

int main(int argc, char** argv) {
    if (argc == 2 && std::string(argv[1]) == "--help") {
        std::cout << "Usage: kv32_sim --elf PATH [--seed N] [--max-cycles N] [--req-stall N] "
                     "[--rsp-stall N] [--trace PATH] [--summary PATH] [--fault fetch|load|store] "
                     "[--fault-addr N] [--reset-after-request N]\n"
                     "Integers: unsigned decimal or 0x hexadecimal. Defaults: seed=1, max-cycles=1000000, "
                     "stalls=0. Stall limits select 0..N extra clocks per transaction using SplitMix64.\n"
                     "TEST_TOHOST is the generated fixed RAM address, not an ELF symbol: 1=PASS, "
                     "other nonzero=FAIL, checked after the successful store retires.\n"
                      "ELF inputs are limited to 16 MiB. Output files must not already exist.\n"
                      "A fault without an address affects every request of that kind. Reset cancels "
                     "the Nth accepted request once before response; RAM survives.\n";
        return 0;
    }
    Options options;
    Counters counters;
    std::unique_ptr<std::FILE, decltype(&std::fclose)> trace(nullptr, &std::fclose);
    std::string outcome = "error", message;
    int status = 2;
    try {
        options = parse(argc, argv);
        if (!options.trace.empty()) {
            trace.reset(std::fopen(options.trace.c_str(), "wx"));
            require(bool(trace), "cannot create trace output (it must not already exist)");
        }
        auto ram = load_elf(options.elf);
        Verilated::commandArgs(argc, argv);
        Verilated::assertOn(true);
        Simulator simulator(options, counters, trace.get(), std::move(ram));
        outcome = simulator.run();
        status = outcome == "pass" ? 0 : outcome == "fail" ? 1 : 3;
        if (outcome == "timeout") message = "simulation watchdog expired";
        else if (outcome == "fail") message = "nonzero failing TEST_TOHOST store retired";
    } catch (const std::exception& e) {
        outcome = "error";
        message = e.what();
        status = 2;
    }
    std::string report = summary(options, counters, outcome, message, status);
    if (!options.summary.empty()) {
        std::unique_ptr<std::FILE, decltype(&std::fclose)> output(
            std::fopen(options.summary.c_str(), "wx"), &std::fclose);
        const std::string line = report + '\n';
        if (!output || std::fputs(line.c_str(), output.get()) < 0 || std::fflush(output.get()) != 0) {
            status = 2;
            outcome = "error";
            message = "cannot write summary output: " + options.summary;
            report = summary(options, counters, outcome, message, status);
        }
    }
    std::cout << report << '\n';
    if (status) std::cerr << message << '\n';
    return status;
}
