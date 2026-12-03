#pragma once

#include "config.h"
#include "thermostat_logic.h"

// Heater thermostat. Call thermostatUpdate() on EVERY pass of loop(); it does nothing until a
// sample is due, then reads ONE RTD and applies the rule to every heater.
void thermostatUpdate();

// A person (console) or the PyCubed (UART) commanded this heater: leave it alone until
// thermostatEnable(true) hands control back. heater_num 1..4.
void thermostatManualOverride(int heater_num);

// false: the thermostat does nothing. true: it runs, and every manual override is cleared.
void thermostatEnable(bool on);

void thermostatPrintStatus();
