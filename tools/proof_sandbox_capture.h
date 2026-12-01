/* Private implementation for proof_sandbox_driver.c. The on-disk index is
 * local to this driver ABI; only the bounded text/metadata frames cross BEAM. */
enum {
    CAP_HEAD = 3 * 1024 * 1024,
    /* Room for the index/header inside the 16 MiB on-disk ceiling. */
    CAP_TAIL = 13 * 1024 * 1024 - 17 * 1024,
    CAP_BLOCK = 16 * 1024,
    CAP_MARKS = (CAP_HEAD + CAP_TAIL) / CAP_BLOCK + 2,
    CAP_WINDOW = 20 * 1024,
    CAP_THRESHOLD = 50 * 1024,
    /* Bounded room for range headers and exact omission notices. */
    CAP_DISPLAY = CAP_THRESHOLD + 512,
    CAP_PAGE = 880,
    CAP_LINE = 768,
    CAP_PREVIEW_LINES = 245,
};
#define CAP_MAGIC UINT64_C(0x504e504341505631)
#define CAP_RUN_FRAME "PNPC1"
#define CAP_READ_FRAME "PNPR1"

struct cap_cursor { uint64_t newlines, line_start; };
struct cap_section {
    uint64_t lo, hi;
    struct cap_cursor begin, end;
};
struct cap_disk {
    uint64_t magic, bytes, lines, sections;
    struct cap_section section[2];
};
struct capture {
    unsigned char *data;
    uint64_t bytes;
    struct cap_cursor end, tail;
    const char *supervisor_fault;
    int supervisor_errno;
};
struct cap_file {
    int fd;
    struct cap_disk disk;
    struct cap_cursor marks[CAP_MARKS];
    const unsigned char *memory;
    size_t tail_slot;
    size_t first_mark[2];
    off_t data_offset[2];
    unsigned char block[CAP_BLOCK];
    const unsigned char *view;
    unsigned cached_section;
    uint64_t cached_block;
};
struct cap_text { char data[CAP_DISPLAY]; size_t used; };

_Static_assert(CAP_HEAD + CAP_TAIL + sizeof(struct cap_disk) +
               CAP_MARKS * sizeof(struct cap_cursor) <= 16 * 1024 * 1024,
               "capture, header and index must fit the per-result quota");

static uint64_t cap_min(uint64_t a, uint64_t b) { return a < b ? a : b; }

static void cap_count(struct cap_cursor *c, uint64_t offset, const unsigned char *p, size_t n) {
    unsigned count = 0;
    for (size_t i = 0; i < n; i++) count += p[i] == '\n';
    if (count) {
        const unsigned char *last = memrchr(p, '\n', n);
        c->newlines += count;
        c->line_start = offset + (uint64_t)(last + 1 - p);
    }
}

/* Evicted bytes update the original line/byte cursor at the tail boundary.
 * Each incoming chunk is copied at most once, splitting only at a ring edge. */
static void cap_add(struct capture *c, const unsigned char *p, size_t n) {
    if (c->bytes < CAP_HEAD) {
        size_t head = (size_t)cap_min(n, CAP_HEAD - c->bytes);
        cap_count(&c->end, c->bytes, p, head);
        memcpy(c->data + c->bytes, p, head);
        if (c->bytes + head == CAP_HEAD) c->tail = c->end;
        c->bytes += head;
        p += head;
        n -= head;
    }
    while (n) {
        size_t slot = (size_t)((c->bytes - CAP_HEAD) % CAP_TAIL);
        size_t run = (size_t)cap_min(n, CAP_TAIL - slot);
        unsigned char *dst = c->data + CAP_HEAD + slot;
        if (c->bytes >= CAP_HEAD + CAP_TAIL)
            cap_count(&c->tail, c->bytes - CAP_TAIL, dst, run);
        cap_count(&c->end, c->bytes, p, run);
        memcpy(dst, p, run);
        c->bytes += run;
        p += run;
        n -= run;
    }
}

static int cap_open(const char *path, uint64_t flags, uint64_t mode) {
    if (path[0] != '/') { errno = EINVAL; return -1; }
    struct open_how how = {
        .flags = flags | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK,
        .mode = mode,
        .resolve = RESOLVE_NO_SYMLINKS,
    };
    return (int)syscall(SYS_openat2, AT_FDCWD, path, &how, sizeof(how));
}

