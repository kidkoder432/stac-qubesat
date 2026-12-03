#pragma once

// The thermostat's decisions and every constant worth tuning. No Arduino includes, so the rules
// can be tested on a laptop (see test_thermostat_logic.cpp).
//
// PLACEHOLDERS to tune on the bench are marked (?). The 7 and 15 degC come from the team.

// ---- temperature band ---------------------------------------------------------------------
constexpr float THERMO_ON_C = 7.0f;    // heater turns ON when the coldest mapped RTD is below this
constexpr float THERMO_OFF_C = 15.0f;  // ... and OFF when it is above this (between: keep as is)

// A reading outside this range is treated as a broken sensor (unwired PT1000 reads huge, shorted
// reads very low), not as a temperature.
constexpr float THERMO_VALID_MIN_C = -60.0f;
constexpr float THERMO_VALID_MAX_C = 120.0f;

// ---- timing ---------------------------------------------------------------------------------
constexpr unsigned long THERMO_SAMPLE_INTERVAL_MS = 2000;  // one RTD read per interval (each takes ~250 ms)
constexpr unsigned long THERMO_STALE_MS = 60000;           // a reading older than this is not used
constexpr unsigned long THERMO_RETRY_AFTER_FAIL_MS = 30000;  // a failing RTD is retried this rarely

// ---- battery (?) ----------------------------------------------------------------------------
// The PyCubed and the laser driver need 6 V. Heaters sag the pack, so cut them off with margin.
// Tune after measuring the sag with the heaters on.
constexpr float THERMO_BATT_MIN_V = 6.8f;     // heaters off below this
constexpr float THERMO_BATT_RESUME_V = 7.3f;  // heaters allowed again above this

// ---- which RTD controls which heater (?) ------------------------------------------------------
// Bit i set = RTD (i+1) is watched by this heater; the COLDEST valid one decides. 0 = heater unused.
// PLACEHOLDER: heater n watches RTD n. Replace with the real mapping.
constexpr unsigned char THERMO_HEATER_RTDS[4] = {0b0000001, 0b0000010, 0b0000100, 0b0001000};

// ---- the rules ----------------------------------------------------------------------------------
inline bool thermoReadingPlausible(float t) {
  return t == t && t >= THERMO_VALID_MIN_C && t <= THERMO_VALID_MAX_C;  // t == t is false for NaN
}

// Should this heater be on? `coldest_c` is only looked at if `any_valid`.
// No valid reading means OFF: with no sensor, a heater could cook the board.
inline bool thermoHeaterWanted(bool any_valid, float coldest_c, bool currently_on) {
  if (!any_valid) return false;
  if (coldest_c < THERMO_ON_C) return true;
  if (coldest_c > THERMO_OFF_C) return false;
  return currently_on;  // inside the band: change nothing
}

// Battery rule with hysteresis. An unreadable battery does NOT block heating: freezing the battery
// is worse than the small risk of a low reading going unnoticed.
inline bool thermoBatteryAllows(bool known, float volts, bool was_allowed) {
  if (!known) return true;
  if (volts < THERMO_BATT_MIN_V) return false;
  if (volts > THERMO_BATT_RESUME_V) return true;
  return was_allowed;
}
