/*
 * kai routing kernel: one routing job on a prepared multi-layer grid.
 * Wire protocol kai.route-wire/2: little-endian two's-complement integers
 * and IEEE binary64; scripts/kailib/pcb_route_native.py is its only writer.
 *
 * Input: 144-byte header
 *   magic[8]="KAIRTQ2\0", u32 version=2, u32 header_bytes=144,
 *   i64 layers, height, width, u64 cells (=layers*height*width),
 *   u64 plane (=height*width), u64 via_kinds (<=8),
 *   i64 bend45, bend90, bend135 (turn cost, -1 = turn forbidden),
 *   u64 max_queue, max_expansions, max_path, max_bytes, f64 seconds,
 *   u64 max_vias (UINT64_MAX = uncapped compatibility), max_labels;
 * then layers x {i64 orthogonal, diagonal} step costs (>= 1),
 * via_kinds x {i64 layer_a, layer_b, cost} (layer_a < layer_b, unique pairs),
 * and the cell arrays in C order [layer][y][x] (vias: [y][x]):
 *   u8 blocked[cells] 0/1, u8 allowed[cells] (bit d: direction d),
 *   u32 soft[cells] (cost of entering the cell by a move),
 *   u8 start[cells] (0 = not a start, else 1 + initial state),
 *   u8 goal[cells] 0/1, u8 vias[plane] (bit k: via kind k may sit here).
 * Every cost is an integer in 0..1e9.
 * Directions 0..7 are E, NE, N, NW, W, SW, S, SE (x grows E, y grows S);
 * state 8 has no direction (a start without one, or just after a via).
 *
 * Moves: from (layer, y, x, d) in direction n to the neighbour cell when
 * both cells allow n, the neighbour is not blocked, a diagonal move's two
 * side cells are not blocked and the turn from d to n (0..4 x 45 degrees)
 * is not forbidden (180 degrees always is; state 8 turns freely). Cost:
 * the layer's step cost + the turn's bend cost + the entered cell's soft
 * cost. A via of kind k joins layer_a and layer_b in one cell whose vias
 * bit k is set; the landing cell must not be blocked; it costs the kind's
 * cost and leaves state 8. Starts and goals are unblocked cells; the search
 * ends when it expands a goal cell in any state.
 *
 * Search: resource-constrained A* with nondominated (cost, physical vias)
 * labels per state and consistent octile lower bound. A separate NONE-after-
 * via state merges consecutive layer transitions into one physical via;
 * a start with NONE has not used a via. Moves end that via run. Immutable
 * labels keep ancestry even after domination. All labels (including retired
 * ancestors), pending queue, expansions, path, memory and time are bounded.
 * Uncapped callers use cost-only dominance. Ties prefer (f,h,wire state,used,
 * label index), relax moves 0..7 then via kinds in input order.
 *
 * Output: 40-byte header magic[8]="KAIRTR2\0", u32 version=2,
 * u32 status (0 routed, 1 no path), u64 expansions, i64 cost (-1 without
 * a path), u64 steps; then steps x i64 state from the start to the goal.
 * Exit codes: 0 result written, 2 invalid protocol or input, 3 budget
 * (memory, queue, expansions, path length), 4 I/O or platform, 5 deadline.
 * Sizes are checked in 64-bit arithmetic and the memory of every allocation
 * is bounded by max_bytes before any is made. No result is valid unless the
 * exit status is zero and the output size is exact.
 */
#include <float.h>
#include <limits.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define MAX_LAYERS 32
#define MAX_KINDS 8
#define MAX_CELLS UINT64_C(32000000)
#define MAX_QUEUE UINT64_C(32000000)
#define MAX_PATH UINT64_C(4000000)
#define MAX_BYTES UINT64_C(2147483648)
#define MAX_COST INT64_C(1000000000)
#define HEADER_BYTES 144
#define RESULT_BYTES 40
#define STATES 9
#define NONE 8
#define SEARCH_STATES 10
#define VIA_STATE 9
#define CELL_BYTES 8
#define MAX_LABELS UINT64_C(32000000)