static int cap_read_at(int fd, void *buf, size_t size, off_t at) {
    unsigned char *p = buf;
    while (size) {
        ssize_t n = pread(fd, p, size, at);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) { if (!n) errno = EIO; return -1; }
        p += n;
        size -= (size_t)n;
        at += n;
    }
    return 0;
}

static size_t cap_marks(const struct cap_section *s) {
    return (size_t)((s->hi - s->lo + CAP_BLOCK - 1) / CAP_BLOCK);
}

static void cap_layout(struct cap_file *f) {
    size_t marks = cap_marks(&f->disk.section[0]);
    f->first_mark[0] = 0;
    f->first_mark[1] = marks;
    if (f->disk.sections == 2) marks += cap_marks(&f->disk.section[1]);
    f->data_offset[0] = (off_t)(sizeof(f->disk) + marks * sizeof(f->marks[0]));
    f->data_offset[1] = f->data_offset[0] + (off_t)f->disk.section[0].hi;
    f->cached_section = 2;
}

static void cap_feed_marks(struct cap_file *f, unsigned section, struct cap_cursor *cursor,
                           uint64_t at, const unsigned char *p, size_t size) {
    uint64_t lo = f->disk.section[section].lo;
    while (size) {
        uint64_t rel = at - lo;
        size_t in_block = (size_t)(rel % CAP_BLOCK);
        if (!in_block) f->marks[f->first_mark[section] + rel / CAP_BLOCK] = *cursor;
        size_t n = (size_t)cap_min(size, CAP_BLOCK - in_block);
        cap_count(cursor, at, p, n);
        at += n;
        p += n;
        size -= n;
    }
}

static void cap_index(struct cap_file *f, const struct capture *c) {
    int omitted = c->bytes > CAP_HEAD + CAP_TAIL;
    f->memory = c->data;
    f->tail_slot = omitted ? (size_t)((c->bytes - CAP_HEAD) % CAP_TAIL) : 0;
    f->disk = (struct cap_disk){
        .magic = CAP_MAGIC,
        .bytes = c->bytes,
        .lines = c->end.newlines + (c->end.line_start < c->bytes),
        .sections = omitted ? 2 : 1,
        .section = {{.hi = omitted ? CAP_HEAD : c->bytes}},
    };
    if (omitted)
        f->disk.section[1] = (struct cap_section){c->bytes - CAP_TAIL, c->bytes, c->tail, c->end};
    cap_layout(f);
    struct cap_cursor cursor = {0};
    cap_feed_marks(f, 0, &cursor, 0, c->data, (size_t)f->disk.section[0].hi);
    f->disk.section[0].end = cursor;
    if (omitted) {
        size_t slot = f->tail_slot;
        const struct cap_section *tail = &f->disk.section[1];
        cursor = tail->begin;
        cap_feed_marks(f, 1, &cursor, tail->lo, c->data + CAP_HEAD + slot, CAP_TAIL - slot);
        cap_feed_marks(f, 1, &cursor, tail->hi - slot, c->data + CAP_HEAD, slot);
    }
}

static int cap_save(struct cap_file *f) {
    size_t first = (size_t)f->disk.section[0].hi;
    size_t slot = f->tail_slot;
    return write_all(f->fd, &f->disk, sizeof(f->disk)) < 0 ||
           write_all(f->fd, f->marks, (size_t)f->data_offset[0] - sizeof(f->disk)) < 0 ||
           write_all(f->fd, f->memory, first) < 0 ||
           (f->disk.sections == 2 &&
            (write_all(f->fd, f->memory + CAP_HEAD + slot, CAP_TAIL - slot) < 0 ||
             write_all(f->fd, f->memory + CAP_HEAD, slot) < 0)) ? -1 : 0;
}

static int cap_cursor_valid(struct cap_cursor before, struct cap_cursor current,
                            uint64_t lo, uint64_t hi) {
    return before.newlines <= current.newlines && current.newlines - before.newlines <= hi - lo &&
           (before.newlines == current.newlines ? before.line_start == current.line_start :
            current.line_start > lo && current.line_start <= hi);
}

