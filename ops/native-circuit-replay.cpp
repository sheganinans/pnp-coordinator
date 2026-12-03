// Exhaustive BENCH subset replay for scratch search, not a trusted proof checker.
#include <array>
#include <charconv>
#include <cinttypes>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <map>
#include <memory>
#include <new>
#include <string_view>
#include <system_error>
#include <utility>

#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

namespace {

constexpr std::size_t max_file_bytes = 1024 * 1024;
constexpr std::size_t max_gates = 16384;
static_assert(std::in_range<ssize_t>(max_file_bytes));

// Truth bit i is assignment i. Each input pattern repeats over all 64 rows;
// masking off the excess rows at the end also works after explicit NOT gates.
constexpr std::array<std::uint64_t, 6> input_patterns = {
    UINT64_C(0xaaaaaaaaaaaaaaaa), UINT64_C(0xcccccccccccccccc),
    UINT64_C(0xf0f0f0f0f0f0f0f0), UINT64_C(0xff00ff00ff00ff00),
    UINT64_C(0xffff0000ffff0000), UINT64_C(0xffffffff00000000),
};

class InputFile {
public:
    explicit InputFile(const char* path)
        : fd_(::open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC | O_NOCTTY)) {}
    ~InputFile() {
        if (fd_ >= 0) {
            ::close(fd_);
        }
    }
    InputFile(const InputFile&) = delete;
    InputFile& operator=(const InputFile&) = delete;

    int fd() const { return fd_; }

private:
    int fd_;
};

bool name_start(char c) {
    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || c == '_';
}

class Line {
public:
    explicit Line(std::string_view text) : text_(text.substr(0, text.find('#'))) {}

    std::string_view name() {
        skip_space();
        if (text_.empty() || !name_start(text_.front())) {
            return {};
        }
        std::size_t n = 1;
        while (n < text_.size() &&
               (name_start(text_[n]) || (text_[n] >= '0' && text_[n] <= '9'))) {
            ++n;
        }
        const auto result = text_.substr(0, n);
        text_.remove_prefix(n);
        return result;
    }

    bool take(char c) {
        skip_space();
        if (text_.empty() || text_.front() != c) {
            return false;
        }
        text_.remove_prefix(1);
        return true;
    }

    bool done() {
        skip_space();
        return text_.empty();
    }

private:
    void skip_space() {
        std::size_t n = 0;
        while (n < text_.size() &&
               (text_[n] == ' ' || (text_[n] >= '\t' && text_[n] <= '\r'))) {
            ++n;
        }
        text_.remove_prefix(n);
    }

    std::string_view text_;
};

struct Circuit {
    // Names borrow the immutable input buffer; each wire stores one mask.
    std::map<std::string_view, std::uint64_t> wires;
    std::string_view output;
    std::size_t inputs = 0;
    std::size_t gates = 0;
    std::size_t inversions = 0;

    const char* add_line(Line line, bool allow_not) {
        if (line.done()) {
            return nullptr;
        }
        const auto name = line.name();
        if (name.empty()) {
            return "expected an identifier";
        }
        if (line.take('(')) {
            const auto wire = line.name();
            if (wire.empty() || !line.take(')') || !line.done()) {
                return "invalid declaration";
            }
            if (name == "OUTPUT") {
                if (!output.empty()) {
                    return "duplicate OUTPUT";
                }
                output = wire;
                return nullptr;
            }
            if (name != "INPUT") {
                return "unknown declaration";
            }
            if (inputs == input_patterns.size()) {
                return "more than six inputs";
            }
            if (!wires.try_emplace(wire, input_patterns[inputs]).second) {
                return "duplicate wire";
            }
            ++inputs;
            return nullptr;
        }
        if (!line.take('=')) {
            return "expected a declaration or gate definition";
        }
        const auto op = line.name();
        const bool invert = op == "NOT";
        const bool is_and = op == "AND";
        if (!invert && !is_and && op != "OR") {
            return "unsupported gate";
        }
        if (invert && !allow_not) {
            return "NOT requires and-or-not";
        }
        if (!line.take('(')) {
            return "expected gate operands";
        }
        const auto left = line.name();
        if (left.empty()) {
            return "invalid gate operand";
        }
        std::string_view right;
        if (!invert) {
            if (!line.take(',')) {
                return "expected two gate operands";
            }
            right = line.name();
            if (right.empty()) {
                return "invalid gate operand";
            }
        }
        if (!line.take(')') || !line.done()) {
            return "invalid gate definition";
        }
        if (gates == max_gates) {
            return "too many gates";
        }
        const auto a = wires.find(left);
        if (a == wires.end()) {
            return "undefined gate operand";
        }
        std::uint64_t value;
        if (invert) {
            value = ~a->second;
        } else {
            const auto b = wires.find(right);
            if (b == wires.end()) {
                return "undefined gate operand";
            }
            value = is_and ? a->second & b->second : a->second | b->second;
        }
        if (!wires.try_emplace(name, value).second) {
            return "duplicate wire";
        }
        ++gates;
        if (invert) {
            ++inversions;
        }
        return nullptr;
    }
};

