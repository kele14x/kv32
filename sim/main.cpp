#include "Vkv32_sim_top.h"
#include "verilated.h"
#include "kv32_config.h"

#include <algorithm>
#include <array>
#include <climits>
#include <cstdint>
#include <cstdio>
#include <deque>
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

bool ram_span(uint32_t address, uint64_t length);

struct Options {
    std::string elf, trace, summary, fault;
    uint64_t seed = 1, max_cycles = 1000000, reset_cycles = 2;
    uint32_t req_stall = 0, rsp_stall = 0;
    bool bus_noise = false;
    std::optional<uint32_t> fault_addr;
    std::optional<uint64_t> reset_after_request, reset_at_cycle, irq_start, irq_end, rand_init;
    uint32_t tohost = kv32::TEST_TOHOST;
    std::optional<uint32_t> irq_ctrl;
};

Options parse(int argc, char** argv) {
    Options o;
    std::set<std::string> seen;
    for (int i = 1; i < argc; ++i) {
        const std::string key = argv[i];
        // Verilator runtime options are single tokens; Verilated::commandArgs consumes them.
        if (key.rfind("+verilator+", 0) == 0) continue;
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
        } else if (key == "--reset-at-cycle") {
            o.reset_at_cycle = number(value);
        } else if (key == "--rand-init") {
            o.rand_init = number(value);
            require(*o.rand_init > 0 && *o.rand_init <= uint64_t(INT_MAX),
                    "--rand-init seed must be in 1..INT_MAX");
        } else if (key == "--reset-cycles") {
            o.reset_cycles = number(value);
            require(o.reset_cycles >= 2 && o.reset_cycles <= 1000, "--reset-cycles must be in 2..1000");
        } else if (key == "--bus-noise") {
            require(value == "0" || value == "1", "--bus-noise must be 0 or 1");
            o.bus_noise = value == "1";
        } else if (key == "--irq-start") o.irq_start = number(value);
        else if (key == "--irq-end") o.irq_end = number(value);
        else if (key == "--tohost" || key == "--irq-ctrl") {
            const uint64_t n = number(value);
            require(n <= UINT32_MAX && (n & 3) == 0 && ram_span(uint32_t(n), 4),
                    key + " must be an aligned RAM word");
            if (key == "--tohost") o.tohost = uint32_t(n);
            else o.irq_ctrl = uint32_t(n);
        }
        else if (key == "--req-stall" || key == "--rsp-stall" || key == "--fault-addr") {
            const uint64_t n = number(value);
            require(n <= UINT32_MAX, key + " exceeds uint32");
            if (key == "--req-stall") o.req_stall = uint32_t(n);
            else if (key == "--rsp-stall") o.rsp_stall = uint32_t(n);
            else o.fault_addr = uint32_t(n);
        } else throw std::runtime_error("unknown option: " + key);
    }
    require(!o.elf.empty(), "--elf PATH is required");
    require(!o.fault_addr || !o.fault.empty(), "--fault-addr requires --fault");
    require(!(o.reset_after_request && o.reset_at_cycle),
            "--reset-after-request and --reset-at-cycle are mutually exclusive");
    require(!o.reset_at_cycle || *o.reset_at_cycle > o.reset_cycles,
            "--reset-at-cycle must follow the initial reset edges");
    require(o.irq_start.has_value() == o.irq_end.has_value(),
            "--irq-start and --irq-end must be specified together");
    require(!(o.irq_ctrl && o.irq_start), "--irq-ctrl and --irq-start/--irq-end are mutually exclusive");
    require(!o.irq_ctrl || *o.irq_ctrl != o.tohost, "--irq-ctrl must differ from the tohost word");
    if (o.irq_start) require(*o.irq_start > 0 && *o.irq_start < *o.irq_end,
                            "IRQ interval must satisfy 0 < start < end");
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
    require((u32(36) & ~1u) == 0, "unsupported RISC-V ELF flags (float/RVE/TSO)");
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
        const uint64_t file_end = uint64_t(address) + filesz;
        if ((flags & 1) && address <= kv32::RESET_PC && uint64_t(kv32::RESET_PC) + 2 <= file_end) {
            const uint16_t parcel = u16(size_t(offset) + (kv32::RESET_PC - address));
            if ((parcel & 3u) == 3u && (parcel & 0x1fu) != 0x1fu)
                require(uint64_t(kv32::RESET_PC) + 4 <= file_end,
                        "32-bit RESET_PC instruction must have four file-backed executable bytes");
            entry_loaded = true;
        }
        segments.push_back({offset, address, filesz, memsz});
    }
    require(!segments.empty() && entry_loaded, "RESET_PC must have two file-backed executable bytes");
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

struct UartWrite {
    uint8_t byte;
    uint64_t complete_cycle;
};

// Bench-observed state at a --reset-at-cycle edge. Counts come from the bus/event
// monitor, never from RTL internals; the oracle replays the same stimulus point.
struct ResetPoint {
    uint64_t cycle = 0, events = 0, accepted = 0, completed = 0, epoch_start_cycle = 0;
    uint64_t fetch_accept_cycle = 0, mem_accept_cycle = 0, mem_complete_cycle = 0;
    uint64_t mem_write_accept_cycle = 0, mem_write_complete_cycle = 0;
    uint64_t data_accepted = 0, data_completed = 0, data_errors = 0;
    std::string state;
    bool uart_active = false;
};

struct Counters {
    uint64_t cycles = 0, retirements = 0, exceptions = 0, interrupts = 0;
    uint64_t accepted_requests = 0, completed_responses = 0, successful_stores = 0;
    uint64_t resets = 0, cancelled_requests = 0, faulted_requests = 0, error_responses = 0;
    uint64_t fetch_accepted_requests = 0, fetch_completed_responses = 0, fetch_cancelled_requests = 0;
    uint64_t fetch_faulted_requests = 0, fetch_error_responses = 0;
    uint64_t req_stall_cycles = 0, rsp_stall_cycles = 0, stallcycles = 0, outstanding_requests = 0;
    uint64_t uart_completed_frames = 0, uart_frame_errors = 0, uart_aborted_frames = 0;
    std::vector<uint8_t> uart_tx_bytes, uart_decoded_bytes;
    std::vector<uint64_t> uart_frame_starts;
    std::vector<UartWrite> uart_writes;
    std::optional<ResetPoint> reset_point;
    bool uart_pending = false;
    uint32_t tohost_value = 0;
};

class UartDecoder {
    Counters& c_;
    bool previous_ = true, active_ = false, bad_ = false, level_ = true;
    uint64_t start_cycle_ = 0;
    uint8_t byte_ = 0;

    void check(bool valid) {
        if (!valid && !bad_) {
            bad_ = true;
            ++c_.uart_frame_errors;
        }
    }

public:
    explicit UartDecoder(Counters& c) : c_(c) {
        static_assert(kv32::UART_DIV >= 2, "UART divider must permit mid-bit sampling");
    }

