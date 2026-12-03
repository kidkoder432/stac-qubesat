// Host test for include/thermostat_logic.h:
//   g++ -std=c++17 -Wall -Iinclude test_thermostat_logic.cpp -o /tmp/test_thermo && /tmp/test_thermo
#include <cmath>
#include <cstdio>
#include "thermostat_logic.h"

static int failures = 0;
#define CHECK(cond) do { if (!(cond)) { printf("FAIL line %d: %s\n", __LINE__, #cond); failures++; } } while (0)

int main() {
  // band: on below 7, off above 15, hold in between
  CHECK(thermoHeaterWanted(true, 6.9f, false) == true);
  CHECK(thermoHeaterWanted(true, 15.1f, true) == false);
  CHECK(thermoHeaterWanted(true, 10.0f, false) == false);  // warming up inside the band, was off: stays off
  CHECK(thermoHeaterWanted(true, 10.0f, true) == true);    // cooling inside the band, was on: stays on
  CHECK(thermoHeaterWanted(true, 7.0f, false) == false);   // exactly 7 is not "below 7"
  CHECK(thermoHeaterWanted(true, 15.0f, true) == true);    // exactly 15 is not "above 15"

  // no valid sensor: OFF, always (even if on, even if the stale temperature was cold)
  CHECK(thermoHeaterWanted(false, -30.0f, true) == false);
  CHECK(thermoHeaterWanted(false, 0.0f, false) == false);

  // plausibility: broken sensors are not temperatures
  CHECK(thermoReadingPlausible(25.0f));
  CHECK(thermoReadingPlausible(-59.0f) && thermoReadingPlausible(119.0f));
  CHECK(!thermoReadingPlausible(NAN));
  CHECK(!thermoReadingPlausible(-100.0f));
  CHECK(!thermoReadingPlausible(300.0f));    // unwired PT1000 reads a huge resistance
  CHECK(!thermoReadingPlausible(-240.0f));   // shorted reads near zero ohms

  // hysteresis over a full cool-down and warm-up: exactly one ON and one OFF, no chatter
  {
    bool on = false;
    int switches = 0;
    for (float t = 20.0f; t >= 4.0f; t -= 0.1f) {
      bool w = thermoHeaterWanted(true, t, on);
      if (w != on) switches++;
      on = w;
    }
    CHECK(on == true && switches == 1);
    for (float t = 4.0f; t <= 20.0f; t += 0.1f) {
      bool w = thermoHeaterWanted(true, t, on);
      if (w != on) switches++;
      on = w;
    }
    CHECK(on == false && switches == 2);
  }

  // jitter around the ON threshold must not chatter (noise +-0.3 C around 7 C, heater already on)
  {
    bool on = true;
    int switches = 0;
    for (int i = 0; i < 100; i++) {
      float t = 7.0f + ((i % 2) ? 0.3f : -0.3f);
      bool w = thermoHeaterWanted(true, t, on);
      if (w != on) switches++;
      on = w;
    }
    CHECK(switches == 0 && on == true);
  }

  // battery: unreadable does not block; cutoff with hysteresis
  CHECK(thermoBatteryAllows(false, 0.0f, false) == true);
  CHECK(thermoBatteryAllows(true, 6.7f, true) == false);
  CHECK(thermoBatteryAllows(true, 7.0f, false) == false);  // between cutoff and resume, was cut: stays cut
  CHECK(thermoBatteryAllows(true, 7.0f, true) == true);    // between, was allowed: stays allowed
  CHECK(thermoBatteryAllows(true, 7.4f, false) == true);
  CHECK(THERMO_BATT_MIN_V >= 6.0f);                        // never below what the PyCubed needs
  CHECK(THERMO_BATT_RESUME_V > THERMO_BATT_MIN_V);

  // constants make sense
  CHECK(THERMO_ON_C < THERMO_OFF_C);
  CHECK(THERMO_STALE_MS > 3 * THERMO_SAMPLE_INTERVAL_MS);
  for (int h = 0; h < 4; h++) CHECK((THERMO_HEATER_RTDS[h] & ~0x7F) == 0);  // only RTD1..7 exist

  printf(failures ? "%d FAILED\n" : "all passed\n", failures);
  return failures ? 1 : 0;
}
