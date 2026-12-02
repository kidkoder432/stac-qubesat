#pragma once

#include "config.h"

// HMC832 SPI and frequency control
void hmc832_sendBytes(uint32_t data, uint8_t addressByte);
bool hmc832_readRegister(uint8_t regAddr, uint32_t& readData);
void hmc832_Set_VCO_Out_Divider(int divisor);
void hmc832_Set_VCO_Frequency(int freqMHz);
void hmc832_Initialize_Microwave_Generator();

// Microwave testing and payload contrast sweep
void testMicrowave();
void runMicrowaveContrastSweep();                                  // full: 1 cycle, 1 sample, 1 MHz (~10 s)
void runMicrowaveQuickSweep();                                     // quick: 2 cycles, 5 samples, 5 MHz (~1 min)
void testMicrowaveLock(int ref_div);                               // prints lock detect at R=1 and at ref_div
void runMicrowaveFineSweep(int ref_div);                           // every fractional step in 2869999998..2870000002 Hz (R=64: 0.0466 Hz)
void runMicrowaveSweep(int num_cycles, int samples_per_freq, int step_mhz);
bool measureSingleFrequencyContrast(uint16_t freq_mhz, float& contrast_out);
