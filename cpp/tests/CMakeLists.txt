# C++ unit tests (GoogleTest). apt: libgtest-dev.
find_package(GTest REQUIRED)
include(GoogleTest)

add_executable(oe_cpp_tests test_hk.cpp test_contracts.cpp test_ring.cpp test_adapter.cpp
               test_store.cpp)
# Note: oe_warnings is intentionally not applied here — GoogleTest macros trip
# -Werror=conversion/shadow on some toolchains, and offsetof on the ring's atomic
# members warns under -Winvalid-offsetof. Our own code is covered elsewhere.
target_link_libraries(oe_cpp_tests PRIVATE oe_common oe_adapter oe_store oe_contracts
                      GTest::gtest GTest::gtest_main)

gtest_discover_tests(oe_cpp_tests)
