#include "thermostat.h"
#include "power.h"
#include "sensors.h"
#include "battery_monitor.h"

// State kept between calls. RTD index 0..6 = RTD1..7, heater index 0..3 = heater 1..4.
static bool g_enabled = true;
static bool g_manual[4] = {false, false, false, false};

static bool g_rtd_valid[7] = {false};         // has a plausible reading ever arrived
static float g_rtd_temp[7] = {0};
static unsigned long g_rtd_read_ms[7] = {0};  // when the last plausible reading arrived
static unsigned long g_rtd_retry_ms[7] = {0}; // do not try again before this time (after a failure)
static bool g_rtd_failing[7] = {false};       // for printing only when this changes

static bool g_batt_known = false;
static float g_batt_v = 0;
static bool g_batt_allows = true;

static unsigned long g_last_sample_ms = 0;
static bool g_started = false;
static int g_next_rtd = 0;

static const int HEATER_PIN[4] = {IN1, IN2, IN3, IN4};

// The RTDs any heater watches. Only these are read: each read resets and reconfigures its ADC.
static unsigned char watchedRtds() {
  unsigned char all = 0;
  for (int h = 0; h < 4; h++) all |= THERMO_HEATER_RTDS[h];
  return all;
}

// INA228 bus voltage: 24-bit register, the value is in bits 23:4, 195.3125 uV per step.
// (Check this against a multimeter once; the "status" diagnostic uses a different scaling.)
static bool readBatteryVolts(float& volts) {
  uint32_t raw = 0;
  if (!readBatteryVoltage(raw)) return false;
  volts = (float)(raw >> 4) * 195.3125e-6f;
  return true;
}

// Reads the next watched, due RTD. Returns after at most one read.
static void sampleOneRtd(unsigned long now) {
  const unsigned char watched = watchedRtds();
  for (int k = 0; k < 7; k++) {
    const int i = (g_next_rtd + k) % 7;
    if (!(watched & (1 << i)) || !rtd_configs[i].enabled) continue;
    if (g_rtd_failing[i] && (long)(now - g_rtd_retry_ms[i]) < 0) continue;  // backing off
    g_next_rtd = (i + 1) % 7;

    float t = 0;
    const bool ok = readRTDTemperatureQuiet(i, t) && thermoReadingPlausible(t);
    if (ok) {
      g_rtd_temp[i] = t;
      g_rtd_valid[i] = true;
      g_rtd_read_ms[i] = now;
      if (g_rtd_failing[i]) Serial.printf("[THERMO] RTD%d reading again: %.1f C\n", i + 1, t);
      g_rtd_failing[i] = false;
    } else {
      if (!g_rtd_failing[i]) Serial.printf("[THERMO] RTD%d: no usable reading\n", i + 1);
      g_rtd_failing[i] = true;
      g_rtd_retry_ms[i] = now + THERMO_RETRY_AFTER_FAIL_MS;
    }
    return;
  }
}

static void applyToHeaters(unsigned long now) {
  for (int h = 0; h < 4; h++) {
    const unsigned char mask = THERMO_HEATER_RTDS[h];
    if (mask == 0 || g_manual[h]) continue;

    bool any_valid = false;
    float coldest = 0;
    for (int i = 0; i < 7; i++) {
      if (!(mask & (1 << i)) || !g_rtd_valid[i]) continue;
      if ((now - g_rtd_read_ms[i]) > THERMO_STALE_MS) continue;  // too old to trust
      if (!any_valid || g_rtd_temp[i] < coldest) coldest = g_rtd_temp[i];
      any_valid = true;
    }

    const bool is_on = digitalRead(HEATER_PIN[h]);
    bool want = thermoHeaterWanted(any_valid, coldest, is_on) && g_batt_allows;
    if (want == is_on) continue;

    setHeater(h + 1, want);
    if (!g_batt_allows && !want)
      Serial.printf("[THERMO] heater %d OFF: battery %.2f V is below the heater cutoff\n", h + 1, g_batt_v);
    else if (!any_valid)
      Serial.printf("[THERMO] heater %d OFF: no valid reading from its RTD(s)\n", h + 1);
    else
      Serial.printf("[THERMO] heater %d %s: coldest RTD %.1f C (on below %.0f, off above %.0f)\n", h + 1,
                    want ? "ON" : "OFF", coldest, THERMO_ON_C, THERMO_OFF_C);
  }
}