    void sample(bool tx, bool reset, uint64_t cycle) {
        constexpr uint64_t bit_cycles = kv32::UART_DIV;
        constexpr uint64_t midpoint = bit_cycles / 2;
        if (reset) {
            if (active_) ++c_.uart_aborted_frames;
            active_ = false;
            bad_ = false;
            start_cycle_ = 0;
            byte_ = 0;
            previous_ = tx;
            c_.uart_pending = false;
            require(tx, "UART output is not idle during reset");
            return;
        }
        if (active_) {
            const uint64_t age = cycle - start_cycle_;
            // Check every cycle: sample the level on each bit period's first cycle and
            // require it to remain stable for the rest, ensuring clock-accurate bit boundaries.
            if (age < 10 * bit_cycles) {
                if (age % bit_cycles == 0) level_ = tx;
                else check(tx == level_);
            }
            if (age == midpoint) check(!tx);
            for (unsigned bit = 0; bit < 8; ++bit) {
                if (age == (bit + 1) * bit_cycles + midpoint && tx)
                    byte_ |= uint8_t(1u << bit);
            }
            if (age == 9 * bit_cycles + midpoint) check(tx);
            if (age == 10 * bit_cycles) {
                ++c_.uart_completed_frames;
                if (!bad_) {
                    c_.uart_decoded_bytes.push_back(byte_);
                    c_.uart_frame_starts.push_back(start_cycle_);
                }
                active_ = false;
            }
        }
        if (!active_ && previous_ && !tx) {
            active_ = true;
            bad_ = false;
            level_ = false;
            start_cycle_ = cycle;
            byte_ = 0;
        }
        previous_ = tx;
        c_.uart_pending = active_;
    }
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

uint32_t width(const Request& r) {
    return r.size <= 2 ? 1u << r.size : 0;
}

bool is_ram(const Request& r) {
    return width(r) != 0 && ram_span(r.addr, width(r));
}

bool permitted(const Request& r) {
    const uint32_t bytes = width(r), lane = r.addr & 3;
    if (!bytes || (r.addr & (bytes - 1)) || lane + bytes > 4 ||
        (r.instr && (r.write || r.size != 1))) return false;
    const uint32_t mask = ((1u << bytes) - 1) << lane;
    if (r.write ? r.strobe != mask : r.strobe != 0) return false;
    if (is_ram(r)) return true;
    if (r.instr) return false;
    if (r.size == 2 && (r.addr == kv32::MSIP_ADDR ||
        r.addr == kv32::MTIMECMP_ADDR || uint64_t(r.addr) == uint64_t(kv32::MTIMECMP_ADDR) + 4 ||
        r.addr == kv32::MTIME_ADDR || uint64_t(r.addr) == uint64_t(kv32::MTIME_ADDR) + 4)) return true;
    if (r.addr == kv32::UART_TX_ADDR) return r.write && (r.size == 0 || r.size == 2);
    return r.addr == kv32::UART_STATUS_ADDR && !r.write && r.size == 2;
}

struct Response {
    uint32_t data;
    bool error;
    bool operator==(const Response& b) const {
        return data == b.data && error == b.error;
    }
};

struct PendingRAM {
    Request request;
    uint64_t accepted_cycle, delay;
    uint32_t data = 0;
    bool error = false;
};

struct MonPending {
    Request request;
    uint64_t accepted_cycle;
    bool ram;
};

struct Effect {
    Request request;
    uint32_t data, pc, tohost;
};

enum class AtomicKind { None, Invalid, LR, SC, AMO };
enum class DataPhase { None, FirstPending, AMOReadComplete, AMOWritePending, Complete };

AtomicKind atomic_kind(uint32_t insn) {
    if ((insn & 0x7f) != 0x2f) return AtomicKind::None;
    if (((insn >> 12) & 7) != 2) return AtomicKind::Invalid;
    switch (insn >> 27) {
    case 0x02: return ((insn >> 20) & 31) == 0 ? AtomicKind::LR : AtomicKind::Invalid;
    case 0x03: return AtomicKind::SC;
    case 0x00: case 0x01: case 0x04: case 0x08: case 0x0c:
    case 0x10: case 0x14: case 0x18: case 0x1c: return AtomicKind::AMO;
    default: return AtomicKind::Invalid;
    }
}

uint32_t selected_bytes(uint32_t data, unsigned mask) {
    uint32_t result = 0;
    for (unsigned i = 0; i < 4; ++i)
        if (mask & (1u << i)) result |= data & (0xffu << (8 * i));
    return result;
}

bool reserved_compressed(uint32_t raw) {
    if ((raw & 0xffe3) == 0) return true;  // C.ADDI4SPN with zero immediate.
    const unsigned rd = (raw >> 7) & 31;
    return ((raw & 0xe003) == 0x4002 && rd == 0) ||  // C.LWSP x0
           raw == 0x8002 ||  // C.JR x0
           ((raw & 0xef83) == 0x6101 && (raw & 0x107c) == 0);  // zero C.ADDI16SP
}

struct ScalarLoad {
    unsigned rs1, rd, size;
    uint32_t offset;
    bool sign;
};

std::optional<ScalarLoad> scalar_load(uint32_t raw) {
    if ((raw & 3) == 3) {
        const unsigned f3 = (raw >> 12) & 7;
        if ((raw & 0x7f) == 3 && (f3 <= 2 || f3 == 4 || f3 == 5)) {
            const uint32_t imm = raw >> 20;
            return ScalarLoad{(raw >> 15) & 31, (raw >> 7) & 31, f3 & 3,
                              (imm ^ 0x800u) - 0x800u, f3 < 4};
        }
    } else if ((raw & 0xe003) == 0x4000) {  // C.LW
        return ScalarLoad{8 + ((raw >> 7) & 7), 8 + ((raw >> 2) & 7), 2,
                          ((raw >> 4) & 4) | ((raw >> 7) & 0x38) | ((raw << 1) & 0x40), false};
    } else if ((raw & 0xe003) == 0x4002 && ((raw >> 7) & 31)) {  // C.LWSP
        return ScalarLoad{2, (raw >> 7) & 31, 2,
                          ((raw >> 2) & 0x1c) | ((raw >> 7) & 0x20) | ((raw << 4) & 0xc0), false};
    }
    return std::nullopt;
}

class Simulator {
    const Options& o_;
    Counters& c_;
    std::FILE* trace_;
    std::vector<uint8_t> ram_;
    Random random_;
    Random noise_;  // Separate random source: noise leaves the stall sequence unchanged for cycle-by-cycle comparison with noise-free runs.
    UartDecoder uart_;
    Vkv32_sim_top top_;
    std::optional<Request> ram_held_, mon_held_;
    std::optional<Response> ram_rsp_held_, mon_rsp_held_;
    std::optional<PendingRAM> pending_RAM_;
    std::optional<MonPending> mon_pending_;
    std::optional<Effect> effect_, amo_read_;
    std::optional<Request> data_request_;
    AtomicKind atomic_ = AtomicKind::None;
    DataPhase data_phase_ = DataPhase::None;
    uint64_t request_delay_ = 0, order_ = 0, epoch_start_cycle_ = 0;
    uint64_t fetch_accept_cycle_ = 0, mem_accept_cycle_ = 0, mem_complete_cycle_ = 0;
    uint64_t mem_write_accept_cycle_ = 0, mem_write_complete_cycle_ = 0;
    bool reset_pending_ = false, fetched_ = false, response_error_ = false, irq_level_ = false;
    uint32_t fetched_pc_ = 0, fetched_insn_ = 0;
    std::array<uint32_t, 32> committed_gprs_{};
    std::optional<ScalarLoad> load_;
    uint32_t load_addr_ = 0;
    bool reserved_compressed_ = false;
    struct ParcelInstruction {
        uint32_t pc, raw, tval;
        uint64_t first_edge;
        unsigned cause;
    };
    struct FetchedInstruction {
        ParcelInstruction parcel;
        uint32_t expanded;
    };
    std::deque<ParcelInstruction> fetch_queue_;
    std::optional<ParcelInstruction> first_half_, commit_fetch_fault_;
    std::optional<FetchedInstruction> ex_slot_;
    std::optional<uint32_t> ifu_pending_;
    uint32_t next_fetch_ = kv32::RESET_PC, arch_pc_ = kv32::RESET_PC;
    bool discard_fetch_ = false, fetch_stopped_ = false, memory_authorized_ = false;
    uint64_t ex_accept_cycle_ = 0, mem_present_cycle_ = 0;