static int cap_load(struct cap_file *f) {
    struct stat st;
    struct cap_disk *d = &f->disk;
    if (fstat(f->fd, &st) < 0) return -1;
    if (!S_ISREG(st.st_mode) || (st.st_mode & 0222) ||
        st.st_size < (off_t)sizeof(*d) || st.st_size > 16 * 1024 * 1024) goto invalid;
    if (cap_read_at(f->fd, d, sizeof(*d), 0) < 0) return -1;
    if (d->magic != CAP_MAGIC || d->bytes > INT64_MAX - 1 || d->lines > d->bytes ||
        d->sections != (d->bytes > CAP_HEAD + CAP_TAIL ? 2u : 1u)) goto invalid;
    const struct cap_section *head = &d->section[0], *tail = &d->section[d->sections - 1];
    if (head->lo || head->begin.newlines || head->begin.line_start ||
        head->hi != (d->sections == 2 ? CAP_HEAD : d->bytes) || tail->hi != d->bytes ||
        (d->sections == 2 && (tail->lo != d->bytes - CAP_TAIL ||
         !cap_cursor_valid(head->end, tail->begin, head->hi, tail->lo))) ||
        tail->end.line_start > d->bytes || tail->end.newlines > d->bytes ||
        d->lines != tail->end.newlines + (tail->end.line_start < d->bytes)) goto invalid;
    cap_layout(f);
    unsigned last = (unsigned)d->sections - 1;
    if (st.st_size != f->data_offset[last] + (off_t)(tail->hi - tail->lo)) goto invalid;
    if (cap_read_at(f->fd, f->marks, (size_t)f->data_offset[0] - sizeof(*d), sizeof(*d)) < 0)
        return -1;
    for (unsigned i = 0; i <= last; i++) {
        const struct cap_section *s = &d->section[i];
        struct cap_cursor prev = s->begin;
        uint64_t at = s->lo;
        for (size_t j = 0; j < cap_marks(s); j++) {
            struct cap_cursor cur = f->marks[f->first_mark[i] + j];
            uint64_t next = s->lo + j * CAP_BLOCK;
            if (!cap_cursor_valid(prev, cur, at, next)) goto invalid;
            prev = cur;
            at = next;
        }
        if (!cap_cursor_valid(prev, s->end, at, s->hi)) goto invalid;
    }
    return 0;
invalid:
    errno = EINVAL;
    return -1;
}

static int cap_block(struct cap_file *f, unsigned i, uint64_t at) {
    const struct cap_section *s = &f->disk.section[i];
    uint64_t block = (at - s->lo) / CAP_BLOCK;
    if (f->cached_section == i && f->cached_block == block) return 0;
    uint64_t base = block * CAP_BLOCK;
    f->cached_section = 2;
    size_t size = (size_t)cap_min(CAP_BLOCK, s->hi - s->lo - base);
    if (f->memory && i == 0) {
        f->view = f->memory + base;
    } else if (f->memory) {
        size_t slot = (size_t)((f->tail_slot + base) % CAP_TAIL);
        const unsigned char *tail = f->memory + CAP_HEAD;
        if (size <= CAP_TAIL - slot) f->view = tail + slot;
        else {
            memcpy(f->block, tail + slot, CAP_TAIL - slot);
            memcpy(f->block + CAP_TAIL - slot, tail, size - (CAP_TAIL - slot));
            f->view = f->block;
        }
    } else {
        if (cap_read_at(f->fd, f->block, size, f->data_offset[i] + (off_t)base) < 0) return -1;
        f->view = f->block;
    }
    f->cached_section = i;
    f->cached_block = block;
    return 0;
}

static int cap_at(struct cap_file *f, unsigned i, uint64_t at, struct cap_cursor *out) {
    const struct cap_section *s = &f->disk.section[i];
    if (at == s->hi) { *out = s->end; return 0; }
    uint64_t block = (at - s->lo) / CAP_BLOCK;
    size_t prefix = (size_t)((at - s->lo) % CAP_BLOCK);
    *out = f->marks[f->first_mark[i] + block];
    if (!prefix) return 0;
    if (cap_block(f, i, at) < 0) return -1;
    cap_count(out, s->lo + block * CAP_BLOCK, f->view, prefix);
    return 0;
}

