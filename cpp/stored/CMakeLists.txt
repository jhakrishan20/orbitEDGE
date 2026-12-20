# oe-stored: the product store (BRIEF §6.4–6.6). The core is a library so the C++ unit
# tests can drive it (and kill/recover it) without sockets.
find_package(SQLite3 REQUIRED)   # apt: libsqlite3-dev

add_library(oe_store STATIC fsutil.cpp journal.cpp index_db.cpp segment.cpp store.cpp policy.cpp
            lifecycle.cpp)
target_include_directories(oe_store PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})
target_compile_definitions(oe_store PRIVATE OE_VERSION="0.3.0")
target_link_libraries(oe_store PUBLIC oe_common SQLite::SQLite3 PRIVATE oe_warnings)

add_executable(oe-stored main.cpp)
target_link_libraries(oe-stored PRIVATE oe_store oe_common oe_warnings)