    void check_pipeline_input(uint64_t edge) {
        if (top_.pipe_ex_cm) {
            require(ex_slot_ && !ex_accept_cycle_ && !top_.pipe_flush && !top_.pipe_trap && !top_.pipe_retire,
                    "EX/CM accepted out of order, on retirement or during flush");
            const auto instruction = *ex_slot_;
            const auto& p = instruction.parcel;
            require(p.pc == arch_pc_ && p.pc == top_.pipe_ex_pc && p.raw == top_.pipe_ex_raw &&
                    (p.cause != 1) == bool(top_.pipe_ex_insn_valid), "EX/CM lost dynamic instruction identity");
            ex_accept_cycle_ = edge;
            fetched_ = p.cause != 1;
            fetched_pc_ = p.pc;
            fetched_insn_ = p.raw;
            fetch_accept_cycle_ = p.first_edge;
            if (!fetched_) commit_fetch_fault_ = p;
            reserved_compressed_ = p.cause == 2 && (p.raw & 3) != 3;
            load_ = !p.cause ? scalar_load(p.raw) : std::nullopt;
            if (load_) load_addr_ = committed_gprs_[load_->rs1] + load_->offset;
            atomic_ = fetched_ ? atomic_kind(p.raw) : AtomicKind::None;
            const unsigned opcode = instruction.expanded & 127;
            const unsigned f3 = (instruction.expanded >> 12) & 7;
            memory_authorized_ = fetched_ && !p.cause &&
                ((opcode == 3 && (f3 <= 2 || f3 == 4 || f3 == 5)) ||
                 (opcode == 0x23 && f3 <= 2) ||
                 (opcode == 0x2f && atomic_ != AtomicKind::Invalid && atomic_ != AtomicKind::None));
            require(bool(top_.pipe_memory) == memory_authorized_, "EX/CM memory authorization disagrees with encoding");
            ex_slot_.reset();
        }
        if (top_.pipe_if_ex) {
            require(!top_.pipe_redirect && !ex_slot_ && !fetch_queue_.empty(), "IF/EX delivered wrong-path or unqueued instruction");
            const auto p = fetch_queue_.front();
            fetch_queue_.pop_front();
            require(p.pc == top_.pipe_if_pc && p.raw == top_.pipe_if_raw &&
                    (p.cause != 1) == bool(top_.pipe_if_insn_valid), "IF/EX does not match accepted halfword(s)");
            require(!p.cause || (p.cause == top_.pipe_if_cause && p.tval == top_.pipe_if_tval),
                    "IF/EX fault lost cause or address");
            require((p.raw & 3) != 3 || p.cause || p.raw == top_.pipe_if_word,
                    "32-bit IF/EX instruction differs from assembled raw word");
            // The standalone exhaustive decompressor test independently checks the expanded instruction.
            ex_slot_ = FetchedInstruction{p, top_.pipe_if_word};
        }
        if (top_.pipe_redirect) {
            require(!top_.pipe_if_req && !top_.pipe_if_pma_fault &&
                    (top_.pipe_flush || top_.pipe_ex_cm), "redirect did not suppress new fetch work");
            discard_fetch_ = ifu_pending_.has_value();
            next_fetch_ = top_.pipe_redirect_pc;
            fetch_queue_.clear();
            first_half_.reset();
            fetch_stopped_ = false;
            if (top_.pipe_flush) ex_slot_.reset();
        }
        if (top_.pipe_if_pma_fault) {
            const uint32_t address = top_.pipe_if_pma_addr;
            require(!ifu_pending_ && !fetch_stopped_ && address == next_fetch_ && !ram_span(address, 2),
                    "unexpected local fetch PMA fault");
            fetch_fault(address, first_half_ ? first_half_->first_edge : 0);
        }
    }

    void fetch_fault(uint32_t address, uint64_t first_edge) {
        fetch_queue_.push_back({first_half_ ? first_half_->pc : address, 0, address, first_edge, 1});
        first_half_.reset();
        fetch_stopped_ = true;
    }

    void fetch_response(const MonPending& pending, const Response& response) {
        const uint32_t address = pending.request.addr;
        require(ifu_pending_ && *ifu_pending_ == address, "response does not match IFU request register");
        ifu_pending_.reset();
        if (discard_fetch_) {
            discard_fetch_ = false;
            return;
        }
        const uint64_t first_edge = first_half_ ? first_half_->first_edge : pending.accepted_cycle;
        if (response.error) {
            fetch_fault(address, first_edge);
            return;
        }
        const uint32_t half = (response.data >> (8 * (address & 3))) & 0xffff;
        if (first_half_) {
            require(address == first_half_->pc + 2u, "non-consecutive halfwords in 32-bit fetch");
            fetch_queue_.push_back({first_half_->pc, first_half_->raw | (half << 16), 0, first_edge, 0});
            first_half_.reset();
        } else if ((half & 3) == 3 && (half & 0x1f) != 0x1f) {
            first_half_ = ParcelInstruction{address, half, 0, first_edge, 0};
        } else {
            const bool illegal = (half & 3) == 3 || reserved_compressed(half);
            fetch_queue_.push_back({address, half, 0, first_edge, illegal ? 2u : 0u});
            if (illegal) fetch_stopped_ = true;

        }
    }

    void evaluate() {
        top_.eval();
        require(!Verilated::gotFinish(), "RTL requested simulation termination");
    }

    void rising() {
        Verilated::timeInc(1);
        top_.clk = 1;
        ++c_.cycles;
        evaluate();
        uart_.sample(bool(top_.uart_tx), bool(top_.rst), c_.cycles);
    }

    void falling() {
        Verilated::timeInc(1);
        top_.clk = 0;
    }

    Request ram_request() const {
        return {uint32_t(top_.req_addr), uint32_t(top_.req_wdata), uint8_t(top_.req_wstrb),
                uint8_t(top_.req_size), bool(top_.req_write), bool(top_.req_instr)};
    }

    Request mon_request() const {
        return {uint32_t(top_.mon_req_addr), uint32_t(top_.mon_req_wdata), uint8_t(top_.mon_req_wstrb),
                uint8_t(top_.mon_req_size), bool(top_.mon_req_write), bool(top_.mon_req_instr)};
    }

    Response ram_response() const {
        return {uint32_t(top_.rsp_rdata), bool(top_.rsp_error)};
    }

    Response mon_response() const {
        return {uint32_t(top_.mon_rsp_rdata), bool(top_.mon_rsp_error)};
    }

    PendingRAM accept(const Request& r) {
        require(is_ram(r), "non-RAM request reached external RAM port");
        PendingRAM p{r, c_.cycles, random_.delay(o_.rsp_stall), 0, !permitted(r)};
        const uint32_t lane = r.addr & 3;
        const std::string kind = r.instr ? "fetch" : r.write ? "store" : "load";
        if (o_.fault == kind && (!o_.fault_addr || *o_.fault_addr == r.addr)) {
            p.error = true;
            ++c_.faulted_requests;
            if (r.instr) ++c_.fetch_faulted_requests;
        }
        if (!p.error && !r.write) {
            const size_t offset = size_t(uint64_t(r.addr) - kv32::RAM_BASE);
            for (uint32_t i = 0; i < width(r); ++i)
                p.data |= uint32_t(ram_[offset + i]) << (8 * (lane + i));
        }
        return p;
    }

