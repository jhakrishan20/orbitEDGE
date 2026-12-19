add_executable(oe-contracts main.cpp)
target_link_libraries(oe-contracts PRIVATE oe_contracts oe_common nlohmann_json::nlohmann_json)
# Not oe_warnings: offsetof on the ring's atomics trips -Winvalid-offsetof under -Werror.