static int cap_line_at(struct cap_file *f, unsigned i, uint64_t line, uint64_t *at) {
    const struct cap_section *s = &f->disk.section[i];
    if (line <= s->begin.newlines + 1) { *at = s->lo; return 0; }
    if (line > s->end.newlines + 1) { *at = s->hi; return 0; }
    uint64_t target = line - 1;
    const struct cap_cursor *marks = f->marks + f->first_mark[i];
    size_t lo = 0, hi = cap_marks(s);
    while (hi - lo > 1) {
        size_t mid = lo + (hi - lo) / 2;
        if (marks[mid].newlines < target) lo = mid;
        else hi = mid;
    }
    uint64_t base = s->lo + lo * CAP_BLOCK;
    if (cap_block(f, i, base) < 0) return -1;
    const unsigned char *p = f->view, *end = p + cap_min(CAP_BLOCK, s->hi - base);
    uint64_t remaining = target - marks[lo].newlines;
    while (p < end && (p = memchr(p, '\n', (size_t)(end - p))) != NULL) {
        p++;
        if (!--remaining) { *at = base + (uint64_t)(p - f->view); return 0; }
    }
    errno = EINVAL;
    return -1;
}

static int cap_copy(struct cap_file *f, unsigned i, uint64_t at, unsigned char *dst, size_t n) {
    const struct cap_section *s = &f->disk.section[i];
    while (n) {
        if (cap_block(f, i, at) < 0) return -1;
        size_t in = (size_t)((at - s->lo) % CAP_BLOCK);
        size_t run = (size_t)cap_min(n, CAP_BLOCK - in);
        memcpy(dst, f->view + in, run);
        at += run;
        dst += run;
        n -= run;
    }
    return 0;
}

__attribute__((format(printf, 2, 3)))
static int cap_printf(struct cap_text *text, const char *format, ...) {
    va_list args;
    va_start(args, format);
    size_t room = sizeof(text->data) - text->used;
    int n = vsnprintf(text->data + text->used, room, format, args);
    va_end(args);
    if (n < 0 || (size_t)n >= room) { errno = EOVERFLOW; return -1; }
    text->used += (size_t)n;
    return 0;
}

/* Replace invalid bytes and terminal controls one-for-one. If a budget cuts
 * a valid UTF-8 sequence, leave that character for the next raw-width page. */
static size_t cap_utf8(char *dst, const unsigned char *src, size_t size, size_t budget) {
    size_t i = 0;
    while (i < size && i < budget) {
        unsigned a = src[i];
        if (a < 128) {
            dst[i++] = (a < 32 && a != '\t') || a == 127 ? '?' : (char)a;
            continue;
        }
        size_t n = a >= 0xc2 && a <= 0xdf ? 2 : a >= 0xe0 && a <= 0xef ? 3 :
                   a >= 0xf0 && a <= 0xf4 ? 4 : 0;
        if (n && n <= size - i) {
            unsigned b = src[i + 1];
            if (b < (a == 0xe0 ? 0xa0u : a == 0xf0 ? 0x90u : 0x80u) ||
                b > (a == 0xedu ? 0x9fu : a == 0xf4 ? 0x8fu : 0xbfu)) n = 0;
            for (size_t j = 2; j < n; j++)
                if (src[i + j] < 0x80 || src[i + j] > 0xbf) { n = 0; break; }
            if (n) {
                if (n > budget - i) break;
                memcpy(dst + i, src + i, n);
                i += n;
                continue;
            }
        }
        dst[i++] = '?';
    }
    return i;
}

struct cap_slice { unsigned section; uint64_t lo, hi; };

/* A line-start search costs at most one indexed block. Normal short lines
 * instead use a bounded prefix and never rescan a block from its beginning. */