    void check_request(const Request& r) const {
        require(!mon_pending_, "new request while globally outstanding");
        require(permitted(r), "misaligned or PMA-denied request escaped core preflight");
        if (r.instr) {
            require(ifu_pending_ && *ifu_pending_ == r.addr && data_phase_ != DataPhase::AMOReadComplete,
                    "fetch lacks a matching arbiter grant or interrupts an AMO pair");
            return;
        }
        require(!response_error_ && !effect_ && ex_accept_cycle_ && memory_authorized_,
                "data request without a live, authorized Commit instruction");
        if (load_) require(!r.write && r.size == load_->size && r.addr == load_addr_,
                           "scalar load request differs from independently decoded address/width");
        require(atomic_ != AtomicKind::Invalid, "malformed atomic issued a data request");
        if (atomic_ != AtomicKind::None)
            require(r.size == 2 && (r.addr & 3) == 0 && ram_span(r.addr, 4) &&
                    r.strobe == (r.write ? 15 : 0),
                    "atomic request is not an aligned full RAM word");
        if (data_phase_ == DataPhase::AMOReadComplete) {
            require(atomic_ == AtomicKind::AMO && amo_read_ && data_request_ &&
                    !amo_read_->request.write && amo_read_->pc == fetched_pc_ &&
                    r.write && r.addr == amo_read_->request.addr &&
                    mem_complete_cycle_ > mem_accept_cycle_ &&
                    !mem_write_accept_cycle_ && !mem_write_complete_cycle_,
                    "AMO read must be followed only by its same-word write");
        } else {
            require(data_phase_ == DataPhase::None && !data_request_ && !amo_read_ &&
                    !mem_accept_cycle_ && !mem_complete_cycle_ &&
                    !mem_write_accept_cycle_ && !mem_write_complete_cycle_,
                    "extra data request before instruction event");
            if (atomic_ != AtomicKind::None)
                require(r.write == (atomic_ == AtomicKind::SC), "invalid first atomic bus phase");
        }
    }

    void monitor_accept(const Request& r) {
        check_request(r);
        if (r.instr) {
            ++c_.fetch_accepted_requests;
        } else if (data_phase_ == DataPhase::AMOReadComplete) {
            require(c_.cycles > mem_complete_cycle_, "AMO write accepted on or before read completion");
            mem_write_accept_cycle_ = c_.cycles;
            data_phase_ = DataPhase::AMOWritePending;
        } else {
            mem_accept_cycle_ = c_.cycles;
            data_request_ = r;
            data_phase_ = DataPhase::FirstPending;
        }
        mon_pending_ = MonPending{r, c_.cycles, is_ram(r)};
        ++c_.accepted_requests;
        c_.outstanding_requests = 1;
        if (o_.reset_after_request && c_.resets == 0 &&
            c_.accepted_requests == *o_.reset_after_request) reset_pending_ = true;
    }

    void complete(const Response& response) {
        require(mon_pending_.has_value(), "response without outstanding core request");
        const MonPending p = *mon_pending_;
        const auto& r = p.request;
        require(c_.cycles > p.accepted_cycle, "zero-clock response latency");
        require(p.ram == pending_RAM_.has_value(), "RAM/global outstanding mismatch");
        if (p.ram) {
            const auto& ram = *pending_RAM_;
            require(ram.request == r && ram.accepted_cycle == p.accepted_cycle &&
                    response == Response{ram.data, ram.error}, "RAM response differs from core response");
        }
        require((!r.write && !response.error) || response.data == 0,
                "write/error response has nonzero data");
        ++c_.completed_responses;
        if (!r.instr) {
            require(fetched_ && data_request_ && !effect_ && !response_error_,
                    "data completion without a unique fetched instruction");
            if (data_phase_ == DataPhase::AMOWritePending) {
                require(atomic_ == AtomicKind::AMO && amo_read_ && r.write &&
                        r.addr == amo_read_->request.addr &&
                        mem_write_accept_cycle_ == p.accepted_cycle && !mem_write_complete_cycle_,
                        "AMO write completion without its successful read");
                mem_write_complete_cycle_ = c_.cycles;
            } else {
                require(data_phase_ == DataPhase::FirstPending && !amo_read_ &&
                        r == *data_request_ && mem_accept_cycle_ == p.accepted_cycle &&
                        !mem_complete_cycle_ && !mem_write_accept_cycle_ && !mem_write_complete_cycle_,
                        "data completion does not match the first request");
                mem_complete_cycle_ = c_.cycles;
            }
            data_phase_ = DataPhase::Complete;
        }
        if (response.error) ++c_.error_responses;
        if (r.instr) {
            ++c_.fetch_completed_responses;
            if (response.error) ++c_.fetch_error_responses;
            fetch_response(p, response);
        } else if (response.error) {
            response_error_ = true;
        } else {
            uint32_t tohost = 0;
            if (r.write) {
                ++c_.successful_stores;
                if (p.ram) {
                    const uint32_t base = r.addr & ~3u;
                    const size_t offset = size_t(uint64_t(base) - kv32::RAM_BASE);
                    for (unsigned lane = 0; lane < 4; ++lane) {
                        if (r.strobe & (1u << lane)) ram_[offset + lane] = uint8_t(r.data >> (lane * 8));
                    }
                    c_.tohost_value = word(ram_, o_.tohost);
                    if (base == o_.tohost) tohost = c_.tohost_value;
                    if (o_.irq_ctrl && base == *o_.irq_ctrl) irq_level_ = word(ram_, base) & 1;
                } else if (r.addr == kv32::UART_TX_ADDR) {
                    const uint8_t byte = uint8_t(r.data);
                    c_.uart_tx_bytes.push_back(byte);
                    c_.uart_writes.push_back({byte, c_.cycles});
                }
            }
            if (atomic_ == AtomicKind::AMO && !r.write) {
                require(!amo_read_ && !mem_write_accept_cycle_, "duplicate AMO read effect");
                amo_read_ = Effect{r, response.data, fetched_pc_, 0};
                data_phase_ = DataPhase::AMOReadComplete;
            } else {
                effect_ = Effect{r, response.data, fetched_pc_, tohost};
            }
        }
        pending_RAM_.reset();
        mon_pending_.reset();
        c_.outstanding_requests = 0;
    }

