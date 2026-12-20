add_library(hw_bootloader STATIC HW_bootloader.c)
target_include_directories(hw_bootloader PUBLIC ..)
target_link_libraries(hw_bootloader
  PUBLIC
    lib_types
  PRIVATE
    stm32g4_hal        # device register definitions + NVIC_SystemReset
)