void thermostatUpdate() {
  if (!g_enabled) return;
  const unsigned long now = millis();
  if (g_started && (now - g_last_sample_ms) < THERMO_SAMPLE_INTERVAL_MS) return;
  g_last_sample_ms = now;

  if (!g_started) {
    g_started = true;
    // Sensors need the 5 V rail. It stays on from here: a heater controller that lets its sensors
    // power down would be flying blind.
    if (!v5_enabled) {
      Serial.println("[THERMO] starting: enabling the 5 V sensor rail");
      set5V(true);
      delay(500);
    }
  } else if (!v5_enabled) {
    set5V(true);  // someone switched it off; the thermostat needs it
    delay(500);
  }

  float v = 0;
  g_batt_known = readBatteryVolts(v);
  if (g_batt_known) g_batt_v = v;
  const bool was_allowed = g_batt_allows;
  g_batt_allows = thermoBatteryAllows(g_batt_known, g_batt_v, g_batt_allows);
  if (g_batt_allows != was_allowed)
    Serial.printf("[THERMO] battery %.2f V: heaters %s\n", g_batt_v, g_batt_allows ? "allowed again" : "cut off");

  sampleOneRtd(millis());
  applyToHeaters(millis());
}

void thermostatManualOverride(int heater_num) {
  if (heater_num < 1 || heater_num > 4) return;
  if (!g_manual[heater_num - 1])
    Serial.printf("[THERMO] heater %d is under manual control; 'thermo on' hands it back\n", heater_num);
  g_manual[heater_num - 1] = true;
}

void thermostatEnable(bool on) {
  g_enabled = on;
  if (on) {
    for (int h = 0; h < 4; h++) g_manual[h] = false;
    g_started = false;  // sample at once
  }
  Serial.printf("[THERMO] thermostat %s\n", on ? "ON (manual overrides cleared)" : "OFF (heaters keep their current state!)");
}

void thermostatPrintStatus() {
  const unsigned long now = millis();
  Serial.printf("\n--- Thermostat: %s | on below %.1f C, off above %.1f C ---\n", g_enabled ? "ON" : "OFF",
                THERMO_ON_C, THERMO_OFF_C);
  if (g_batt_known)
    Serial.printf("  Battery: %.2f V (heaters %s; cut off below %.1f V, back above %.1f V)\n", g_batt_v,
                  g_batt_allows ? "allowed" : "CUT OFF", THERMO_BATT_MIN_V, THERMO_BATT_RESUME_V);
  else
    Serial.println("  Battery: not readable (heaters are NOT blocked by the battery rule)");
  for (int i = 0; i < 7; i++) {
    if (!(watchedRtds() & (1 << i))) continue;
    if (g_rtd_valid[i])
      Serial.printf("  RTD%d: %.1f C, %lu s ago%s\n", i + 1, g_rtd_temp[i], (now - g_rtd_read_ms[i]) / 1000,
                    g_rtd_failing[i] ? "  (NOW FAILING)" : "");
    else
      Serial.printf("  RTD%d: no reading yet%s\n", i + 1, g_rtd_failing[i] ? "  (failing)" : "");
  }
  for (int h = 0; h < 4; h++) {
    if (THERMO_HEATER_RTDS[h] == 0) continue;
    Serial.printf("  Heater %d: %s%s, watches RTD mask 0x%02X\n", h + 1, digitalRead(HEATER_PIN[h]) ? "ON" : "OFF",
                  g_manual[h] ? " (MANUAL)" : "", THERMO_HEATER_RTDS[h]);
  }
}
