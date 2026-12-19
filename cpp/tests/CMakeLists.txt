# C++ unit tests (GoogleTest). apt: libgtest-dev.
find_package(GTest REQUIRED)
include(GoogleTest)

add_executable(oe_cpp_tests test_hk.cpp)
# Note: oe_warnings is intentionally not applied here — GoogleTest macros trip
# -Werror=conversion/shadow on some toolchains. Our own code is covered elsewhere.
target_link_libraries(oe_cpp_tests PRIVATE oe_common GTest::gtest GTest::gtest_main)

gtest_discover_tests(oe_cpp_tests)