    void save_event() {
        if (!trace_) return;
        std::ostringstream out;
        out << "{\"cycle\":" << c_.cycles << ",\"epoch\":" << c_.resets
            << ",\"epoch_start_cycle\":" << epoch_start_cycle_
            << ",\"fetch_accept_cycle\":" << fetch_accept_cycle_
            << ",\"ex_accept_cycle\":" << ex_accept_cycle_
            << ",\"mem_present_cycle\":" << mem_present_cycle_
            << ",\"mem_accept_cycle\":" << mem_accept_cycle_
            << ",\"mem_complete_cycle\":" << mem_complete_cycle_
            << ",\"mem_write_accept_cycle\":" << mem_write_accept_cycle_
            << ",\"mem_write_complete_cycle\":" << mem_write_complete_cycle_;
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
        require(top_.event_pc_before == arch_pc_, "architectural PC discontinuity");
        arch_pc_ = top_.event_pc_after;
        require(!mon_pending_ || mon_pending_->request.instr, "architectural event with outstanding data");
        require(!response_error_ || top_.event_kind == 1, "data bus error did not produce a synchronous exception");
        require(bool(ex_accept_cycle_) == (top_.event_kind != 2), "event has no matching Commit ownership");
        if (commit_fetch_fault_)
            require(top_.event_kind == 1 && top_.event_trap_cause == 1 &&
                    top_.event_trap_tval == commit_fetch_fault_->tval, "fetch fault changed or was lost in Commit");
        if (top_.event_kind == 0) ++c_.retirements;
        else if (top_.event_kind == 1) ++c_.exceptions;
        else {
            require(!top_.event_insn_valid && !top_.event_insn && !fetched_ && !effect_ &&
                    !amo_read_ && !data_request_ && data_phase_ == DataPhase::None &&
                    atomic_ == AtomicKind::None && !fetch_accept_cycle_ &&
                    !mem_accept_cycle_ && !mem_complete_cycle_ &&
                    !mem_write_accept_cycle_ && !mem_write_complete_cycle_,
                    "interrupt consumed an unretired instruction or bus effect");
            require(!top_.event_mem_valid && !top_.event_mem_kind && !top_.event_mem_addr &&
                    !top_.event_mem_rmask && !top_.event_mem_wmask &&
                    !top_.event_mem_rdata && !top_.event_mem_wdata,
                    "interrupt contains memory fields");
            ++c_.interrupts;
        }
        require(data_request_.has_value() == (mem_accept_cycle_ != 0) &&
                (mem_accept_cycle_ ? (mem_complete_cycle_ > mem_accept_cycle_ &&
                 mem_complete_cycle_ <= c_.cycles && data_phase_ == DataPhase::Complete) :
                 (!mem_complete_cycle_ && data_phase_ == DataPhase::None)),
                "data event has invalid first-request timing or incomplete phases");
        require(mem_write_accept_cycle_ ? (atomic_ == AtomicKind::AMO && amo_read_ &&
                mem_accept_cycle_ && mem_write_accept_cycle_ > mem_complete_cycle_ &&
                mem_write_complete_cycle_ > mem_write_accept_cycle_ &&
                mem_write_complete_cycle_ <= c_.cycles) : !mem_write_complete_cycle_,
                "data event has invalid AMO write handshake timing");
        if (top_.event_kind != 0)
            require(!top_.event_csr_valid && !top_.event_csr_addr && !top_.event_csr_read &&
                    !top_.event_csr_write && !top_.event_csr_rdata && !top_.event_csr_wdata,
                    "trap contains an explicit CSR effect");
        if (top_.event_kind != 2)
            require(top_.event_pc_before == fetched_pc_, "event PC differs from accepted EX/CM instruction");
        if (top_.event_insn_valid) {
            require(fetched_ && top_.event_insn == fetched_insn_, "event does not match completed instruction fetch");
        } else require(!fetched_ && top_.event_kind != 0 && top_.event_insn == 0,
                       "invalid instruction validity in event");
        if (response_error_) {
            const bool store_class = atomic_ == AtomicKind::AMO || data_request_->write;
            require(top_.event_trap_cause == (store_class ? 7u : 5u) &&
                    top_.event_trap_tval == data_request_->addr &&
                    c_.cycles == (mem_write_complete_cycle_ ? mem_write_complete_cycle_ : mem_complete_cycle_) + 1,
                    "data error did not enter Trap with the correct cause/address on the following edge");
        }
        require(!top_.event_rd_write || (top_.event_kind == 0 && top_.event_rd_addr != 0),
                "trap/x0 attempted architectural GPR write");
        require(top_.event_mem_rdata == selected_bytes(top_.event_mem_rdata, top_.event_mem_rmask) &&
                top_.event_mem_wdata == selected_bytes(top_.event_mem_wdata, top_.event_mem_wmask),
                "M2 trace reports data outside selected lanes");
        if (reserved_compressed_)
            require(top_.event_kind == 1 && top_.event_trap_cause == 2 && !top_.event_trap_tval &&
                    !data_request_, "reserved compressed instruction did not trap");
        if (load_) {
            const unsigned bytes = 1u << load_->size;
            require(top_.event_mem_valid && top_.event_mem_kind == 1 && top_.event_mem_addr == load_addr_,
                    "scalar load event differs from independently decoded address");
            if (top_.event_kind == 0) {
                require(effect_ && !effect_->request.write, "scalar load retired without a successful read");
                if (ram_span(load_addr_, bytes)) {
                    const uint32_t value_mask = ~0u >> (32 - 8 * bytes);
                    const unsigned shift = (load_addr_ & 3) * 8;
                    const uint32_t raw = (word(ram_, load_addr_ & ~3u) >> shift) & value_mask;
                    const uint32_t sign_bit = 1u << (8 * bytes - 1);
                    const uint32_t value = load_->sign ? (raw ^ sign_bit) - sign_bit : raw;
                    require(top_.event_mem_rdata == (raw << shift), "scalar load data differs from RAM bytes");
                    require(bool(top_.event_rd_write) == (load_->rd != 0) && top_.event_rd_addr == load_->rd &&
                            top_.event_rd_data == (load_->rd ? value : 0),
                            "scalar load writeback differs from independently extended RAM bytes");
                }
            }
        }
        if (top_.event_rd_write) committed_gprs_[top_.event_rd_addr] = top_.event_rd_data;
        const unsigned atomic_mem_kind = atomic_ == AtomicKind::LR ? 3 :
            atomic_ == AtomicKind::SC ? 4 : atomic_ == AtomicKind::AMO ? 5 : 0;
        if (atomic_ == AtomicKind::Invalid)
            require(top_.event_kind == 1 && top_.event_trap_cause == 2 && !data_request_,
                    "malformed atomic did not trap without data requests");
        if (atomic_mem_kind) {
            require(top_.event_mem_valid && top_.event_mem_kind == atomic_mem_kind &&
                    (!data_request_ || top_.event_mem_addr == data_request_->addr),
                    "atomic event does not match its decoded operation or bus address");
            require(top_.event_rd_write || (!top_.event_rd_addr && !top_.event_rd_data),
                    "atomic trap/x0 contains destination fields");
            if (response_error_)
                require(data_request_ && top_.event_trap_cause == (atomic_ == AtomicKind::LR ? 5u : 7u) &&
                        top_.event_trap_tval == data_request_->addr,
                        "atomic bus error has incorrect trap cause or address");
            if (top_.event_kind == 0) {
                uint32_t result = 0;
                if (atomic_ == AtomicKind::LR) {
                    require(effect_ && !effect_->request.write && !amo_read_,
                            "LR retired without exactly one successful word read");
                    result = effect_->data;
                } else if (atomic_ == AtomicKind::SC) {
                    require(!amo_read_ && (effect_ ? effect_->request.write : !data_request_),
                            "SC retired without a successful write or a request-free failure");
                    require((top_.event_mem_addr & 3) == 0 && ram_span(top_.event_mem_addr, 4),
                            "SC retired without valid aligned RAM permission");
                    result = effect_ ? 0 : 1;
                } else {
                    require(amo_read_ && effect_ && effect_->request.write && mem_write_complete_cycle_,
                            "AMO retired without both successful bus phases");
                    result = amo_read_->data;
                }
                const uint32_t rd = (fetched_insn_ >> 7) & 31;
                require(bool(top_.event_rd_write) == (rd != 0) &&
                        top_.event_rd_addr == rd && top_.event_rd_data == (rd ? result : 0),
                        "atomic destination differs from completed bus result");
            }
        }
        if (amo_read_) {
            require(atomic_ == AtomicKind::AMO && mem_write_complete_cycle_ &&
                    amo_read_->pc == fetched_pc_ &&
                    ((top_.event_kind == 0 && effect_ && effect_->request.write) ||
                     (top_.event_kind == 1 && response_error_ && !effect_)),
                    "internal AMO read was not consumed by its write retirement or write-error trap");
        }
        std::string outcome;
        if (effect_) {
            const auto& e = *effect_;
            const auto& r = e.request;
            const unsigned kind = atomic_mem_kind ? atomic_mem_kind : r.write ? 2 : 1;
            require(top_.event_kind == 0 && top_.event_pc_before == e.pc && top_.event_mem_valid &&
                    top_.event_mem_addr == r.addr && top_.event_mem_kind == kind,
                    "successful data response did not retire its instruction");
            if (atomic_ == AtomicKind::AMO) {
                require(amo_read_ && r.write && r.addr == amo_read_->request.addr &&
                        top_.event_mem_rmask == 15 && top_.event_mem_wmask == 15 &&
                        top_.event_mem_rdata == amo_read_->data && top_.event_mem_wdata == r.data,
                        "retired AMO differs from its completed read and committed write");
            } else if (r.write) {
                require(top_.event_mem_wmask == r.strobe && top_.event_mem_wdata == selected_bytes(r.data, r.strobe) &&
                        top_.event_mem_rmask == 0 && top_.event_mem_rdata == 0,
                        "retired store differs from committed bus effect");
            } else {
                const unsigned mask = ((1u << (1u << r.size)) - 1) << (r.addr & 3);
                require(top_.event_mem_rmask == mask && top_.event_mem_rdata == selected_bytes(e.data, mask) &&
                        top_.event_mem_wmask == 0 && top_.event_mem_wdata == 0,
                        "retired load differs from completed bus read");
            }
            if (e.tohost != 0) outcome = e.tohost == 1 ? "pass" : "fail";
        } else require(top_.event_mem_rmask == 0 && top_.event_mem_wmask == 0 &&
                       top_.event_mem_rdata == 0 && top_.event_mem_wdata == 0,
                       "trace reports memory effects without successful data response");
        effect_.reset();
        amo_read_.reset();
        data_request_.reset();
        atomic_ = AtomicKind::None;
        load_.reset();
        reserved_compressed_ = false;
        data_phase_ = DataPhase::None;
        fetched_ = response_error_ = memory_authorized_ = false;
        fetched_pc_ = fetched_insn_ = 0;
        ex_accept_cycle_ = mem_present_cycle_ = 0;
        fetch_accept_cycle_ = mem_accept_cycle_ = mem_complete_cycle_ = 0;
        mem_write_accept_cycle_ = mem_write_complete_cycle_ = 0;
        commit_fetch_fault_.reset();
        if (!outcome.empty() && (o_.reset_after_request || o_.reset_at_cycle))
            require(c_.resets == 1, "program ended before requested midflight reset");
        return outcome;
    }

