add_library(hw_bootloader STATIC HW_bootloader.c)
target_include_directories(hw_bootloader PUBLIC ..)
target_link_libraries(hw_bootloader PUBLIC lib_types)
