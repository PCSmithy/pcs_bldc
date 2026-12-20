/* Includes */
#include "HW_bootloader.h"

/* Typedefs */

// The marker and the resets asked for, read by the SIL tests.
typedef struct
{
    bool markerSet;
    uint32_t resetCount;
} HW_bootloader_data_S;

/* Private Data Definitions */

// Written and never read here: kept for the SIL, which reads it by name.
static HW_bootloader_data_S HW_bootloader_data __attribute__((used));
static HW_bootloader_data_S * const data = &HW_bootloader_data;

/* Public Function Definitions */

// [impl->fw~hal_bootloader_002~1] there is no ROM to start: the marker clears.
void HW_bootloader_runAtStartup(void)
{
    data->markerSet = false;
}

// [impl->fw~hal_bootloader_001~1]
void HW_bootloader_requestEntry(void)
{
    data->markerSet = true;
    data->resetCount++;
}
