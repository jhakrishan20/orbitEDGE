# Both adapters share adapter_main.cpp; they differ only in their default name
# (and, from M2, their stream wiring).
add_executable(oe-adapter-sar adapter_main.cpp)
target_compile_definitions(oe-adapter-sar PRIVATE OE_ADAPTER_DEFAULT="oe-adapter-sar")
target_link_libraries(oe-adapter-sar PRIVATE oe_common oe_warnings)

add_executable(oe-adapter-msi adapter_main.cpp)
target_compile_definitions(oe-adapter-msi PRIVATE OE_ADAPTER_DEFAULT="oe-adapter-msi")
target_link_libraries(oe-adapter-msi PRIVATE oe_common oe_warnings)