    void record_reset_point() {
        ResetPoint p;
        p.cycle = c_.cycles + 1;
        p.events = order_;
        p.accepted = c_.accepted_requests;
        p.completed = c_.completed_responses;
        p.data_accepted = c_.accepted_requests - c_.fetch_accepted_requests;
        p.data_completed = c_.completed_responses - c_.fetch_completed_responses;
        p.data_errors = c_.error_responses - c_.fetch_error_responses;
        p.epoch_start_cycle = epoch_start_cycle_;
        p.fetch_accept_cycle = fetch_accept_cycle_;
        p.mem_accept_cycle = mem_accept_cycle_;
        p.mem_complete_cycle = mem_complete_cycle_;
        p.mem_write_accept_cycle = mem_write_accept_cycle_;
        p.mem_write_complete_cycle = mem_write_complete_cycle_;
        p.uart_active = c_.uart_pending;
        if (mon_pending_) p.state = mon_pending_->ram ? "ram_outstanding" : "mmio_outstanding";
        else if (data_phase_ == DataPhase::AMOReadComplete) p.state = "amo_between_phases";
        else if (mon_held_) p.state = is_ram(*mon_held_) ? "ram_request_wait" : "mmio_request_wait";
        else if (effect_ || response_error_) p.state = "response_to_event";
        else if (ex_accept_cycle_ || ex_slot_ || first_half_) p.state = "decode_execute";
        else p.state = "boundary";
        c_.reset_point = p;
    }

    bool reset(bool runtime) {
        if (runtime) {
            ++c_.resets;
            if (mon_pending_) {
                ++c_.cancelled_requests;
                if (mon_pending_->request.instr) ++c_.fetch_cancelled_requests;
            }
        }
        pending_RAM_.reset();
        mon_pending_.reset();
        ram_held_.reset();
        mon_held_.reset();
        ram_rsp_held_.reset();
        mon_rsp_held_.reset();
        effect_.reset();
        amo_read_.reset();
        data_request_.reset();
        atomic_ = AtomicKind::None;
        load_.reset();
        reserved_compressed_ = false;
        data_phase_ = DataPhase::None;
        fetched_ = response_error_ = memory_authorized_ = false;
        fetched_pc_ = fetched_insn_ = 0;
        ex_accept_cycle_ = mem_present_cycle_ = 0;
        fetch_accept_cycle_ = mem_accept_cycle_ = mem_complete_cycle_ = 0;
        mem_write_accept_cycle_ = mem_write_complete_cycle_ = 0;
        commit_fetch_fault_.reset();
        ifu_pending_.reset();
        ex_slot_.reset();
        first_half_.reset();
        fetch_queue_.clear();
        discard_fetch_ = fetch_stopped_ = false;
        next_fetch_ = arch_pc_ = kv32::RESET_PC;
        committed_gprs_.fill(0);
        request_delay_ = order_ = 0;
        c_.outstanding_requests = 0;
        reset_pending_ = false;
        irq_level_ = false;
        top_.rst = 1;
        top_.irq_meip = 0;
        top_.req_ready = 0;
        top_.rsp_valid = 0;
        top_.rsp_rdata = 0;
        top_.rsp_error = 0;
        for (uint64_t i = 0; i < o_.reset_cycles; ++i) {
            if (c_.cycles == o_.max_cycles) return false;
            falling();
            evaluate();
            rising();
            require(!top_.req_valid && !top_.mon_req_valid && !top_.mon_rsp_valid && !top_.event_valid,
                    "request/response/event asserted during reset");
        }
        // Simulation clock metadata lets the software model derive counters independently, without reading RTL counters.
        epoch_start_cycle_ = c_.cycles;
        return true;
    }

public:
    Simulator(const Options& o, Counters& c, std::FILE* trace, std::vector<uint8_t> ram)
        : o_(o), c_(c), trace_(trace), ram_(std::move(ram)), random_(o.seed),
          noise_(o.seed ^ UINT64_C(0x6e6f697365)), uart_(c) {
        top_.irq_meip = 0;
        c_.tohost_value = word(ram_, o_.tohost);
    }
    ~Simulator() { top_.final(); }

