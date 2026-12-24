/*
 * kai geodesic wire protocol v1, little-endian IEEE binary64.
 * Input: 104-byte header: magic[8]="KAIGEO1\0", u32 version=1,
 * u32 header_bytes=104, i64 layers,height,width, u64 cells,mask_bytes,
 * link_bytes,source_count,step_count,max_queue, f64 seconds,transition_cost.
 * Then step_count records (i32 dy,dx; f64 cost), mask bytes, link bytes,
 * and sorted unique i64 source indices. Masks contain only 0 or 1.
 * Output: magic[8]="KAIGER1\0", u32 version=1,status=0,u64 cells,
 * followed by f64 distances[cells], i64 predecessors[cells].
 * Exit codes: 2 invalid protocol, 3 budget/allocation/deadline, 4 I/O/platform.
 * No result is valid unless exit status is zero and the exact size matches.
 */
#include <float.h>
#include <limits.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define MAX_CELLS UINT64_C(32000000)
#define MAX_QUEUE UINT64_C(1000000)
#define MAX_BYTES UINT64_C(536870912)
#define HEADER_BYTES 104

typedef struct { double distance; int64_t cell; } Item;
typedef struct { int32_t dy, dx; double cost; } Step;
typedef struct { Item *items; uint64_t size, limit; } Heap;
static double started_wall, last_wall, seconds;
static clock_t started_cpu;

static int fail(int code, const char *message) {
    fprintf(stderr, "kai-geodesic: %s\n", message);
    return code;
}

static double wall(void) {
    /* This PC's MinGW libc lacks C11 timespec_get. Portable C gives seconds;
     * subprocess supervision supplies the exact monotonic wall deadline. */
    return (double)time(NULL);
}

static int expired(void) {
    double now = wall();
    double cpu = ((double)clock() - (double)started_cpu) / CLOCKS_PER_SEC;
    if (now > last_wall) last_wall = now;
    return seconds <= 0 || cpu >= seconds || last_wall - started_wall - 1 >= seconds;
}

