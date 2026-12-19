# oe_common: shared building blocks for the C++ data-plane services.
add_library(oe_common STATIC
  src/hk.cpp
  src/service.cpp)

target_include_directories(oe_common PUBLIC
  ${CMAKE_CURRENT_SOURCE_DIR}/include)

target_link_libraries(oe_common
  PUBLIC nlohmann_json::nlohmann_json Threads::Threads
  PRIVATE oe_warnings)