    std::string run() {
        if (!reset(false)) return "timeout";
        while (c_.cycles < o_.max_cycles) {
            if (o_.reset_at_cycle && c_.resets == 0 && c_.cycles + 1 == *o_.reset_at_cycle) {
                record_reset_point();
                reset_pending_ = true;
            }
            if (reset_pending_) {
                if (!c_.reset_point) record_reset_point();
                if (!reset(true)) return "timeout";
                continue;
            }
            falling();
            top_.rst = 0;
            const uint64_t edge = c_.cycles + 1;
            top_.irq_meip = o_.irq_ctrl ? irq_level_ :
                (o_.irq_start && *o_.irq_start <= edge && edge < *o_.irq_end);
            // --bus-noise randomizes ready with no RAM request (must be ignored), and rdata/error
            // with no response (don't-care when rsp_valid=0). Valid responses still follow §4.3 byte-lane conventions.
            top_.req_ready = o_.bus_noise && noise_.delay(1);
            top_.rsp_valid = pending_RAM_ && pending_RAM_->delay == 0;
            top_.rsp_rdata = top_.rsp_valid ? pending_RAM_->data :
                o_.bus_noise ? uint32_t(noise_.delay(UINT32_MAX)) : 0;
            top_.rsp_error = top_.rsp_valid ? pending_RAM_->error : o_.bus_noise && noise_.delay(1);
            evaluate();
            if (ram_held_) require(top_.req_valid && ram_request() == *ram_held_,
                                   "RAM request changed under backpressure");
            if (mon_held_) require(top_.mon_req_valid && mon_request() == *mon_held_,
                                   "core request changed under backpressure");
            if (top_.req_valid && !ram_held_) {
                ram_held_ = ram_request();
                request_delay_ = random_.delay(o_.req_stall);
            }
            if (top_.mon_req_valid && !mon_held_) mon_held_ = mon_request();
            if (ram_held_ && !pending_RAM_) top_.req_ready = request_delay_ == 0;
            evaluate();
            if (ram_held_) require(top_.req_valid && ram_request() == *ram_held_,
                                   "RAM request depends on ready");
            if (mon_held_) require(top_.mon_req_valid && mon_request() == *mon_held_,
                                   "core request depends on ready");
            require(!mon_pending_ || (!top_.mon_req_valid && !top_.req_valid),
                    "request replay/new request while globally outstanding");
            if (top_.mon_req_valid) check_request(mon_request());
            require(bool(top_.req_valid) == (top_.mon_req_valid && is_ram(mon_request())),
                    "RAM request is missing or unrelated to the core RAM request");
            if (top_.req_valid) require(ram_request() == mon_request(), "RAM/core request payload mismatch");
            require(pending_RAM_.has_value() == (mon_pending_ && mon_pending_->ram),
                    "RAM/global pending queues disagree");
            require(bool(top_.mon_rsp_ready) == mon_pending_.has_value(),
                    "core rsp_ready must track response-wait state");
            require(bool(top_.rsp_ready) == pending_RAM_.has_value(),
                    "RAM rsp_ready must track RAM response-wait state");
            require(!top_.mon_rsp_valid || mon_pending_, "unsolicited core response");
            if (mon_rsp_held_) require(top_.mon_rsp_valid && mon_response() == *mon_rsp_held_,
                                       "core response changed under backpressure");
            if (ram_rsp_held_) require(top_.rsp_valid && ram_response() == *ram_rsp_held_,
                                       "RAM response changed under backpressure");
            if (pending_RAM_)
                require(bool(top_.mon_rsp_valid) == bool(top_.rsp_valid) &&
                        (!top_.rsp_valid || mon_response() == ram_response()),
                        "RAM response is not forwarded unchanged to core");
            const bool mon_req_fire = top_.mon_req_valid && top_.mon_req_ready;
            const bool mon_rsp_fire = top_.mon_rsp_valid && top_.mon_rsp_ready;
            const bool ram_req_fire = top_.req_valid && top_.req_ready;
            const bool ram_rsp_fire = top_.rsp_valid && top_.rsp_ready;
            require(ram_req_fire == (mon_req_fire && is_ram(mon_request())),
                    "RAM/core request handshakes are not one-to-one");
            require(ram_rsp_fire == (mon_rsp_fire && mon_pending_ && mon_pending_->ram),
                    "RAM/core response handshakes are not one-to-one");
            require(!(mon_req_fire && mon_rsp_fire), "request and response on same edge");
            const bool req_wait = top_.mon_req_valid && !top_.mon_req_ready;
            const bool rsp_wait = mon_pending_.has_value() && !mon_rsp_fire;
            if (req_wait) ++c_.req_stall_cycles;
            if (rsp_wait) ++c_.rsp_stall_cycles;
            if (req_wait || rsp_wait) ++c_.stallcycles;
            if (top_.req_valid && !top_.req_ready && request_delay_) --request_delay_;
            if (pending_RAM_ && !ram_rsp_fire && pending_RAM_->delay) --pending_RAM_->delay;
            mon_rsp_held_ = top_.mon_rsp_valid && !top_.mon_rsp_ready ?
                std::optional<Response>(mon_response()) : std::nullopt;
            ram_rsp_held_ = top_.rsp_valid && !top_.rsp_ready ?
                std::optional<Response>(ram_response()) : std::nullopt;
            const Request accepted = mon_request();
            const Response response = mon_response();
            const bool internal_fetch = top_.pipe_if_req;
            const uint32_t internal_fetch_addr = top_.pipe_if_req_addr;
            require(bool(top_.pipe_if_response) == (mon_rsp_fire && mon_pending_ && mon_pending_->request.instr) &&
                    bool(top_.pipe_data_response) == (mon_rsp_fire && mon_pending_ && !mon_pending_->request.instr),
                    "response routed to the wrong internal owner");
            const bool should_retire = top_.pipe_retire;
            const bool should_trap = top_.pipe_trap;
            const bool data_fault_due = response_error_;
            if (top_.mon_req_valid && !accepted.instr && !mem_present_cycle_) mem_present_cycle_ = edge;
            check_pipeline_input(edge);
            rising();
            if (mon_rsp_fire) complete(response);
            if (internal_fetch) {
                require(!ifu_pending_ && !fetch_stopped_ && internal_fetch_addr == next_fetch_ &&
                        ram_span(internal_fetch_addr, 2), "invalid IFU halfword grant");
                ifu_pending_ = internal_fetch_addr;
                next_fetch_ += 2u;
            }
            require(fetch_queue_.size() + (ifu_pending_ && !discard_fetch_ ? 1 : 0) <= 2,
                    "IFU exceeded FIFO reservation");
            if (mon_req_fire) {
                monitor_accept(accepted);
                mon_held_.reset();
            }
            if (ram_req_fire) {
                require(!pending_RAM_ && ram_held_, "invalid RAM request handshake");
                pending_RAM_ = accept(accepted);
                ram_held_.reset();
            }
            require(bool(top_.event_valid) == (should_retire || should_trap) &&
                    (!top_.event_valid || (top_.event_kind == 0) == should_retire),
                    "event does not match the pre-edge retire/Trap decision");
            require(!effect_ || (top_.event_valid && top_.event_kind == 0),
                    "final successful data response did not retire on the same edge");
            require(!data_fault_due || (top_.event_valid && top_.event_kind == 1),
                    "data fault did not enter Trap on the next edge");
            const auto outcome = event();
            require(c_.outstanding_requests == uint64_t(mon_pending_.has_value()) &&
                    c_.accepted_requests == c_.completed_responses + c_.cancelled_requests +
                    c_.outstanding_requests, "global bus accounting mismatch");
            if (!outcome.empty()) return outcome;
        }
        return "timeout";
    }
};

#include "kv32_build_id.h"
std::string summary(const Options& o, const Counters& c, const std::string& outcome,
                    const std::string& message, int status) {
    const char* run_id = std::getenv("KV32_RUN_ID");
    std::ostringstream out;
    out << "{\"schema_version\":1,\"pipeline_version\":2,\"build_id\":" << quote(KV32_BUILD_ID)
        << ",\"run_id\":" << (run_id ? quote(run_id) : "null")
        << ",\"trace\":" << (o.trace.empty() ? "null" : quote(o.trace))
        << ",\"irq_ctrl\":" << (o.irq_ctrl ? std::to_string(*o.irq_ctrl) : "null")
        << ",\"outcome\":" << quote(outcome)
        << ",\"exit_status\":" << status << ",\"message\":" << quote(message)
        << ",\"elf\":" << quote(o.elf) << ",\"seed\":" << o.seed
        << ",\"max_cycles\":" << o.max_cycles << ",\"req_stall\":" << o.req_stall
        << ",\"rsp_stall\":" << o.rsp_stall << ",\"clock_hz\":" << kv32::CLOCK_HZ
        << ",\"test_tohost\":" << o.tohost << ",\"fault\":"
        << (o.fault.empty() ? "null" : quote(o.fault)) << ",\"fault_addr\":"
        << (o.fault_addr ? std::to_string(*o.fault_addr) : "null")
        << ",\"reset_after_request\":"
        << (o.reset_after_request ? std::to_string(*o.reset_after_request) : "null")
        << ",\"reset_at_cycle\":" << (o.reset_at_cycle ? std::to_string(*o.reset_at_cycle) : "null")
        << ",\"rand_init\":" << (o.rand_init ? std::to_string(*o.rand_init) : "null")
        << ",\"reset_cycles\":" << o.reset_cycles
        << ",\"bus_noise\":" << (o.bus_noise ? "true" : "false")
        << ",\"irq_start\":" << (o.irq_start ? std::to_string(*o.irq_start) : "null")
        << ",\"irq_end\":" << (o.irq_end ? std::to_string(*o.irq_end) : "null")
        << ",\"uart_div\":" << kv32::UART_DIV;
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
    KV32_COUNT(fetch_accepted_requests);
    KV32_COUNT(fetch_completed_responses);
    KV32_COUNT(fetch_cancelled_requests);
    KV32_COUNT(fetch_faulted_requests);
    KV32_COUNT(fetch_error_responses);
    KV32_COUNT(req_stall_cycles);
    KV32_COUNT(rsp_stall_cycles);
    KV32_COUNT(stallcycles);
    KV32_COUNT(outstanding_requests);
    KV32_COUNT(tohost_value);
    KV32_COUNT(uart_completed_frames);
    KV32_COUNT(uart_frame_errors);
    KV32_COUNT(uart_aborted_frames);
#undef KV32_COUNT
    out << ",\"uart_pending\":" << (c.uart_pending ? "true" : "false");
    out << ",\"reset_point\":";
    if (c.reset_point) {
        const auto& p = *c.reset_point;
        out << "{\"cycle\":" << p.cycle << ",\"events\":" << p.events << ",\"accepted\":" << p.accepted
            << ",\"completed\":" << p.completed << ",\"epoch_start_cycle\":" << p.epoch_start_cycle
            << ",\"data_accepted\":" << p.data_accepted << ",\"data_completed\":" << p.data_completed
            << ",\"data_errors\":" << p.data_errors
            << ",\"fetch_accept_cycle\":" << p.fetch_accept_cycle
            << ",\"mem_accept_cycle\":" << p.mem_accept_cycle
            << ",\"mem_complete_cycle\":" << p.mem_complete_cycle
            << ",\"mem_write_accept_cycle\":" << p.mem_write_accept_cycle
            << ",\"mem_write_complete_cycle\":" << p.mem_write_complete_cycle
            << ",\"state\":" << quote(p.state) << ",\"uart_active\":" << (p.uart_active ? "true" : "false")
            << '}';
    } else out << "null";
    const auto bytes = [&](const char* name, const std::vector<uint8_t>& values) {
        out << ",\"" << name << "\":[";
        for (size_t i = 0; i < values.size(); ++i) {
            if (i) out << ',';
            out << unsigned(values[i]);
        }
        out << ']';
    };
    bytes("uart_tx_bytes", c.uart_tx_bytes);
    bytes("uart_decoded_bytes", c.uart_decoded_bytes);
    out << ",\"uart_frame_starts\":[";
    for (size_t i = 0; i < c.uart_frame_starts.size(); ++i) {
        if (i) out << ',';
        out << c.uart_frame_starts[i];
    }
    out << ']';
    out << ",\"uart_writes\":[";
    for (size_t i = 0; i < c.uart_writes.size(); ++i) {
        if (i) out << ',';
        out << "{\"byte\":" << unsigned(c.uart_writes[i].byte)
            << ",\"complete_cycle\":" << c.uart_writes[i].complete_cycle << '}';
    }
    out << "]}";
    return out.str();
}

}

