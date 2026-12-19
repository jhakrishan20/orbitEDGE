# Header-only interface library exposing the frozen contracts to C++ targets.
add_library(oe_contracts INTERFACE)
target_include_directories(oe_contracts INTERFACE ${CMAKE_CURRENT_SOURCE_DIR}/include)