static int cap_render(struct cap_file *f, struct cap_text *text, struct cap_slice slice,
                      size_t budget, int both_ends, uint64_t *shown_to, uint64_t *next_line) {
    unsigned i = slice.section;
    const struct cap_section *s = &f->disk.section[i];
    uint64_t at = slice.lo;
    struct cap_cursor begin;
    unsigned char raw[CAP_LINE + 3];
    *shown_to = at;
    if (at == slice.hi) return 0;
    if (cap_at(f, i, at, &begin) < 0) return -1;
    uint64_t first_line = begin.newlines + 1, line = first_line;
    size_t heading_at = text->used;
    /* Reserve the header length conservatively; report the exact range actually rendered. */
    if (budget < 220) { errno = EOVERFLOW; return -1; }
    size_t width = (size_t)cap_min(CAP_LINE, budget - 129);
    char *body = text->data + heading_at + 128;
    size_t used = 0;
    while (at < slice.hi) {
        size_t n = (size_t)cap_min(width + 3, slice.hi - at);
        if (cap_block(f, i, at) < 0) return -1;
        size_t in = (size_t)((at - s->lo) % CAP_BLOCK);
        const unsigned char *source = f->view + in;
        size_t run = (size_t)cap_min(n, CAP_BLOCK - in);
        const unsigned char *lf = memchr(source, '\n', run);
        if (!lf && run < n) {
            if (cap_copy(f, i, at, raw, n) < 0) return -1;
            source = raw;
            lf = memchr(source, '\n', n);
        }
        uint64_t next;
        int newline;
        if (lf) {
            next = at + (uint64_t)(lf - source) + 1;
            newline = 1;
        } else if (slice.hi - at <= n) {
            next = slice.hi;
            newline = 0;
        } else {
            if (source != raw) { memcpy(raw, source, n); source = raw; }
            if (cap_line_at(f, i, line + 1, &next) < 0) return -1;
            newline = next <= slice.hi && line <= s->end.newlines;
            next = cap_min(next, slice.hi);
        }
        if (next <= at) { errno = EINVAL; return -1; }
        uint64_t content_end = next - newline;
        size_t content = (size_t)cap_min(n, content_end - at);
        char rendered[CAP_LINE + 1];
        size_t displayed;
        if (content_end - at <= width) {
            displayed = cap_utf8(rendered, source, content, width);
        } else {
            size_t payload = width - 80;
            displayed = cap_utf8(rendered, source, content, both_ends ? payload / 2 : payload);
            uint64_t suffix = content_end;
            if (both_ends) {
                size_t n = payload / 2;
                suffix -= n;
                if (cap_copy(f, i, suffix, raw, n) < 0) return -1;
                /* The suffix may start inside a UTF-8 sequence. Include those
                 * leading continuation bytes in the exact omission instead. */
                size_t skip = 0;
                while (skip < n && skip < 3 && (raw[skip] & 0xc0) == 0x80) skip++;
                suffix += skip;
            }
            int annotation = snprintf(rendered + displayed, sizeof(rendered) - displayed,
                                      " [display omitted bytes [%" PRIu64 ",%" PRIu64 ")]",
                                      at + displayed, suffix);
            if (annotation < 0 || (size_t)annotation >= sizeof(rendered) - displayed) {
                errno = EOVERFLOW;
                return -1;
            }
            displayed += (size_t)annotation;
            if (both_ends) {
                rendered[displayed++] = ' ';
                size_t n = (size_t)(content_end - suffix);
                displayed += cap_utf8(rendered + displayed,
                                      raw + payload / 2 - n, n, width - displayed);
            }
        }
        if (used + displayed + 1 > budget - 128) break;
        memcpy(body + used, rendered, displayed);
        used += displayed;
        body[used++] = '\n';
        at = next;
        line++;
    }
    *shown_to = at;
    *next_line = line;
    if (!used) return 0;
    if (cap_printf(text, "Lines %" PRIu64 "–%" PRIu64 ", original bytes [%" PRIu64 ",%" PRIu64 "):\n",
                   first_line, line - 1, slice.lo, at) < 0) return -1;
    memmove(text->data + text->used, body, used);
    text->used += used;
    return 0;
}

static int cap_gap(struct cap_file *f, struct cap_text *text) {
    if (f->disk.sections == 1) return 0;
    const struct cap_section *head = &f->disk.section[0], *tail = &f->disk.section[1];
    return cap_printf(text, "Capture omitted original bytes [%" PRIu64 ",%" PRIu64
                      ") (lines %" PRIu64 "–%" PRIu64 ").\n", head->hi, tail->lo,
                      head->end.newlines + 1, tail->begin.newlines + (tail->begin.line_start < tail->lo));
}

static int cap_is_continuation(struct cap_file *f, unsigned i, uint64_t at) {
    if (cap_block(f, i, at) < 0) return -1;
    return (f->view[(at - f->disk.section[i].lo) % CAP_BLOCK] & 0xc0) == 0x80;
}

