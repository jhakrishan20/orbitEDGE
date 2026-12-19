cmake_minimum_required(VERSION 3.22)
project(orbitedge LANGUAGES CXX)

# ---- Standard & global settings --------------------------------------------
set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Debug CACHE STRING "" FORCE)
endif()

# All executables land in build/bin so the supervisor config can find them.
set(CMAKE_RUNTIME_OUTPUT_DIRECTORY ${CMAKE_BINARY_DIR}/bin)

# Warnings-as-errors is applied per-target via oe_target_warnings() (see below),
# so third-party headers don't fail the build.
add_library(oe_warnings INTERFACE)
target_compile_options(oe_warnings INTERFACE
  -Wall -Wextra -Werror -Wshadow -Wconversion -Wno-error=conversion)

# Optional sanitizers in Debug (BRIEF §10.1). Enable with -DOE_SANITIZE=ON.
option(OE_SANITIZE "Build with ASAN/UBSAN (Debug)" OFF)
if(OE_SANITIZE)
  add_compile_options(-fsanitize=address,undefined -fno-omit-frame-pointer)
  add_link_options(-fsanitize=address,undefined)
endif()

# ---- Dependencies ----------------------------------------------------------
find_package(Threads REQUIRED)
find_package(nlohmann_json REQUIRED)   # apt: nlohmann-json3-dev (CBOR + JSON)

# ---- Components ------------------------------------------------------------
add_subdirectory(contracts)          # header-only frozen contracts (oe_contracts)
add_subdirectory(cpp/common)
add_subdirectory(cpp/contracts_tool) # oe-contracts (cross-language round-trip helper)
add_subdirectory(cpp/sim_fpga)
add_subdirectory(cpp/adapters)
add_subdirectory(cpp/stored)

# ---- Tests ----------------------------------------------------------------
option(OE_BUILD_TESTS "Build C++ unit tests" ON)
if(OE_BUILD_TESTS)
  enable_testing()
  add_subdirectory(cpp/tests)
endif()
