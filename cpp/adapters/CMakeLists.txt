# Both adapters share the Adapter implementation; they differ only in their default
# component name. The stream each serves comes from config (adapter.stream).
add_library(oe_adapter STATIC adapter.cpp)
target_include_directories(oe_adapter PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})
target_link_libraries(oe_adapter PUBLIC oe_common PRIVATE oe_warnings)

add_executable(oe-adapter-sar adapter_main.cpp)
target_compile_definitions(oe-adapter-sar PRIVATE OE_ADAPTER_DEFAULT="oe-adapter-sar")
target_link_libraries(oe-adapter-sar PRIVATE oe_adapter oe_warnings)

add_executable(oe-adapter-msi adapter_main.cpp)
target_compile_definitions(oe-adapter-msi PRIVATE OE_ADAPTER_DEFAULT="oe-adapter-msi")
target_link_libraries(oe-adapter-msi PRIVATE oe_adapter oe_warnings)