static int cap_preview(struct cap_file *f, struct cap_text *text, int retained) {
    if (!f->disk.bytes) return 0;
    if (f->disk.bytes <= CAP_THRESHOLD) {
        struct cap_slice whole = {0, 0, f->disk.bytes};
        uint64_t shown_to, next_line;
        if (cap_render(f, text, whole, CAP_DISPLAY - 224, 1, &shown_to, &next_line) < 0) return -1;
        if (shown_to < whole.hi)
            return cap_printf(text, "Preview skipped original bytes [%" PRIu64 ",%" PRIu64 ").\n",
                              shown_to, whole.hi);
        return 0;
    }
    unsigned last = (unsigned)f->disk.sections - 1;
    struct cap_slice head = {0, 0, cap_min(CAP_WINDOW, f->disk.section[0].hi)};
    uint64_t lines_end, shown_to, next_line;
    if (cap_line_at(f, 0, CAP_PREVIEW_LINES + 1, &lines_end) < 0) return -1;
    head.hi = cap_min(head.hi, lines_end);
    if (head.hi < f->disk.section[0].hi) {
        for (unsigned k = 0; k < 3 && head.hi; k++) {
            int continuation = cap_is_continuation(f, 0, head.hi);
            if (continuation < 0) return -1;
            if (!continuation) break;
            head.hi--;
        }
    }
    if (cap_render(f, text, head, CAP_DISPLAY / 2 - 512, 1, &shown_to, &next_line) < 0) return -1;
    head.hi = shown_to;
    if (head.hi == f->disk.bytes) return 0;
    const struct cap_section *end = &f->disk.section[last];
    struct cap_slice tail = {last, end->hi > CAP_WINDOW ? end->hi - CAP_WINDOW : 0, end->hi};
    if (cap_line_at(f, last, f->disk.lines > CAP_PREVIEW_LINES ?
                    f->disk.lines - CAP_PREVIEW_LINES + 1 : 1, &lines_end) < 0) return -1;
    if (tail.lo < lines_end) tail.lo = lines_end;
    if (tail.lo < head.hi) tail.lo = head.hi;
    if (tail.lo > end->lo) {
        for (unsigned k = 0; k < 3 && tail.lo < tail.hi; k++) {
            int continuation = cap_is_continuation(f, last, tail.lo);
            if (continuation < 0) return -1;
            if (!continuation) break;
            tail.lo++;
        }
    }
    if (head.hi < tail.lo) {
        struct cap_cursor before, after;
        if (cap_at(f, 0, head.hi, &before) < 0 || cap_at(f, last, tail.lo, &after) < 0) return -1;
        if (cap_printf(text, "Preview skipped original bytes [%" PRIu64 ",%" PRIu64
                       ") (lines %" PRIu64 "–%" PRIu64 ").\n", head.hi, tail.lo,
                       before.newlines + 1, after.newlines + (after.line_start < tail.lo)) < 0)
            return -1;
    }
    if ((retained && cap_gap(f, text) < 0) ||
        cap_render(f, text, tail, CAP_DISPLAY / 2 - 512, 1, &shown_to, &next_line) < 0) return -1;
    if (shown_to != tail.hi)
        return cap_printf(text, "Preview skipped original bytes [%" PRIu64 ",%" PRIu64 ").\n",
                          shown_to, tail.hi);
    return 0;
}

static int cap_slices(struct cap_file *f, uint64_t first, uint64_t to, struct cap_slice slices[2]) {
    int count = 0;
    for (unsigned i = 0; i < f->disk.sections; i++) {
        struct cap_slice slice = {.section = i};
        if (cap_line_at(f, i, first, &slice.lo) < 0 || cap_line_at(f, i, to, &slice.hi) < 0)
            return -1;
        if (slice.lo != slice.hi) slices[count++] = slice;
    }
    return count;
}

static int cap_line_page(struct cap_file *f, struct cap_text *text, uint64_t line, uint64_t count) {
    uint64_t to = line + count;
    if (cap_printf(text, "Output: %" PRIu64 " original lines, %" PRIu64 " original bytes.\n",
                   f->disk.lines, f->disk.bytes) < 0 || cap_gap(f, text) < 0) return -1;
    struct cap_slice slices[2];
    int n = cap_slices(f, line, to, slices);
    if (n < 0) return -1;
    if (!n && cap_printf(text, "No retained bytes in requested lines [%" PRIu64 ",%" PRIu64 ").\n",
                         line, to) < 0) return -1;
    for (int i = 0; i < n; i++) {
        size_t budget = CAP_PAGE - text->used - 64;
        if (i + 1 < n) budget /= 2;
        uint64_t shown_to, next;
        if (cap_render(f, text, slices[i], budget, 0, &shown_to, &next) < 0) return -1;
        if (shown_to < slices[i].hi) { to = next; break; }
    }
    if (f->disk.sections == 2) {
        const struct cap_section *head = &f->disk.section[0], *tail = &f->disk.section[1];
        uint64_t last_head_line = head->end.newlines + (head->end.line_start < head->hi);
        uint64_t first_tail_line = tail->begin.newlines + 1;
        if (to > last_head_line && to < first_tail_line) to = first_tail_line;
    }
    if (to <= f->disk.lines)
        return cap_printf(text, "Continue with start_line=%" PRIu64 ", tail=false.\n", to);
    return 0;
}