typedef struct { int64_t f, h, state, label; uint64_t used; } Item;
typedef struct {
    int64_t state, cost, parent, next;
    uint64_t used;
    unsigned char retired, closed;
} Label;
_Static_assert(sizeof(Label) == 48 && sizeof(Item) == 40, "unexpected label/queue allocation sizes");

static const int DX[8] = {1, 1, 0, -1, -1, -1, 0, 1};
static const int DY[8] = {0, -1, -1, -1, 0, 1, 1, 1};
static Item *heap;
static uint64_t heap_size, heap_limit;
static int64_t *heads;
static Label *labels;
static uint64_t label_count, label_limit;
static int relax_failure = 3;
static int64_t goal_y0, goal_y1, goal_x0, goal_x1, h_orthogonal, h_diagonal;
static clock_t started;
static double seconds;

static int fail(int code, const char *message) {
    fprintf(stderr, "kai-route: %s\n", message);
    return code;
}

static int expired(void) {
    /* MSVC's clock() is the monotonic wall time since process start (the
     * UCRT reads QueryPerformanceCounter), not processor time; build.py uses
     * MSVC only. The adapter's process timeout is the exact outer deadline. */
    clock_t now = clock();
    return now == (clock_t)-1 || (double)(now - started) / CLOCKS_PER_SEC >= seconds;
}

