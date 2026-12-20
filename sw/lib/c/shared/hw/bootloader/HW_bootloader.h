#pragma once

/* Includes */
#include "lib_types.h"

#ifdef __cplusplus
extern "C" {
#endif

// Entry into the MCU's ROM system bootloader, which serves USB DFU.
// Single-instance with nothing to configure, so no per-target header.

/* Public Function Declarations */

// Start the ROM bootloader when the last reset was an entry request. Call
// first at startup, before any clock or peripheral is configured.
void HW_bootloader_runAtStartup(void);

// Restart the MCU into the ROM bootloader. Does not return on hardware.
void HW_bootloader_requestEntry(void);
#ifdef __cplusplus
}
#endif