static uint32_t u32(const unsigned char *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static uint64_t u64(const unsigned char *p) {
    return (uint64_t)u32(p) | ((uint64_t)u32(p + 4) << 32);
}

static double f64(const unsigned char *p) {
    double value;
    memcpy(&value, p, sizeof value);
    return value;
}

static int before(Item a, Item b) {
    return a.distance < b.distance ||
           (a.distance == b.distance && a.cell < b.cell);
}

static int push(Heap *heap, double distance, int64_t cell) {
    uint64_t i;
    Item value;
    if (heap->size == heap->limit) return 0;
    i = heap->size++;
    value.distance = distance;
    value.cell = cell;
    while (i) {
        uint64_t parent = (i - 1) / 2;
        if (!before(value, heap->items[parent])) break;
        heap->items[i] = heap->items[parent];
        i = parent;
    }
    heap->items[i] = value;
    return 1;
}

static Item pop(Heap *heap) {
    Item result = heap->items[0], last = heap->items[--heap->size];
    uint64_t i = 0;
    while (2 * i + 1 < heap->size) {
        uint64_t child = 2 * i + 1;
        if (child + 1 < heap->size &&
            before(heap->items[child + 1], heap->items[child])) child++;
        if (!before(heap->items[child], last)) break;
        heap->items[i] = heap->items[child];
        i = child;
    }
    if (heap->size) heap->items[i] = last;
    return result;
}

static int relax(Heap *heap, const unsigned char *mask, double *dist,
                 int64_t *prev, int64_t from, int64_t to, double cost) {
    double next = dist[from] + cost;
    if (mask[to] && next < dist[to]) {
        if (!push(heap, next, to)) return 0;
        dist[to] = next;
        prev[to] = from;
    }
    return 1;
}

int main(int argc, char **argv) {
    unsigned char header[HEADER_BYTES], step_bytes[16], source_bytes[8];
    unsigned char output[24] = {'K','A','I','G','E','R','1',0,1,0,0,0,0,0,0,0};
    uint64_t layers, height, width, plane, cells, sources, nsteps, queue;
    uint64_t expected, memory, k, iterations = 0;
    uint16_t endian = 1;
    double transition;
    Step steps[8];
    unsigned char *mask = NULL, *links = NULL;
    double *dist = NULL;
    int64_t *prev = NULL, previous_source = -1;
    Heap heap = {NULL, 0, 0};
    FILE *input = NULL, *out = NULL;
    long input_size;
    int status = 0;
    const char *message = "";
    started_wall = last_wall = wall();
    started_cpu = clock();
    if (argc != 3) return fail(2, "expected input and output paths");
    if (started_wall < 0 || started_cpu == (clock_t)-1)
        return fail(4, "clock unavailable");
    if (CHAR_BIT != 8 || sizeof(double) != 8 || DBL_MANT_DIG != 53 ||
        DBL_MAX_EXP != 1024 || *(unsigned char *)&endian != 1)
        return fail(4, "requires little-endian IEEE binary64");
    input = fopen(argv[1], "rb");
    if (!input) return fail(4, "cannot open input");
    /* All lengths and the complete file size are checked before any allocation. */
    if (fseek(input, 0, SEEK_END) || (input_size = ftell(input)) < 0 ||
        fseek(input, 0, SEEK_SET)) {
        status = 4; message = "cannot size input"; goto cleanup;
    }
    if (fread(header, 1, HEADER_BYTES, input) != HEADER_BYTES ||
        memcmp(header, "KAIGEO1", 8) || u32(header + 8) != 1 ||
        u32(header + 12) != HEADER_BYTES) {
        status = 2; message = "invalid or truncated header"; goto cleanup;
    }
    layers = u64(header + 16); height = u64(header + 24);
    width = u64(header + 32); cells = u64(header + 40);
    sources = u64(header + 64); nsteps = u64(header + 72);
    queue = u64(header + 80); seconds = f64(header + 88);
    transition = f64(header + 96);
    if ((layers != 1 && layers != 2) || !height || !width ||
        height > MAX_CELLS || width > MAX_CELLS ||
        height > MAX_CELLS / width / layers) {
        status = 2; message = "invalid or oversized dimensions"; goto cleanup;
    }
    plane = height * width;
    if (cells != plane * layers || u64(header + 48) != cells ||
        u64(header + 56) != plane || sources > cells ||
        nsteps > 8 || !queue || !isfinite(seconds) ||
        !isfinite(transition) || transition < 0) {
        status = 2; message = "inconsistent sizes or invalid costs/budgets"; goto cleanup;
    }
    if (queue > MAX_QUEUE || sources > queue) {
        status = 3; message = "queue budget exceeded"; goto cleanup;
    }
    expected = HEADER_BYTES + nsteps * 16 + cells + plane + sources * 8;
    memory = cells * (1 + sizeof(double) + sizeof(int64_t)) + plane +
             queue * sizeof(Item);
    if (expected != (uint64_t)input_size) {
        status = 2; message = "truncated or trailing payload"; goto cleanup;
    }
    if (memory > MAX_BYTES || memory > SIZE_MAX || expired()) {
        status = 3; message = "memory or deadline budget exceeded"; goto cleanup;
    }
    for (k = 0; k < nsteps; k++) {
        uint64_t j;
        if (fread(step_bytes, 1, 16, input) != 16) {
            status = 2; message = "truncated step"; goto cleanup;
        }
        memcpy(&steps[k].dy, step_bytes, 4);
        memcpy(&steps[k].dx, step_bytes + 4, 4);
        steps[k].cost = f64(step_bytes + 8);
        if (steps[k].dy < -1 || steps[k].dy > 1 ||
            steps[k].dx < -1 || steps[k].dx > 1 ||
            (!steps[k].dy && !steps[k].dx) ||
            !isfinite(steps[k].cost) || steps[k].cost < 0) {
            status = 2; message = "invalid movement"; goto cleanup;
        }
        for (j = 0; j < k; j++) {
            if (steps[j].dy == steps[k].dy && steps[j].dx == steps[k].dx) {
                status = 2; message = "duplicate movement"; goto cleanup;
            }
        }
    }
    mask = malloc((size_t)cells); links = malloc((size_t)plane);
    dist = malloc((size_t)cells * sizeof *dist);
    prev = malloc((size_t)cells * sizeof *prev);
    heap.items = malloc((size_t)queue * sizeof *heap.items);
    heap.limit = queue;
    if (!mask || !links || !dist || !prev || !heap.items) {
        status = 3; message = "allocation budget exhausted"; goto cleanup;
    }
    if (fread(mask, 1, (size_t)cells, input) != cells ||
        fread(links, 1, (size_t)plane, input) != plane) {
        status = 2; message = "truncated masks"; goto cleanup;
    }
    for (k = 0; k < cells; k++) {
        if (!(k % 65536) && expired()) {
            status = 3; message = "deadline exceeded"; goto cleanup;
        }
        if (mask[k] > 1 || (k < plane && links[k] > 1)) {
            status = 2; message = "mask is not boolean"; goto cleanup;
        }
        dist[k] = INFINITY; prev[k] = -1;
    }
    for (k = 0; k < sources; k++) {
        uint64_t source;
        if (fread(source_bytes, 1, 8, input) != 8) {
            status = 2; message = "truncated sources"; goto cleanup;
        }
        source = u64(source_bytes);
        if (source >= cells || !mask[source] ||
            (int64_t)source <= previous_source) {
            status = 2; message = "invalid source indices"; goto cleanup;
        }
        previous_source = (int64_t)source;
        dist[source] = 0; prev[source] = (int64_t)source;
        if (!push(&heap, 0, (int64_t)source)) {
            status = 3; message = "source queue exceeded"; goto cleanup;
        }
        if (!(k % 1024) && expired()) {
            status = 3; message = "deadline exceeded"; goto cleanup;
        }
    }
    while (heap.size) {
        Item current;
        int64_t layer, remainder, y, x;
        if (!(iterations++ % 1024) && expired()) {
            status = 3; message = "deadline exceeded"; goto cleanup;
        }
        current = pop(&heap);
        if (current.distance != dist[current.cell]) continue;
        layer = current.cell / (int64_t)plane;
        remainder = current.cell % (int64_t)plane;
        y = remainder / (int64_t)width; x = remainder % (int64_t)width;
        for (k = 0; k < nsteps; k++) {
            int64_t a = y + steps[k].dy, b = x + steps[k].dx;
            int64_t next;
            if (a < 0 || a >= (int64_t)height || b < 0 || b >= (int64_t)width) continue;
            next = layer * (int64_t)plane + a * (int64_t)width + b;
            if (!relax(&heap, mask, dist, prev, current.cell, next, steps[k].cost)) {
                status = 3; message = "pending queue exceeded"; goto cleanup;
            }
        }
        if (layers == 2 && links[remainder] &&
            !relax(&heap, mask, dist, prev, current.cell,
                   (1 - layer) * (int64_t)plane + remainder, transition)) {
            status = 3; message = "pending queue exceeded"; goto cleanup;
        }
    }
    if (expired()) { status = 3; message = "deadline exceeded"; goto cleanup; }
    out = fopen(argv[2], "wb");
    if (!out) { status = 4; message = "cannot open output"; goto cleanup; }
    for (k = 0; k < 8; k++) output[16 + k] = (unsigned char)(cells >> (8 * k));
    if (fwrite(output, 1, sizeof output, out) != sizeof output ||
        fwrite(dist, sizeof *dist, (size_t)cells, out) != cells ||
        fwrite(prev, sizeof *prev, (size_t)cells, out) != cells) {
        status = 4; message = "output write failed"; goto cleanup;
    }
    if (expired()) { status = 3; message = "deadline exceeded"; }
cleanup:
    if (input && fclose(input) && !status) { status = 4; message = "input close failed"; }
    if (out && fclose(out) && !status) { status = 4; message = "output close failed"; }
    free(mask); free(links); free(dist); free(prev); free(heap.items);
    return status ? fail(status, message) : 0;
}