int fail(const char* error) {
    std::fprintf(stderr, "circuit-replay: %s\n", error);
    return 2;
}

int replay(std::string_view text, bool allow_not, std::uint64_t expected) {
    Circuit circuit;
    std::size_t line_number = 0;
    while (!text.empty()) {
        const auto end = text.find('\n');
        const auto line = text.substr(0, end);
        text.remove_prefix(end == std::string_view::npos ? text.size() : end + 1);
        ++line_number;
        if (const char* error = circuit.add_line(Line(line), allow_not)) {
            std::fprintf(stderr, "circuit-replay:%zu: %s\n", line_number, error);
            return 2;
        }
    }
    if (circuit.output.empty()) {
        return fail("missing OUTPUT");
    }
    const auto output = circuit.wires.find(circuit.output);
    if (output == circuit.wires.end()) {
        return fail("undefined output wire");
    }

    const std::size_t rows = std::size_t{1} << circuit.inputs;
    const std::uint64_t mask = UINT64_MAX >> (64 - rows);
    if ((expected & ~mask) != 0) {
        return fail("expected truth has bits outside its row count");
    }
    const auto truth = output->second & mask;
    if (truth != expected) {
        std::fprintf(stderr, "circuit-replay: truth mismatch: expected=%" PRIx64
                             " actual=%" PRIx64 "\n", expected, truth);
        return 1;
    }
    if (std::printf("rows=%zu gates=%zu not=%zu truth=%" PRIx64 "\n",
                    rows, circuit.gates, circuit.inversions, truth) < 0 ||
        std::fflush(stdout) != 0) {
        return fail("cannot write result");
    }
    return 0;
}

int run(int argc, char** argv) {
    if (argc != 4) {
        return fail("usage: circuit-replay monotone|and-or-not EXPECTED_HEX FILE");
    }
    const std::string_view basis(argv[1]);
    if (basis != "monotone" && basis != "and-or-not") {
        return fail("unknown basis");
    }
    std::string_view hex(argv[2]);
    if (hex.starts_with("0x") || hex.starts_with("0X")) {
        hex.remove_prefix(2);
    }
    std::uint64_t expected;
    const auto end = hex.data() + hex.size();
    const auto parsed = std::from_chars(hex.data(), end, expected, 16);
    if (parsed.ec != std::errc{} || parsed.ptr != end) {
        return fail("invalid expected hex truth");
    }

    const InputFile file(argv[3]);
    if (file.fd() < 0) {
        return fail("cannot open file");
    }
    struct stat status;
    if (::fstat(file.fd(), &status) != 0 || !S_ISREG(status.st_mode)) {
        return fail("input must be a regular file");
    }
    if (status.st_size <= 0 || std::cmp_greater(status.st_size, max_file_bytes)) {
        return fail("input file must contain 1 to 1048576 bytes");
    }
    const auto size = static_cast<std::size_t>(status.st_size);
    const auto buffer = std::make_unique_for_overwrite<char[]>(size);
    std::size_t offset = 0;
    while (offset < size) {
        const auto count = ::read(file.fd(), buffer.get() + offset, size - offset);
        if (count < 0) {
            return fail("cannot read file");
        }
        if (count == 0) {
            return fail("file size changed while reading");
        }
        offset += static_cast<std::size_t>(count);
    }
    char extra;
    const auto count = ::read(file.fd(), &extra, 1);
    if (count < 0) {
        return fail("cannot read file");
    }
    if (count != 0) {
        return fail("file size changed while reading");
    }
    return replay({buffer.get(), size}, basis == "and-or-not", expected);
}

}  // namespace

int main(int argc, char** argv) {
    try {
        return run(argc, argv);
    } catch (const std::bad_alloc&) {
        return fail("out of memory");
    }
}
