# oe_common: shared building blocks for the C++ data-plane services.
add_library(oe_common STATIC
  src/fc.cpp
  src/hk.cpp
  src/net.cpp
  src/service.cpp
  src/shm_ring.cpp)

target_include_directories(oe_common PUBLIC
  ${CMAKE_CURRENT_SOURCE_DIR}/include)

# rt: shm_open on glibc < 2.34 (Ubuntu 22.04 has 2.35, but keep it portable).
target_link_libraries(oe_common
  PUBLIC oe_contracts nlohmann_json::nlohmann_json Threads::Threads rt
  PRIVATE oe_warnings)