static uint32_t u32(const unsigned char *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static uint64_t u64(const unsigned char *p) {
    return (uint64_t)u32(p) | ((uint64_t)u32(p + 4) << 32);
}

static int64_t i64(const unsigned char *p) {
    uint64_t value = u64(p);
    int64_t result;
    memcpy(&result, &value, sizeof result);
    return result;
}

static double f64(const unsigned char *p) {
    double value;
    memcpy(&value, p, sizeof value);
    return value;
}

static void put64(unsigned char *p, uint64_t value) {
    int k;
    for (k = 0; k < 8; k++) p[k] = (unsigned char)(value >> (8 * k));
}

static int before(const Item *a, const Item *b) {
    if (a->f != b->f) return a->f < b->f;
    if (a->h != b->h) return a->h < b->h;
    if (a->state != b->state) return a->state < b->state;
    if (a->used != b->used) return a->used < b->used;
    return a->label < b->label;
}

/* Keep only cost/resource nondominated live labels. Parents never mutate. */
static int relax(int64_t to, int64_t cost, uint64_t used, int64_t from, int64_t h) {
    Item item;
    uint64_t i;
    int64_t at;
    Label *label;
    if (expired()) { relax_failure = 5; return 0; }
    /* A NONE start with fewer vias also dominates an after-via label:
     * its next via consumes at most the saved resource. This prevents
     * zero-cost via cycles returning to the start's identical wire state. */
    if (to % SEARCH_STATES == VIA_STATE) {
        for (at = heads[to - 1]; at >= 0; at = labels[at].next) {
            label = &labels[at];
            if (!label->retired && label->cost <= cost && label->used < used) return 1;
        }
    }
    for (at = heads[to]; at >= 0; at = labels[at].next) {
        if (expired()) { relax_failure = 5; return 0; }
        label = &labels[at];
        if (!label->retired && label->cost <= cost && label->used <= used) return 1;
    }
    if (heap_size == heap_limit || label_count == label_limit) return 0;
    for (at = heads[to]; at >= 0; at = labels[at].next) {
        if (expired()) { relax_failure = 5; return 0; }
        label = &labels[at];
        if (cost <= label->cost && used <= label->used) label->retired = 1;
    }
    item.label = (int64_t)label_count++;
    label = &labels[item.label];
    label->state = to; label->cost = cost; label->used = used;
    label->parent = from; label->next = heads[to];
    label->retired = 0; label->closed = 0;
    heads[to] = item.label;
    item.f = cost + h;
    item.h = h;
    item.state = (to / SEARCH_STATES) * STATES +
                 (to % SEARCH_STATES == VIA_STATE ? NONE : to % SEARCH_STATES);
    item.used = used;
    i = heap_size++;
    while (i) {
        uint64_t up = (i - 1) / 2;
        if (!before(&item, &heap[up])) break;
        heap[i] = heap[up];
        i = up;
    }
    heap[i] = item;
    return 1;
}

static Item pop(void) {
    Item top = heap[0], last = heap[--heap_size];
    uint64_t i = 0;
    while (2 * i + 1 < heap_size) {
        uint64_t child = 2 * i + 1;
        if (child + 1 < heap_size && before(&heap[child + 1], &heap[child])) child++;
        if (!before(&heap[child], &last)) break;
        heap[i] = heap[child];
        i = child;
    }
    if (heap_size) heap[i] = last;
    return top;
}

/* Octile distance to the goal box at the cheapest layer's step costs. It is
 * consistent (no move or via lowers it by more than its cost) because
 * h_orthogonal <= min(orthogonal, diagonal) and
 * h_orthogonal <= h_diagonal <= min(diagonal, 2 * h_orthogonal). */
static int64_t heuristic(int64_t y, int64_t x) {
    int64_t dy = y < goal_y0 ? goal_y0 - y : y > goal_y1 ? y - goal_y1 : 0;
    int64_t dx = x < goal_x0 ? goal_x0 - x : x > goal_x1 ? x - goal_x1 : 0;
    int64_t low = dy < dx ? dy : dx, high = dy < dx ? dx : dy;
    return low * h_diagonal + (high - low) * h_orthogonal;
}

int main(int argc, char **argv) {
    unsigned char header[HEADER_BYTES], record[24], result[RESULT_BYTES] = {0};
    uint16_t endian = 1;
    int64_t layers, height, width, bend[5], step[MAX_LAYERS][2], kind[MAX_KINDS][3];
    int64_t orthogonal_min = MAX_COST, diagonal_min = MAX_COST, found = -1, total = -1;
    uint64_t plane, cells, states, kinds, max_queue, max_expansions, max_path, max_bytes, max_vias;
    uint64_t expected, memory, k, starts = 0, goals = 0, expansions = 0, iterations = 0, steps = 0;
    long long input_size;
    unsigned char *blocked = NULL, *allowed = NULL, *start = NULL, *goal = NULL, *vias = NULL;
    uint32_t *soft = NULL;
    int64_t *path = NULL;
    FILE *input = NULL, *out = NULL;
    int status = 0;
    const char *message = "";
    started = clock();
    if (argc != 3) return fail(2, "expected input and output paths");
    if (started == (clock_t)-1) return fail(4, "clock unavailable");
    if (CHAR_BIT != 8 || sizeof(double) != 8 || DBL_MANT_DIG != 53 ||
        DBL_MAX_EXP != 1024 || *(unsigned char *)&endian != 1)
        return fail(4, "requires little-endian IEEE binary64");
    input = fopen(argv[1], "rb");
    if (!input) return fail(4, "cannot open input");
    /* Every length and the complete file size are checked before allocation. */
    if (_fseeki64(input, 0, SEEK_END) || (input_size = _ftelli64(input)) < 0 ||
        _fseeki64(input, 0, SEEK_SET)) {
        status = 4; message = "cannot size input"; goto cleanup;
    }
    if (fread(header, 1, HEADER_BYTES, input) != HEADER_BYTES ||
        memcmp(header, "KAIRTQ2", 8) || u32(header + 8) != 2 ||
        u32(header + 12) != HEADER_BYTES) {
        status = 2; message = "invalid or truncated header"; goto cleanup;
    }
    layers = i64(header + 16); height = i64(header + 24); width = i64(header + 32);
    kinds = u64(header + 56);
    bend[0] = 0; bend[1] = i64(header + 64); bend[2] = i64(header + 72);
    bend[3] = i64(header + 80); bend[4] = -1;
    max_queue = u64(header + 88); max_expansions = u64(header + 96);
    max_path = u64(header + 104); max_bytes = u64(header + 112);
    seconds = f64(header + 120);
    max_vias = u64(header + 128); label_limit = u64(header + 136);
    if (layers < 1 || layers > MAX_LAYERS || height < 1 || width < 1 ||
        (uint64_t)height > MAX_CELLS || (uint64_t)width > MAX_CELLS ||
        (uint64_t)height > MAX_CELLS / (uint64_t)width / (uint64_t)layers) {
        status = 2; message = "invalid or oversized dimensions"; goto cleanup;
    }
    plane = (uint64_t)height * (uint64_t)width;
    cells = plane * (uint64_t)layers;
    states = cells * SEARCH_STATES;
    if (u64(header + 40) != cells || u64(header + 48) != plane || kinds > MAX_KINDS ||
        !max_queue || !max_expansions || !max_path || !max_bytes || !label_limit || !isfinite(seconds)) {
        status = 2; message = "inconsistent sizes or invalid budgets"; goto cleanup;
    }
    for (k = 1; k < 4; k++) {
        if (bend[k] != -1 && (bend[k] < 0 || bend[k] > MAX_COST)) {
            status = 2; message = "invalid bend cost"; goto cleanup;
        }
    }
    if (max_queue > MAX_QUEUE || max_path > MAX_PATH || label_limit > MAX_LABELS) {
        status = 3; message = "queue, label or path budget exceeds the kernel limit"; goto cleanup;
    }
    if (seconds <= 0 || expired()) {
        status = 5; message = "deadline exceeded"; goto cleanup;
    }
    expected = HEADER_BYTES + (uint64_t)layers * 16 + kinds * 24 + cells * CELL_BYTES + plane;
    if (expected != (uint64_t)input_size) {
        status = 2; message = "truncated or trailing payload"; goto cleanup;
    }
    /* cells <= 32e6 and both budgets are capped, so no term can overflow. */
    memory = cells * CELL_BYTES + plane + states * sizeof(int64_t) +
             label_limit * sizeof(Label) + max_queue * sizeof(Item) + max_path * sizeof(int64_t);
    if (memory > max_bytes || memory > MAX_BYTES || memory > SIZE_MAX) {
        status = 3; message = "memory budget exceeded"; goto cleanup;
    }
    for (k = 0; k < (uint64_t)layers; k++) {
        if (fread(record, 1, 16, input) != 16) {
            status = 2; message = "truncated step costs"; goto cleanup;
        }
        step[k][0] = i64(record); step[k][1] = i64(record + 8);
        if (step[k][0] < 1 || step[k][0] > MAX_COST || step[k][1] < 1 || step[k][1] > MAX_COST) {
            status = 2; message = "invalid step cost"; goto cleanup;
        }
        if (step[k][0] < orthogonal_min) orthogonal_min = step[k][0];
        if (step[k][1] < diagonal_min) diagonal_min = step[k][1];
    }
    for (k = 0; k < kinds; k++) {
        uint64_t j;
        if (fread(record, 1, 24, input) != 24) {
            status = 2; message = "truncated via kinds"; goto cleanup;
        }
        kind[k][0] = i64(record); kind[k][1] = i64(record + 8); kind[k][2] = i64(record + 16);
        if (kind[k][0] < 0 || kind[k][0] >= kind[k][1] || kind[k][1] >= layers ||
            kind[k][2] < 0 || kind[k][2] > MAX_COST) {
            status = 2; message = "invalid via kind"; goto cleanup;
        }
        for (j = 0; j < k; j++) {
            if (kind[j][0] == kind[k][0] && kind[j][1] == kind[k][1]) {
                status = 2; message = "duplicate via kind"; goto cleanup;
            }
        }
    }
    blocked = malloc((size_t)cells); allowed = malloc((size_t)cells);
    soft = malloc((size_t)cells * sizeof *soft); start = malloc((size_t)cells);
    goal = malloc((size_t)cells); vias = malloc((size_t)plane);
    heads = malloc((size_t)states * sizeof *heads);
    labels = malloc((size_t)label_limit * sizeof *labels);
    heap = malloc((size_t)max_queue * sizeof *heap);
    heap_limit = max_queue;
    if (!blocked || !allowed || !soft || !start || !goal || !vias || !heads || !labels || !heap) {
        status = 3; message = "allocation failed"; goto cleanup;
    }
    if (fread(blocked, 1, (size_t)cells, input) != cells ||
        fread(allowed, 1, (size_t)cells, input) != cells ||
        fread(soft, sizeof *soft, (size_t)cells, input) != cells ||
        fread(start, 1, (size_t)cells, input) != cells ||
        fread(goal, 1, (size_t)cells, input) != cells ||
        fread(vias, 1, (size_t)plane, input) != plane) {
        status = 2; message = "truncated cell arrays"; goto cleanup;
    }
    goal_y0 = height; goal_y1 = -1; goal_x0 = width; goal_x1 = -1;
    for (k = 0; k < cells; k++) {
        if (!(k & 65535) && expired()) {
            status = 5; message = "deadline exceeded"; goto cleanup;
        }
        if (blocked[k] > 1 || goal[k] > 1 || start[k] > STATES || soft[k] > MAX_COST) {
            status = 2; message = "invalid cell value"; goto cleanup;
        }
        if ((start[k] || goal[k]) && blocked[k]) {
            status = 2; message = "start or goal cell is blocked"; goto cleanup;
        }
        if (start[k]) starts++;
        if (goal[k]) {
            int64_t y = (int64_t)((k % plane) / (uint64_t)width);
            int64_t x = (int64_t)((k % plane) % (uint64_t)width);
            goals++;
            if (y < goal_y0) goal_y0 = y;
            if (y > goal_y1) goal_y1 = y;
            if (x < goal_x0) goal_x0 = x;
            if (x > goal_x1) goal_x1 = x;
        }
    }
    for (k = 0; k < plane; k++) {
        if (vias[k] >> kinds) {
            status = 2; message = "via bit without a via kind"; goto cleanup;
        }
    }
    if (!starts || !goals) {
        status = 2; message = "no start or no goal cell"; goto cleanup;
    }
    for (k = 0; k < states; k++) {
        if (!(k & 65535) && expired()) {
            status = 5; message = "deadline exceeded"; goto cleanup;
        }
        heads[k] = -1;
    }
    h_orthogonal = orthogonal_min < diagonal_min ? orthogonal_min : diagonal_min;
    h_diagonal = diagonal_min < 2 * orthogonal_min ? diagonal_min : 2 * orthogonal_min;
    for (k = 0; k < cells; k++) {
        int64_t remainder = (int64_t)(k % plane);
        if (!(k & 65535) && expired()) {
            status = 5; message = "deadline exceeded"; goto cleanup;
        }
        if (start[k] && !relax((int64_t)k * SEARCH_STATES + (start[k] - 1), 0, 0, -1,
                               heuristic(remainder / width, remainder % width))) {
            status = relax_failure;
            message = status == 5 ? "deadline exceeded" : "queue or label budget exceeded by the starts";
            goto cleanup;
        }
    }
    while (heap_size) {
        Item current;
        int64_t s, cell, layer, remainder, y, x, base, d, cost;
        Label *label;
        int n;
        if (!(iterations++ & 1023) && expired()) {
            status = 5; message = "deadline exceeded"; goto cleanup;
        }
        current = pop();
        label = &labels[current.label];
        s = label->state;
        if (label->retired || label->closed) continue;
        if (expansions == max_expansions) {
            status = 3; message = "expansion budget exceeded"; goto cleanup;
        }
        label->closed = 1;
        expansions++;
        d = s % SEARCH_STATES; cell = s / SEARCH_STATES;
        layer = cell / (int64_t)plane; remainder = cell % (int64_t)plane;
        y = remainder / width; x = remainder % width;
        base = layer * (int64_t)plane;
        if (goal[cell]) { found = current.label; break; }
        cost = label->cost;
        for (n = 0; n < 8; n++) {
            int64_t turn = 0, y2 = y + DY[n], x2 = x + DX[n], next;
            int diagonal = DX[n] && DY[n];
            if (d < NONE) {
                int t = abs(n - (int)d);
                if (t > 4) t = 8 - t;
                if (bend[t] < 0) continue;
                turn = bend[t];
            }
            if (y2 < 0 || y2 >= height || x2 < 0 || x2 >= width) continue;
            next = base + y2 * width + x2;
            if (!((allowed[cell] >> n) & 1) || !((allowed[next] >> n) & 1) || blocked[next]) continue;
            if (diagonal && (blocked[base + y * width + x2] || blocked[base + y2 * width + x])) continue;
            if (!relax(next * SEARCH_STATES + n, cost + step[layer][diagonal] + turn + soft[next],
                       label->used, current.label,
                       heuristic(y2, x2))) {
                status = relax_failure;
                message = status == 5 ? "deadline exceeded" : "queue or label budget exceeded";
                goto cleanup;
            }
        }
        for (n = 0; n < (int)kinds; n++) {
            int64_t other, landing;
            uint64_t used = label->used;
            int64_t direction = NONE;
            if (!((vias[remainder] >> n) & 1)) continue;
            if (layer == kind[n][0]) other = kind[n][1];
            else if (layer == kind[n][1]) other = kind[n][0];
            else continue;
            landing = other * (int64_t)plane + remainder;
            if (blocked[landing]) continue;
            if (max_vias != UINT64_MAX) {
                if (d != VIA_STATE) {
                    if (used == max_vias) continue;
                    used++;
                }
                direction = VIA_STATE;
            }
            if (!relax(landing * SEARCH_STATES + direction, cost + kind[n][2], used,
                       current.label, current.h)) {
                status = relax_failure;
                message = status == 5 ? "deadline exceeded" : "queue or label budget exceeded";
                goto cleanup;
            }
        }
    }
    if (expired()) { status = 5; message = "deadline exceeded"; goto cleanup; }
    if (found >= 0) {
        int64_t s;
        total = labels[found].cost;
        for (s = found; s >= 0 && steps <= max_path; s = labels[s].parent) steps++;
        if (steps > max_path) {
            status = 3; message = "path exceeds max_path"; goto cleanup;
        }
        path = malloc((size_t)steps * sizeof *path);
        if (!path) { status = 3; message = "allocation failed"; goto cleanup; }
        k = steps;
        for (s = found; s >= 0; s = labels[s].parent) {
            int64_t state = labels[s].state, d = state % SEARCH_STATES;
            path[--k] = (state / SEARCH_STATES) * STATES + (d == VIA_STATE ? NONE : d);
        }
    }
    out = fopen(argv[2], "wb");
    if (!out) { status = 4; message = "cannot open output"; goto cleanup; }
    memcpy(result, "KAIRTR2", 8);
    result[8] = (unsigned char)2;
    result[12] = (unsigned char)(found >= 0 ? 0 : 1);
    put64(result + 16, expansions);
    put64(result + 24, (uint64_t)total);
    put64(result + 32, steps);
    if (fwrite(result, 1, RESULT_BYTES, out) != RESULT_BYTES ||
        (steps && fwrite(path, sizeof *path, (size_t)steps, out) != steps)) {
        status = 4; message = "output write failed"; goto cleanup;
    }
    if (expired()) { status = 5; message = "deadline exceeded"; }
cleanup:
    if (input && fclose(input) && !status) { status = 4; message = "input close failed"; }
    if (out && fclose(out) && !status) { status = 4; message = "output close failed"; }
    free(blocked); free(allowed); free(soft); free(start); free(goal); free(vias);
    free(heads); free(labels); free(heap); free(path);
    return status ? fail(status, message) : 0;
}