static int cap_raw_page(struct cap_file *f, struct cap_text *text, uint64_t line, uint64_t offset) {
    struct cap_slice slices[2];
    if (cap_gap(f, text) < 0) return -1;
    int count = cap_slices(f, line, line + 1, slices);
    if (count < 0) return -1;
    if (!count) return cap_printf(text, "No retained bytes for original line %" PRIu64 ".\n", line);
    struct cap_cursor cursor;
    if (cap_at(f, slices[0].section, slices[0].lo, &cursor) < 0) return -1;
    uint64_t start = cursor.line_start;
    for (int j = 0; j < count; j++) {
        struct cap_slice slice = slices[j];
        uint64_t at = offset <= slice.lo - start ? slice.lo :
                      offset < slice.hi - start ? start + offset : slice.hi;
        if (at == slice.hi) continue;
        size_t budget = CAP_PAGE - text->used - 240;
        unsigned char raw[CAP_PAGE];
        size_t n = (size_t)cap_min(budget + 3, slice.hi - at);
        if (cap_copy(f, slice.section, at, raw, n) < 0) return -1;
        /* Render the physical newline as the final display newline, not a control byte. */
        int newline = at + n == slice.hi && raw[n - 1] == '\n';
        size_t header_at = text->used;
        char *body = text->data + header_at + 192;
        size_t shown = cap_utf8(body, raw, n - newline, budget);
        uint64_t next = at + shown;
        if (newline && shown == n - 1) next++;
        if (cap_printf(text, "Line %" PRIu64 ", original bytes [%" PRIu64 ",%" PRIu64
                       "), line byte offsets [%" PRIu64 ",%" PRIu64 "):\n",
                       line, at, next, at - start, next - start) < 0) return -1;
        memmove(text->data + text->used, body, shown);
        text->used += shown;
        if (cap_printf(text, "\n") < 0) return -1;
        if (next < slice.hi || j + 1 < count)
            return cap_printf(text, "Continue line %" PRIu64 " with byte_offset=%" PRIu64 ".\n",
                              line, (next < slice.hi ? next : slices[j + 1].lo) - start);
        return 0;
    }
    return cap_printf(text, "No retained bytes at or after byte_offset=%" PRIu64
                      " on original line %" PRIu64 ".\n", offset, line);
}

static int cap_reply(const char *frame, unsigned char kind, const void *data, size_t size) {
    return write_all(STDOUT_FILENO, frame, 5) < 0 || write_all(STDOUT_FILENO, &kind, 1) < 0 ||
           write_all(STDOUT_FILENO, data, size) < 0 ? -1 : 0;
}

static int cap_fault(const char *frame, const char *message, int error) {
    struct cap_text text;
    text.used = 0;
    if (cap_printf(&text, "sandbox: %s%s%s\n", message, error ? ": " : "", error ? strerror(error) : "") < 0)
        return 126;
    (void)cap_reply(frame, 1, text.data, text.used);
    return 0;
}

static int cap_read_command(const char *path, uint64_t start, uint64_t count, int tail,
                            int raw_width, uint64_t offset) {
    struct cap_file file = {.memory = NULL};
    file.fd = cap_open(path, O_RDONLY, 0);
    if (file.fd < 0) return cap_fault(CAP_READ_FRAME, "cannot open output artifact", errno);
    struct cap_text text;
    text.used = 0;
    int result = cap_load(&file);
    if (!result) {
        uint64_t line = tail ? (file.disk.lines > count ? file.disk.lines - count + 1 : 1) : start;
        result = raw_width ? cap_raw_page(&file, &text, line, offset) : cap_line_page(&file, &text, line, count);
    }
    int error = errno;
    close(file.fd);
    if (result < 0) return cap_fault(CAP_READ_FRAME, "cannot read output artifact", error);
    (void)cap_reply(CAP_READ_FRAME, 0, text.data, text.used);
    return 0;
}