int main(int argc, char** argv) {
    if (argc == 2 && std::string(argv[1]) == "--help") {
        std::cout << "Usage: kv32_sim --elf PATH [--seed N] [--max-cycles N] [--req-stall N] "
                     "[--rsp-stall N] [--trace PATH] [--summary PATH] [--fault fetch|load|store] "
                     "[--fault-addr N] [--reset-after-request N | --reset-at-cycle N] [--rand-init SEED] "
                      "[--reset-cycles N] [--bus-noise 0|1] [--irq-start N --irq-end N | --irq-ctrl ADDR] "
                      "[--tohost ADDR] [+verilator+...]\n"
                      "Integers: unsigned decimal or 0x hexadecimal. Defaults: seed=1, max-cycles=1000000, "
                      "stalls=0. RAM stall limits select 0..N extra clocks per transaction using SplitMix64.\n"
                      "TEST_TOHOST is the generated fixed RAM address, not an ELF symbol: 1=PASS, "
                      "other nonzero=FAIL, checked after the successful store retires.\n"
                      "ELF inputs are limited to 16 MiB. Output files must not already exist.\n"
                      "--fault injects errors into RAM only; --fault-addr accepts any address filter, but non-RAM addresses never match; omitting it affects all RAM requests of the selected kind.\n"
                      "--reset-after-request counts all bus requests accepted by MON and resets once before the Nth request's response; "
                      "it cancels RAM/MMIO requests, preserves RAM, and clears platform hardware and in-progress frame decoding.\n"
                      "--reset-at-cycle N resets once starting at global rising edge N (mutually exclusive with --reset-after-request); "
                      "summary.reset_point records event/request counts and bus state at reset.\n"
                      "--rand-init SEED constructs the model with random initial values (equivalent to +verilator+rand+reset+2) "
                      "to detect registers missing reset; +verilator+ runtime arguments pass through unchanged.\n"
                      "--reset-cycles N (2..1000, default 2) sets the number of rising edges for which initial and runtime resets are held.\n"
                      "--bus-noise 1 randomly drives ready when no RAM request is present and rdata/error when no response is present, "
                      "without changing the stall sequence; architectural trace and cycle counts should match a noise-free run.\n"
                      "--tohost ADDR overrides TEST_TOHOST (must be an aligned RAM word); --irq-ctrl ADDR selects a RAM word "
                      "whose bit0 drives irq_meip from the cycle after a successful write (cleared by reset, mutually exclusive with --irq-start), allowing ACT macros to trigger external interrupts.\n"
                      "--irq-start/--irq-end must be paired with 0<start<end; MEIP is driven on global rising edges E in [start,end), "
                      "forced to 0 on reset edges, and not implicitly cleared by traps.\n";
        return 0;
    }
    Options options;
    Counters counters;
    std::unique_ptr<std::FILE, int (*)(std::FILE*)> trace(nullptr, &std::fclose);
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
        if (options.rand_init) {
            // Registers not reset receive random initial values at construction; requires --x-initial unique (Verilator's default).
            Verilated::randReset(2);
            Verilated::randSeed(int(*options.rand_init));
        }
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
        std::unique_ptr<std::FILE, int (*)(std::FILE*)> output(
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
