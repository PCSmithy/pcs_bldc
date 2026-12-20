#pragma once

/* Includes */
#include "lib_types.h"

#include "IO_COBSFrame.h"
#include "IO_serial.h"

#include "lib_protobuf_config.h"   // project schema bindings: shared_/board_ types

#ifdef __cplusplus
extern "C" {
#endif

/* Defines */

// Telemetry cadence: one board.Telemetry per this many 1 ms passes
// (fw~obs_status_001).
#define APP_SERVER_TELEMETRY_PERIOD_TICKS (100U) // TODO - make this a board-specific config parameter

// Passes from an accepted EnterBootloaderRequest's reply leaving to the entry
// (fw~conn_server_009), so the reply reaches the host first.
#define APP_SERVER_BOOTLOADER_DELAY_TICKS (100U)

// Ring storage past the budget: the ring's own 3-byte record header over the 22
// records a millisecond can hold, plus the one slot that always stays empty.
#define APP_SERVER_TRACE_RING_OVERHEAD_BYTES (67U)
#define APP_SERVER_TRACE_STORAGE_BYTES(budgetBytes) \
    ((budgetBytes) + APP_SERVER_TRACE_RING_OVERHEAD_BYTES)

/* Typedefs */

// One span of protocol-addressable memory (fw~conn_trace_001). base is the
// backing storage for protocol address `start` — equal to `start` on hardware,
// a host allocation in sim/tests.
typedef struct
{
    uint32_t start;    // first protocol address
    uint32_t length;   // bytes
    uintptr_t base;    // backing memory of `start`
} app_server_region_S;

// One watch-table entry; location is the resolved backing pointer.
typedef struct
{
    uintptr_t location;
    uint8_t sizeBytes;   // 1..8
    uint8_t group;       // period group: 0 = 1 cycle, 1 = 20 cycles, 2 = 200 cycles
} app_server_watch_S;

typedef struct
{
    IO_COBSFrame_channel_E frame;   // framed protocol channel served
    IO_serial_channel_E serial;     // underlying port, for connection gating

    // Trace-service resources (fw~conn_trace_001). The board owns the RAM:
    // watchStorage holds 2 * watchCapacity entries (active + staged halves);
    // sampleStorage holds APP_SERVER_TRACE_STORAGE_BYTES(sampleRamBudgetBytes).
    const app_server_region_S * readableRegions;
    uint32_t readableRegionCount;
    const app_server_region_S * writableRegions;
    uint32_t writableRegionCount;
    app_server_watch_S * watchStorage;
    uint32_t watchCapacity;
    uint8_t * sampleStorage;
    uint32_t sampleRamBudgetBytes;
    uint32_t linkBudgetBytesPerS;

    // Board hooks, each NULL on a board without it. handleRequest answers a
    // command: true with the Reply filled, false with the Response verdict.
    bool (*handleRequest)(const board_Request * const request, board_Reply * const reply,
                          shared_Response * const response);
    // nanopb submsg callback for the Request's command arm, run before the arm
    // decodes so a callback field inside it (a Command's setpoints) is armed.
    bool (*prepareCommand)(pb_istream_t * stream, const pb_field_t * field, void ** arg);
    // Fill the periodic board.Telemetry; false skips this period.
    bool (*buildTelemetry)(board_Telemetry * const telemetry);

    // Bootloader entry (fw~conn_server_009), both NULL on a board without one.
    // bootloaderEntryAllowed is the board's verdict, the cause filled on false;
    // enterBootloader does not return on hardware.
    bool (*bootloaderEntryAllowed)(shared_Response * const response);
    void (*enterBootloader)(void);

    // Mask the cycle sampler (fw~conn_trace_004) across a one-shot write
    // (fw~conn_trace_008). NULL where the sampler cannot preempt the server.
    void (*setSamplerMasked)(bool masked);
} app_server_config_S;

/* Public Data Declarations */

extern const app_server_config_S app_server_config;

/* Public Function Declarations */

bool app_server_init(const app_server_config_S * const config);

// call from server task
void app_server_run1ms(void);

// call from the bridge cycle callback, after the commutation step
void app_server_sampleCycle(void);

// Capture one byte of standard-output text for the log stream.
void app_server_logByte(uint8_t byte);
#ifdef __cplusplus
}
#endif
