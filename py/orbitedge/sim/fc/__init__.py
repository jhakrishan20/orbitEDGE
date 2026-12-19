"""oe-sim-fc — simulated flight computer (BRIEF §6.11).

M0 responsibilities:
  * own the mission clock (advances at OE_TIME_ACCEL; TIME broadcast added in M2);
  * act as the HK sink (the "all -> FC" path in §6.12), logging each frame received.

ORBIT/ATTITUDE/ACQ_CMD/CONTACT_PLAN and the full ICD arrive in M2.
"""
