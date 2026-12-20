/* Includes */
#include "HW_bootloader.h"

#include "stm32g4xx_hal.h"

/* Defines */

// The entry marker lives in a backup register, which a system reset leaves alone.
#define HW_BOOTLOADER_MARKER_REG   (TAMP->BKP0R)
#define HW_BOOTLOADER_MARKER       (0xB007AB1EUL)

// System memory: the ROM bootloader's vector table (initial stack, reset entry).
#define HW_BOOTLOADER_ROM_BASE     (0x1FFF0000UL)

#define HW_BOOTLOADER_RESET_FLAGS   (RCC_CSR_LPWRRSTF | RCC_CSR_WWDGRSTF | RCC_CSR_IWDGRSTF | RCC_CSR_SFTRSTF | \
                                     RCC_CSR_BORRSTF | RCC_CSR_PINRSTF | RCC_CSR_OBLRSTF)

#define HW_BOOTLOADER_BACKUP_CLOCKS (RCC_APB1ENR1_PWREN | RCC_APB1ENR1_RTCAPBEN)

/* Private Function Definitions */

// Backup registers answer only with the PWR and RTC bus clocks on, and take
// writes only with the backup domain unlocked.
static void HW_bootloader_private_openBackupDomain(void)
{
    SET_BIT(RCC->APB1ENR1, HW_BOOTLOADER_BACKUP_CLOCKS);
    (void) READ_BIT(RCC->APB1ENR1, HW_BOOTLOADER_BACKUP_CLOCKS);   // the enable takes two bus cycles
    SET_BIT(PWR->CR1, PWR_CR1_DBP);
}

static void HW_bootloader_private_closeBackupDomain(void)
{
    CLEAR_BIT(PWR->CR1, PWR_CR1_DBP);
    CLEAR_BIT(RCC->APB1ENR1, HW_BOOTLOADER_BACKUP_CLOCKS);
}

/* Public Function Definitions */

// [impl->fw~hal_bootloader_002~1]
void HW_bootloader_runAtStartup(void)
{
    // [impl->fw~hal_bootloader_003~1] the ROM bootloader hands over to a
    // written image by a jump, in whatever state it was left. Every reset
    // leaves a cause flag; a start with none is that jump, and a reset from
    // here starts the firmware from a known state.
    if (READ_BIT(RCC->CSR, HW_BOOTLOADER_RESET_FLAGS) == 0U)
    {
        NVIC_SystemReset();
    }
    SET_BIT(RCC->CSR, RCC_CSR_RMVF);

    HW_bootloader_private_openBackupDomain();
    const bool entryRequested = (HW_BOOTLOADER_MARKER_REG == HW_BOOTLOADER_MARKER);
    if (entryRequested)
    {
        HW_BOOTLOADER_MARKER_REG = 0U;
    }
    HW_bootloader_private_closeBackupDomain();

    if (entryRequested)
    {
        const uint32_t * const romVectors = (const uint32_t *) HW_BOOTLOADER_ROM_BASE;
        void (* const romEntry)(void) = (void (*)(void)) romVectors[1];
        __set_MSP(romVectors[0]);
        romEntry();
    }
}

// [impl->fw~hal_bootloader_001~1]
void HW_bootloader_requestEntry(void)
{
    HW_bootloader_private_openBackupDomain();
    HW_BOOTLOADER_MARKER_REG = HW_BOOTLOADER_MARKER;
    NVIC_SystemReset();
}
