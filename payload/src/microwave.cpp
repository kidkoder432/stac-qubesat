#include "microwave.h"
#include "power.h"
#include "sensors.h"
#include "command_interface.h"
#include "soc/gpio_sig_map.h"
#include "esp_rom_gpio.h"

// The microwave chip's SPI object (SPI) and the AD4130's (RTD_SPI) are both on the ESP32-S3's FSPI
// peripheral. Whichever begin() ran last owns the MISO input, so once the photodiode ADC has been
// started, HMC832 reads would come from the ADC's pin and return zeros. Writes are unaffected (the
// clock and data outputs go to both sets of pads, and SEN is driven by hand). So a read points MISO at
// the HMC832 for its duration and puts it back for the ADC afterwards.
static inline void spiMisoFrom(int pin) { esp_rom_gpio_connect_in_signal(pin, FSPIQ_IN_IDX, false); }

// The same sharing sends the ADC's clock and data to the HMC832's SCK and SDI pads. This connects or
// disconnects those two pads from the FSPI signals (disconnected = plain GPIO outputs, idle low).
static void micPadsConnected(bool on) {
  const int sig_clk = on ? FSPICLK_OUT_IDX : SIG_GPIO_OUT_IDX;
  const int sig_mosi = on ? FSPID_OUT_IDX : SIG_GPIO_OUT_IDX;
  esp_rom_gpio_connect_out_signal(MIC_SCK, sig_clk, false, false);
  esp_rom_gpio_connect_out_signal(MIC_SDI, sig_mosi, false, false);
}

// Connects the microwave chip's SCK and SDI pads for the length of one transfer, and disconnects them
// afterwards, so the ADC's SPI traffic (same peripheral, same signals) never reaches the chip. With the
// pads connected during ADC reads, the chip's lock detect read 0 until its next register write.
// Only matters once the ADC's SPI has been started (rtd_enabled); before that nothing else uses the bus.
struct MicPadsScope {
  bool active;
  MicPadsScope() : active(rtd_enabled) { if (active) micPadsConnected(true); }
  ~MicPadsScope() { if (active) micPadsConnected(false); }
};

void hmc832_sendBytes(uint32_t data, uint8_t addressByte) {
  MicPadsScope pads;
  uint8_t b0 = (data >> 16) & 0xFF;
  uint8_t b1 = (data >> 8) & 0xFF;

  SPI.beginTransaction(SPISettings(1000000, MSBFIRST, SPI_MODE0));
  digitalWrite(MIC_SEN, LOW);

  SPI.transfer(b0);
  SPI.transfer(b1);
  SPI.transfer(data & 0xFF);
  SPI.transfer(addressByte);  // pre-shifted: reg address << 3 | chip ID (000b)

  digitalWrite(MIC_SEN, HIGH);
  SPI.endTransaction();
}

// Two-cycle read (datasheet "Serial Port Read Operation"): cycle 1 writes the
// target address to Reg 0x00[4:0], cycle 2 shifts that register out on LD/SDO.
// Verified against a bit-banged read: the first bit sampled in cycle 2 is D23.
// Returns false if SDO reads all 0s or all 1s (no response from the chip).
bool hmc832_readRegister(uint8_t regAddr, uint32_t& readData) {
  uint8_t b2 = regAddr & 0x1F;  // D[4:0] = address to read, D[23:5] = 0

  MicPadsScope pads;
  if (rtd_enabled) spiMisoFrom(MIC_SDO);  // see the note at the top of this file
  SPI.beginTransaction(SPISettings(1000000, MSBFIRST, SPI_MODE0));

  digitalWrite(MIC_SEN, LOW);
  SPI.transfer(0);
  SPI.transfer(0);
  SPI.transfer(b2);
  SPI.transfer(0x00);  // reg 0x00, chip address 000b
  digitalWrite(MIC_SEN, HIGH);  // latches the read address
  delayMicroseconds(2);

  digitalWrite(MIC_SEN, LOW);
  uint32_t raw = 0;
  raw |= (uint32_t)SPI.transfer(0) << 24;
  raw |= (uint32_t)SPI.transfer(0) << 16;
  raw |= (uint32_t)SPI.transfer(b2) << 8;
  raw |= SPI.transfer(0x00);
  digitalWrite(MIC_SEN, HIGH);

  SPI.endTransaction();
  if (rtd_enabled) spiMisoFrom(RTD_DOUT);

  readData = raw >> 8;  // 24-bit register payload; low byte is the address echo
  return raw != 0x00000000 && raw != 0xFFFFFFFF;
}

void hmc832_Set_VCO_Out_Divider(int divisor) {
  uint16_t reg_5_bottom_bits = 0b0010000;
  uint32_t word = ((uint32_t)divisor << 7) | reg_5_bottom_bits;

  hmc832_sendBytes(word, 0b00101000);
  hmc832_sendBytes(0x0, 0b00101000);
}

void hmc832_Set_VCO_Frequency(int freqMHz) {
  int xtal = 50;

  int integer_data = freqMHz / xtal;
  double frac_value = (1.0 * freqMHz / xtal) - integer_data;
  int frac_data = (int)(frac_value * pow(2, 24));

  uint8_t reg_5 = 0b00101000;
  uint8_t reg_3 = 0b00011000;
  uint8_t reg_4 = 0b00100000;

  hmc832_sendBytes(integer_data, reg_3);
  hmc832_sendBytes(0, reg_5);
  hmc832_sendBytes(frac_data, reg_4);
}

void hmc832_Initialize_Microwave_Generator() {
  Serial.println("Initializing HMC832 microwave generator...");

  if (!v10_enabled) {
    Serial.println("Enabling 10V rail for microwave module...");
    set10V(true);
    delay(200);
  }

  if (!mic_enabled) {
    SPI.begin(MIC_SCK, MIC_SDO, MIC_SDI, MIC_SEN);
    mic_enabled = true;
  }

  digitalWrite(MIC_REGEN, HIGH);
  delay(100);

  uint8_t VarZero = 0b00000000;
  uint8_t VarOne = 0b00100000;
  uint8_t VarTwo = 0b00000010;
  uint8_t VarThree = 0b00001000;
  uint8_t VarFour = 0b00000001;
  uint8_t VarFive = 0b00010000;
  uint8_t VarSix = 0b10010000;
  uint8_t VarSeven = 0b00101000;
  uint8_t VarEight = 0b00001111;
  uint8_t VarNine = 0b10011000;
  uint8_t VarOneZero = 0b01001011;
  uint8_t VarOneOne = 0b00111000;
  uint8_t VarOneTwo = 0b01001010;
  uint8_t VarOneThree = 0b00110000;
  uint8_t VarOneFour = 0b01001101;
  uint8_t VarOneFive = 0b11000001;
  uint8_t VarOneSix = 0b10111110;
  uint8_t VarOneSeven = 0b11111111;
  uint8_t VarOneEight = 0b01000000;
  uint8_t VarOneNine = 0b00111111;
  uint8_t VarTwoZero = 0b11111110;
  uint8_t VarTwoOne = 0b11111101;
  uint8_t VarTwoTwo = 0b01001000;
  uint8_t VarTwoThree = 0b01000110;
  uint8_t VarTwoFour = 0b01010000;
  uint8_t VarTwoFive = 0b01001111;
  uint8_t VarTwoSix = 0b10000000;
  uint8_t VarTwoSeven = 0b01100001;
  uint8_t VarTwoEight = 0b01011000;
  uint8_t VarTwoNine = 0b01100000;
  uint8_t VarThreeZero = 0b10000001;
  uint8_t VarThreeOne = 0b01111000;
  uint8_t VarThreeTwo = 0b00101010;
  uint8_t VarThreeThree = 0b00011000;
  uint8_t VarThreeFour = 0b01100110;

  auto burstWrite = [&](uint8_t d0, uint8_t d1, uint8_t d2, uint8_t addr) {
    MicPadsScope pads;
    SPI.beginTransaction(SPISettings(1000000, MSBFIRST, SPI_MODE0));
    digitalWrite(MIC_SEN, LOW);
    delayMicroseconds(1);

    SPI.transfer(d0);
    SPI.transfer(d1);
    SPI.transfer(d2);
    SPI.transfer(addr);

    delayMicroseconds(1);
    digitalWrite(MIC_SEN, HIGH);
    SPI.endTransaction();
    delay(50);
  };

  // Direct port of original Initialize_Microwave_Generator sequence
  burstWrite(VarZero, VarZero, VarOne, VarZero);      // REG 0 20 (RESET)
  burstWrite(VarZero, VarZero, VarTwo, VarThree);     // REG 1 2
  burstWrite(VarZero, VarZero, VarFour, VarFive);      // REG 2 
  burstWrite(VarZero, VarZero, VarSix, VarSeven);     // REG 5 90
  burstWrite(VarZero, VarEight, VarNine, VarSeven);     // REG 5 F98
  burstWrite(VarZero, VarOneZero, VarOneOne, VarSeven);   // REG 5 4B38
  burstWrite(VarZero, VarZero, VarZero, VarSeven);     // REG 5 0
  burstWrite(VarZero, VarEight, VarOneTwo, VarOneThree);  // REG 6 F4A
  burstWrite(VarZero, VarFour, VarOneFour, VarOneOne);    // REG 7 14D
  burstWrite(VarOneFive, VarOneSix, VarOneSeven, VarOneEight); // REG 8 C1BEFF
  burstWrite(VarOneNine, VarTwoZero, VarTwoOne, VarTwoTwo);    // REG 9 3FFEFD
  burstWrite(VarZero, VarOne, VarTwoThree, VarTwoFour);        // REG A 2046
  burstWrite(VarTwoFive, VarTwoSix, VarTwoSeven, VarTwoEight); // REG B 4F8061
  burstWrite(VarZero, VarZero, VarZero, VarTwoNine);           // REG C 0
  burstWrite(VarZero, VarZero, VarThreeZero, VarThreeOne);     // REG F 81
  burstWrite(VarZero, VarZero, VarThreeTwo, VarThreeThree);    // REG 3 2A
  burstWrite(VarThreeFour, VarThreeFour, VarThreeFour, VarOne);// REG 4 666666

  Serial.println("✓ HMC832 initialization complete");
  microwave_inited = true;
}

void testMicrowave() {
  Serial.println("\n--- Microwave Module Test (EVAL-HMC832A) ---");

  // Init powers the 10V rail and regulators and sets 3.3V SDO (Reg 0x0B[22])
  hmc832_Initialize_Microwave_Generator();

  // SPI readback: Reg 0x00 is the read-only chip ID
  const uint32_t expected_id = 0x0F3275;
  uint32_t chip_id = 0;
  bool responded = hmc832_readRegister(0x00, chip_id);
  Serial.printf("Chip ID: 0x%06X (expected 0x%06X)\n", chip_id, expected_id);

  if (!responded) {
    Serial.println("✗ No SPI response. Check jumpers JP1-JP5, MIC_REGEN, 5.5V supply and SPI wiring");
  } else if (chip_id != expected_id) {
    Serial.println("⚠ Unexpected chip ID - check SPI mode and wiring");
  } else {
    Serial.println("✓ SPI readback OK");
  }

  // // Set 2800 MHz and check lock detect on LD/SDO
  // hmc832_sendBytes(0x4DB8, 0b00101000); // max gain
  // hmc832_sendBytes(0x90, 0b00101000);   // divider = 1
  // hmc832_sendBytes(0x1, 0b00010000);    // ref divider = 1
  // hmc832_Set_VCO_Frequency(2800);
  // delay(50);

  // if (digitalRead(MIC_SDO)) {
  //   Serial.println("✓ PLL locked at 2800 MHz");
  // } else {
  //   Serial.println("⚠ PLL not locked (check 50 MHz reference and RF connections)");
  // }
}

// True if any byte arrived on the USB serial console since the last check (the bytes are
// consumed). Lets a long sweep be stopped from the keyboard without cutting power.
static bool sweepCancelRequested() {
  if (Serial.available() > 0) {
    while (Serial.available() > 0) Serial.read();
    return true;
  }
  return false;
}

// Leave the generator in the same safe state a finished sweep does.
static void abortSweep(const char* reason) {
  hmc832_Set_VCO_Frequency(1500);
  Serial.printf("\n%s; VCO set back to 1500 MHz\n", reason);
}

// Restores normal per-reading prints on every way out of a sweep (return, cancel, error).
struct SensorQuietScope {
  SensorQuietScope() { setSensorQuiet(true); }
  ~SensorQuietScope() { setSensorQuiet(false); }
};

static bool hmc832_WaitLock(uint32_t timeout_ms);   // defined with the fine sweep below

// ODMR contrast sweep over 2800..2950 MHz.
//   num_cycles      how many times the whole band is swept
//   samples_per_freq photodiode readings averaged at the reference and again at each frequency.
//                    One reading takes about 62 ms.
//   step_mhz        spacing between frequencies (1 = 151 points, 5 = 31 points)
//
// Per cycle: one reference at 2 GHz, then each frequency in turn. After each retune it waits for the
// PLL's lock detect (normally 1 to 5 ms) instead of a fixed delay. So the time is about
//   num_cycles * (points + 1) * samples_per_freq * 62 ms      (1 cycle, 1 sample, 151 points: ~10 s)
//
// Every finished frequency is printed at once as a line  DATA,<cycle>,<freq_mhz>,<contrast>
// so a cancelled sweep still leaves usable data; plot_odmr_sweep.py reads those lines straight
// from a copy of the console. Contrast = mean photocurrent at the frequency / mean at the
// reference (ICD: contrast point). The last column, pd_a, is the raw photocurrent in amps (the mean of
// samples_per_freq readings); the reference reading is printed once per cycle as REF,<cycle>,<freq>,<pd_a>.
// A point where lock was not reached still gets a DATA line, plus a separate
// "WARN,unlocked,<cycle>,<freq>" line.
// Send any key on the USB serial console to cancel.
void runMicrowaveSweep(int num_cycles, int samples_per_freq, int step_mhz) {
  if (num_cycles < 1 || num_cycles > 100 || samples_per_freq < 1 || samples_per_freq > 1000 ||
      step_mhz < 1 || step_mhz > 150) {
    Serial.println("Sweep parameters out of range: cycles 1..100, samples 1..1000, step 1..150 MHz");
    return;
  }
  Serial.println("\n--- Microwave Contrast Sweep ---");

  if (!microwave_inited) {
    hmc832_Initialize_Microwave_Generator();

    // Maximum gain, divider=1, ref divider=1 (port of old STM32 behavior)
    hmc832_sendBytes(0x4DB8, 0b00101000); // max gain
    hmc832_sendBytes(0x90, 0b00101000);   // divider = 1
    hmc832_sendBytes(0x1, 0b00010000);    // ref divider = 1
  }

  if (!ensurePhotodiodeADCConfigured()) {
    Serial.println("Cannot run sweep: photodiode ADC not configured");
    return;
  }

  // The command that started this sweep may have left a newline in the serial buffer; drop it
  // so it is not mistaken for a cancel.
  while (Serial.available() > 0) Serial.read();

  const int start_frequency = 2800;   // MHz
  const int end_frequency = 2950;     // MHz
  const int ref_frequency = 2000;     // MHz; well away from the resonance, mid-band for the VCO
  const int n_freq = (end_frequency - start_frequency) / step_mhz + 1;
  const bool full_format = (step_mhz == 1);  // the 151-point array the PyCubed link expects

  static float contrast_arr[151];

  Serial.printf("SWEEP,cycles=%d,samples=%d,step=%d,points=%d\n", num_cycles, samples_per_freq, step_mhz, n_freq);
  Serial.println("DATA_COLUMNS,cycle,freq_mhz,contrast,pd_a");
  Serial.println("Send any key to cancel the sweep.");

  SensorQuietScope quiet;  // no per-reading prints while sweeping
  const uint32_t sweep_start_ms = millis();
  int unlocked_points = 0;

  // Mean of samples_per_freq readings; false on a read error or a cancel request.
  auto read_mean = [&](double& mean) {
    double sum = 0.0;
    for (int s = 0; s < samples_per_freq; ++s) {
      if (sweepCancelRequested()) {
        abortSweep("Sweep CANCELLED by user");
        return false;
      }
      float i_photo;
      if (!measurePhotodiodeOnce(i_photo)) {
        Serial.println("Error during photodiode read");
        abortSweep("Sweep aborted");
        return false;
      }
      sum += i_photo;
    }
    mean = sum / samples_per_freq;
    return true;
  };

  for (int cycle = 0; cycle < num_cycles; ++cycle) {
    const uint32_t cycle_start_ms = millis();

    // One reference per cycle.
    hmc832_Set_VCO_Frequency(ref_frequency);
    if (!hmc832_WaitLock(50)) Serial.printf("WARN,unlocked,%d,%d\n", cycle + 1, ref_frequency);
    double ref_mean;
    if (!read_mean(ref_mean)) return;
    if (!(ref_mean > 0.0)) {
      Serial.printf("Reference photocurrent is %.3e A (must be > 0); sweep aborted\n", ref_mean);
      abortSweep("Sweep aborted");
      return;
    }
    Serial.printf("REF,%d,%d,%.6e\n", cycle + 1, ref_frequency, ref_mean);

    for (int j = 0; j < n_freq; ++j) {
      const int set_freq = start_frequency + j * step_mhz;
      hmc832_Set_VCO_Frequency(set_freq);
      if (!hmc832_WaitLock(50)) {
        ++unlocked_points;
        Serial.printf("WARN,unlocked,%d,%d\n", cycle + 1, set_freq);
      }
      double mean;
      if (!read_mean(mean)) return;
      const double ratio = mean / ref_mean;
      contrast_arr[j] = (float)ratio;
      Serial.printf("DATA,%d,%d,%.6f,%.6e\n", cycle + 1, set_freq, ratio, mean);
    }

    Serial.printf("[cycle %d/%d done in %.1f s]\n", cycle + 1, num_cycles,
                  (millis() - cycle_start_ms) / 1000.0);
    if (full_format) {
      // 151 floats (604 bytes) as one packet, the format the PyCubed side expects
      sendContrastData(contrast_arr, n_freq);
    }
  }

  hmc832_Set_VCO_Frequency(1500);
  Serial.printf("Sweep complete in %.1f s, VCO set back to 1500 MHz%s\n", (millis() - sweep_start_ms) / 1000.0,
                unlocked_points ? " (SOME POINTS WERE NOT LOCKED, see WARN lines)" : "");
}

// ---------------------------------------------------------------------------------------------
// Fine sweep: every possible frequency step in a few-Hz window around 2.87 GHz.
//
// The HMC832's frequency step is fPD / 2^24, where fPD = 50 MHz / R and R is Reg 0x02. With R = 1
// the step is 2.98 Hz; with R = 64 it is 781.25 kHz / 2^24 = 0.0466 Hz. This sweep sets R = 64,
// steps through EVERY 24-bit fractional code between FINE_START_HZ and FINE_END_HZ (about 87
// codes), and takes one photodiode reading at each. One reference reading at FINE_REF_HZ first.
// Contrast = reading at the step / the one reference reading.
//
// Speed: nothing is waited for between steps. Inside the window the integer part of N does not
// change, so each step is ONE SPI write (Reg 0x04, the fraction). The only delays are waiting for
// lock after the two big jumps (to the reference and back). Total time is then about
// (points + 1) x one photodiode reading (about 65 ms each with the current ADC setup).
//
// R is put back to 1 on every way out, because hmc832_Set_VCO_Frequency() assumes fPD = 50 MHz.
// ---------------------------------------------------------------------------------------------
static const uint32_t HMC832_XTAL_HZ = 50000000;
static const uint32_t FINE_DEFAULT_REF_DIV = 30;
static const uint64_t FINE_START_HZ = 2869999998ULL;
static const uint64_t FINE_END_HZ = 2870000002ULL;
static const uint64_t FINE_REF_HZ = 2000000000ULL;
static const int FINE_MAX_POINTS = 128;

static void hmc832_SetRefDivider(uint32_t r) { hmc832_sendBytes(r, 0b00010000); }  // Reg 0x02

// N * 2^24 for a frequency, where N = f_vco / fPD = f_vco * R / 50 MHz. Integer maths, rounded to
// the nearest code (a double would be fine too, but this is exact). f * R << 24 stays below 2^63.
static uint64_t hmc832_NScaled(uint64_t f_hz, uint32_t r) {
  return (((f_hz * r) << 24) + HMC832_XTAL_HZ / 2) / HMC832_XTAL_HZ;
}

static double hmc832_ScaledToHz(uint64_t n_scaled, uint32_t r) {
  return (double)n_scaled * (double)HMC832_XTAL_HZ / ((double)r * 16777216.0);
}

// Same register order as hmc832_Set_VCO_Frequency: integer, VCO subsystem, fraction.
static void hmc832_SetN(uint64_t n_scaled) {
  hmc832_sendBytes((uint32_t)(n_scaled >> 24), 0b00011000);        // Reg 0x03, integer
  hmc832_sendBytes(0, 0b00101000);                                 // Reg 0x05, VCO subsystem
  hmc832_sendBytes((uint32_t)(n_scaled & 0xFFFFFF), 0b00100000);   // Reg 0x04, fraction
}

// LD/SDO is set to lock detect by the init sequence (Reg 0x0F). The 1 ms is so a stale "locked"
// from before the jump is not mistaken for the new lock.
static bool hmc832_WaitLock(uint32_t timeout_ms) {
  delay(1);
  const uint32_t t0 = millis();
  while (!digitalRead(MIC_SDO)) {
    if (millis() - t0 >= timeout_ms) return false;
  }
  return true;
}

// ---- Lock detect settings that follow R (HMC832A datasheet, Lock Detect and CP sections) --------
// The init sequence's Reg 0x09 (charge pump) and Reg 0x07 (lock detect) were chosen for fPD = 50 MHz.
// Lower fPD needs both changed, or the LD pin reads "unlocked" even when the PLL is locked:
//   Eq. 9   CP offset   = min(4.3e-9 * fPD * ICP, 0.25 * ICP)                    (Reg 0x09[20:14], 5 uA/step)
//   Eq. 10  LD window   = (ICP_OFFSET/(fPD*ICP) + 2.66 ns + 1/fPD) / 2            (fractional mode)
// and the window must then be picked from Table 9 (Reg 0x07[11:10] speed, [9:7] divide). The largest
// Table 9 window is 338 ns, so LD cannot work once Eq. 10 needs more than that (fPD below about 1.5 MHz,
// i.e. R above 32). Then the LD pin is not meaningful and the sweep says so.
static const uint32_t HMC832_INIT_REG9 = 0x3FFEFD;  // as written by hmc832_Initialize_Microwave_Generator
static const uint32_t HMC832_INIT_REG7 = 0x00014D;
static const uint32_t HMC832_INIT_REGA = 0x002046;  // Reg 0x0A: bit 11 = 0, VCO autocalibration on
static const double HMC832_ICP_A = 125 * 20e-6;     // Reg 0x09 up/down gain 125 (20 uA/step) = 2.5 mA
static const double LD_TABLE9_NS[4][8] = {
  {6.5, 8, 11, 17, 29, 53, 100, 195},
  {7, 8.9, 12.8, 21, 36, 68, 130, 255},
  {7.1, 9.2, 13.3, 22, 38, 72, 138, 272},
  {7.6, 10.2, 15.4, 26, 47, 88, 172, 338},
};

struct LockPlan {
  uint32_t reg9, reg7;
  double offset_ua, needed_ns, chosen_ns;
  bool reliable;   // false: Eq. 10 needs more than Table 9's largest window, so LD is not usable
};

static LockPlan hmc832_PlanLockDetect(uint32_t r) {
  LockPlan p;
  const double fpd = (double)HMC832_XTAL_HZ / r;
  double off_a = 4.3e-9 * fpd * HMC832_ICP_A;
  if (off_a > 0.25 * HMC832_ICP_A) off_a = 0.25 * HMC832_ICP_A;
  int off_code = (int)ceil(off_a / 5e-6);
  if (off_code < 1) off_code = 1;
  const double off_actual = off_code * 5e-6;
  p.offset_ua = off_actual * 1e6;
  p.needed_ns = (off_actual / (fpd * HMC832_ICP_A) + 2.66e-9 + 1.0 / fpd) / 2.0 * 1e9;

  // smallest Table 9 entry that is >= the needed window
  int best_s = 3, best_d = 7;
  p.chosen_ns = LD_TABLE9_NS[3][7];
  p.reliable = (p.needed_ns <= p.chosen_ns);
  if (p.reliable) {
    for (int sp = 0; sp < 4; ++sp)
      for (int dv = 0; dv < 8; ++dv)
        if (LD_TABLE9_NS[sp][dv] >= p.needed_ns && LD_TABLE9_NS[sp][dv] <= p.chosen_ns) {
          p.chosen_ns = LD_TABLE9_NS[sp][dv]; best_s = sp; best_d = dv;
        }
  }
  // gain 125 up and down, up offset only (Reg 0x09[22:21] = 01b, as the datasheet recommends)
  p.reg9 = ((uint32_t)off_code << 14) | (1UL << 21) | (125UL << 7) | 125UL;
  // count field 5, LD enabled (bit 3), digital window (bit 6), then divide and speed
  p.reg7 = 5 | (1 << 3) | (1 << 6) | ((uint32_t)best_d << 7) | ((uint32_t)best_s << 10);
  return p;
}

static LockPlan hmc832_ApplyLockDetect(uint32_t r) {
  LockPlan p = hmc832_PlanLockDetect(r);
  hmc832_sendBytes(p.reg9, 0b01001000);  // Reg 0x09
  hmc832_sendBytes(p.reg7, 0b00111000);  // Reg 0x07
  return p;
}

// Reg 0x0A[11]: 1 = VCO autocalibration off. With it on, EVERY write to the fraction register starts an
// autocalibration and a re-pull-in (datasheet, "Registers Required for Frequency Changes in Fractional
// Mode"), which is wrong for steps of 0.05 Hz. With it off, a fraction write is loaded into the
// modulator immediately and the VCO is not touched. Leave it on for the big jumps.
static void hmc832_Autocal(bool on) {
  hmc832_sendBytes(on ? HMC832_INIT_REGA : (HMC832_INIT_REGA | (1UL << 11)), 0b01010000);
}

// Datasheet procedure (VSPI Use of Register 0x05): hmc832_SetN and hmc832_Set_VCO_Frequency write
// Reg 0x05 = 0, which sets the stored VCO subband to 0; autocal then chooses the right one and the
// chip locks. If autocal is switched off afterwards, the VCO would fall back to the stored 0. So copy
// the subband autocal chose (Reg 0x10[7:0]) back into Reg 0x05 first:
//   Reg 0x05[15:14] = Reg 0x10[7:6]; [13] = 1; [12:8] = Reg 0x10[4:0]; [7:0] = 0.
// Returns the switch value, or -1 if Reg 0x10 could not be read or autocal was still busy.
static int hmc832_KeepAutocalSubband() {
  uint32_t v = 0;
  bool ok = false;
  for (int attempt = 0; attempt < 5; ++attempt) {   // bit 8 = autocal busy; give it a moment
    ok = hmc832_readRegister(0x10, v);
    if (ok && !(v & 0x100)) break;
    delay(2);
  }
  if (!ok || (v & 0x100)) {
    Serial.printf("Reg 0x10 read: %s, value 0x%06X (bit 8 = autocal busy: %d)\n",
                  ok ? "responded" : "NO RESPONSE (all 0s or all 1s)", (unsigned)v, (int)((v >> 8) & 1));
    return -1;
  }
  const uint32_t sw = v & 0xFF;
  hmc832_sendBytes((((sw >> 6) & 0x3) << 14) | (1UL << 13) | ((sw & 0x1F) << 8), 0b00101000);
  return (int)sw;
}

// Puts everything the fine sweep changed back, however it exits.
struct FineSweepRestore {
  ~FineSweepRestore() {
    hmc832_SetRefDivider(1);
    hmc832_sendBytes(HMC832_INIT_REG9, 0b01001000);
    hmc832_sendBytes(HMC832_INIT_REG7, 0b00111000);
    hmc832_sendBytes(HMC832_INIT_REGA, 0b01010000);   // autocal back on before the jump below
    hmc832_Set_VCO_Frequency(1500);
  }
};

static void printLockPlan(uint32_t r, const LockPlan& p) {
  Serial.printf("R=%u: fPD=%.1f Hz, CP offset %.0f uA, LD window needed %.0f ns, using %.1f ns "
                "(Reg9=0x%06X Reg7=0x%06X)\n",
                (unsigned)r, (double)HMC832_XTAL_HZ / r, p.offset_ua, p.needed_ns, p.chosen_ns,
                (unsigned)p.reg9, (unsigned)p.reg7);
  if (!p.reliable)
    Serial.println("WARNING: this R needs a larger lock detect window than the chip offers (max 338 ns). "
                   "The LD pin cannot be trusted at this R; verify the output frequency another way.");
}

// Diagnostic for "PLL did not lock": prints the lock-detect pin at several times after each
// frequency change, at R=1 (the normal setup) and at the given R with its own lock detect settings.
static void lockProbe(const char* label, uint64_t f_hz, uint32_t r) {
  if (r == 1) hmc832_Set_VCO_Frequency((int)(f_hz / 1000000ULL));
  else hmc832_SetN(hmc832_NScaled(f_hz, r));
  const uint32_t waits_ms[] = {1, 10, 100, 500};
  Serial.printf("  %-18s R=%-2u LD:", label, (unsigned)r);
  uint32_t t = 0;
  for (uint32_t w : waits_ms) {
    delay(w - t);
    t = w;
    Serial.printf("  %ums=%d", (unsigned)w, digitalRead(MIC_SDO) ? 1 : 0);
  }
  Serial.println();
}

// LD pin at fixed times after "now", one line.
static void ldTimeline(const char* label) {
  const uint32_t marks_ms[] = {1, 5, 10, 30, 60, 100};
  Serial.printf("    %-38s LD:", label);
  uint32_t t = 0;
  for (uint32_t m : marks_ms) {
    delay(m - t);
    t = m;
    Serial.printf(" %ums=%d", (unsigned)m, digitalRead(MIC_SDO) ? 1 : 0);
  }
  Serial.println();
}

// Jump to `code` with autocal on and report how long lock took (0 = never within 300 ms).
static uint32_t relockAt(uint64_t code) {
  hmc832_Autocal(true);
  hmc832_SetN(code);
  const uint32_t t0 = millis();
  delay(1);
  while (!digitalRead(MIC_SDO)) {
    if (millis() - t0 > 300) return 0;
  }
  return millis() - t0;
}

// What the fine sweep does, one stage at a time, so the stage that loses lock shows up.
static void fineStepTest(uint32_t r) {
  const uint64_t code = hmc832_NScaled(FINE_START_HZ, r);
  const uint64_t step = 1;
  Serial.println("  Step test around 2.87 GHz (LD at 1, 5, 10, 30, 60, 100 ms):");

  Serial.printf("  A) autocal ON, plain fraction steps. Lock after jump: %u ms\n", (unsigned)relockAt(code));
  hmc832_sendBytes((uint32_t)((code + step) & 0xFFFFFF), 0b00100000);
  ldTimeline("one fraction write");

  Serial.printf("  B) autocal OFF with no subband copy. Lock after jump: %u ms\n", (unsigned)relockAt(code));
  hmc832_Autocal(false);
  ldTimeline("just after turning autocal off");
  hmc832_sendBytes((uint32_t)((code + step) & 0xFFFFFF), 0b00100000);
  ldTimeline("one fraction write");

  const uint32_t ms = relockAt(code);
  const int sw = hmc832_KeepAutocalSubband();
  Serial.printf("  C) autocal OFF after copying the subband (Reg 0x10 = %d). Lock after jump: %u ms\n", sw, (unsigned)ms);
  hmc832_Autocal(false);
  ldTimeline("just after turning autocal off");
  hmc832_sendBytes((uint32_t)((code + step) & 0xFFFFFF), 0b00100000);
  ldTimeline("one fraction write");
  hmc832_sendBytes((uint32_t)((code + 10) & 0xFFFFFF), 0b00100000);
  ldTimeline("ten steps further");

  // D) the same, but with the photodiode ADC started and read in between: this is what the sweep does.
  Serial.println("  D) with the photodiode ADC in the picture:");
  if (!ensurePhotodiodeADCConfigured()) {
    Serial.println("    (ADC not available, skipping)");
    hmc832_Autocal(true);
    return;
  }
  ldTimeline("after starting the ADC");
  const uint32_t ms2 = relockAt(code);
  const int sw2 = hmc832_KeepAutocalSubband();
  hmc832_Autocal(false);
  Serial.printf("    relocked in %u ms, subband %d, autocal off\n", (unsigned)ms2, sw2);
  ldTimeline("before any ADC reading");
  SensorQuietScope quiet;
  for (int k = 0; k < 3; ++k) {
    float i_photo = 0;
    const bool ok = measurePhotodiodeOnce(i_photo);
    Serial.printf("    ADC reading %d (%s): LD right after = %d\n", k, ok ? "ok" : "FAILED", digitalRead(MIC_SDO) ? 1 : 0);
    ldTimeline("then");
  }

  // D2) is the PLL really unlocked after an ADC reading, or only the pin? Reg 0x12 bit 1 is the chip's
  // own lock flag.
  {
    float i_photo = 0;
    measurePhotodiodeOnce(i_photo);
    const int pin_before = digitalRead(MIC_SDO) ? 1 : 0;
    uint32_t r12 = 0;
    const bool ok12 = hmc832_readRegister(0x12, r12);
    Serial.printf("  D2) right after an ADC reading: pin=%d, Reg 0x12=0x%06X (%s) -> chip says %s; pin now=%d\n",
                  pin_before, (unsigned)r12, ok12 ? "read ok" : "NO RESPONSE",
                  (r12 & 2) ? "LOCKED" : "UNLOCKED", digitalRead(MIC_SDO) ? 1 : 0);
  }

  // E) the same as D, with the HMC832's SCK and SDI pads disconnected from the shared SPI signals
  //    while the ADC is read.
  const uint32_t ms3 = relockAt(code);
  hmc832_KeepAutocalSubband();
  hmc832_Autocal(false);
  Serial.printf("  E) ADC readings with the microwave pads disconnected. Relocked in %u ms\n", (unsigned)ms3);
  micPadsConnected(false);
  for (int k = 0; k < 3; ++k) {
    float i_photo = 0;
    const bool ok = measurePhotodiodeOnce(i_photo);
    Serial.printf("    ADC reading %d (%s): LD right after = %d\n", k, ok ? "ok" : "FAILED", digitalRead(MIC_SDO) ? 1 : 0);
  }
  micPadsConnected(true);
  ldTimeline("pads reconnected");
  hmc832_sendBytes((uint32_t)((code + 3) & 0xFFFFFF), 0b00100000);
  ldTimeline("one fraction write after reconnecting");
  hmc832_Autocal(true);
}

void testMicrowaveLock(int ref_div) {
  if (ref_div < 1 || ref_div > 16383) { Serial.println("R must be 1..16383"); return; }
  Serial.println("\n--- Lock detect probe (1 = locked) ---");
  if (!microwave_inited) {
    hmc832_Initialize_Microwave_Generator();
    hmc832_sendBytes(0x4DB8, 0b00101000); // max gain
    hmc832_sendBytes(0x90, 0b00101000);   // divider = 1
  }
  uint32_t id = 0;
  bool ok = hmc832_readRegister(0x00, id);
  Serial.printf("Chip ID 0x%06X %s; LD pin now = %d\n", (unsigned)id, ok ? "(responding)" : "(NO RESPONSE)",
                digitalRead(MIC_SDO) ? 1 : 0);
  hmc832_SetRefDivider(1);
  lockProbe("2000 MHz", 2000000000ULL, 1);
  lockProbe("2870 MHz", 2870000000ULL, 1);
  if (ref_div > 1) {
    FineSweepRestore restore;
    hmc832_SetRefDivider(ref_div);
    printLockPlan(ref_div, hmc832_ApplyLockDetect(ref_div));
    lockProbe("2000 MHz", 2000000000ULL, ref_div);
    lockProbe("2870.000000 MHz", 2870000000ULL, ref_div);
    fineStepTest(ref_div);
  }
  Serial.println("Done; R=1, the init lock detect settings and 1500 MHz restored.");
}

void runMicrowaveFineSweep(int ref_div_arg) {
  if (ref_div_arg < 1 || ref_div_arg > 16383) { Serial.println("R must be 1..16383"); return; }
  const uint32_t FINE_REF_DIV = (uint32_t)ref_div_arg;
  Serial.printf("\n--- Microwave Fine Sweep (every fractional step, R=%u) ---\n", (unsigned)FINE_REF_DIV);

  if (!microwave_inited) {
    hmc832_Initialize_Microwave_Generator();
    hmc832_sendBytes(0x4DB8, 0b00101000); // max gain
    hmc832_sendBytes(0x90, 0b00101000);   // divider = 1
  }
  if (!ensurePhotodiodeADCConfigured()) {
    Serial.println("Cannot run sweep: photodiode ADC not configured");
    return;
  }

  const uint64_t code_lo = hmc832_NScaled(FINE_START_HZ, FINE_REF_DIV);
  const uint64_t code_hi = hmc832_NScaled(FINE_END_HZ, FINE_REF_DIV);
  const int n_points = (int)(code_hi - code_lo) + 1;
  if (n_points < 1 || n_points > FINE_MAX_POINTS) {
    Serial.printf("Fine sweep would have %d points (max %d)\n", n_points, FINE_MAX_POINTS);
    return;
  }

  static float contrast[FINE_MAX_POINTS];
  static uint8_t locked[FINE_MAX_POINTS];

  hmc832_SetRefDivider(FINE_REF_DIV);
  FineSweepRestore restore;       // puts R, Reg 0x07, Reg 0x09 and 1500 MHz back however this exits
  SensorQuietScope quiet;
  while (Serial.available() > 0) Serial.read();

  // Reg 0x09 and 0x07 for this R (see the lock detect notes above). If the chip cannot signal lock at
  // this R, wait a fixed time after the big jumps instead and say so.
  const LockPlan plan = hmc832_ApplyLockDetect(FINE_REF_DIV);
  printLockPlan(FINE_REF_DIV, plan);
  const bool ld_ok = plan.reliable;
  auto settle = [&]() { return ld_ok ? hmc832_WaitLock(50) : (delay(100), true); };

  // 1. The one reference reading.
  hmc832_SetN(hmc832_NScaled(FINE_REF_HZ, FINE_REF_DIV));
  if (!settle()) {
    Serial.println("PLL did not lock at the reference frequency; sweep aborted");
    return;
  }
  float ref_i;
  if (!measurePhotodiodeOnce(ref_i)) {
    Serial.println("Error during reference photodiode read; sweep aborted");
    return;
  }
  if (!(ref_i > 0.0f)) {
    Serial.printf("Reference photocurrent is %.3e A (must be > 0); sweep aborted\n", ref_i);
    return;
  }

  // 2. Jump to the start of the window and wait for lock once.
  uint64_t n_scaled = code_lo;
  hmc832_SetN(n_scaled);
  if (!settle()) {
    Serial.println("PLL did not lock at the start of the window; sweep aborted");
    return;
  }

  // The window is one integer N and far smaller than the VCO's tuning step, so stop re-calibrating
  // on every fraction write from here on.
  const int subband = hmc832_KeepAutocalSubband();
  if (subband < 0) {
    Serial.println("Could not read the VCO switch setting (Reg 0x10); sweep aborted");
    return;
  }
  hmc832_Autocal(false);

  // 3. Every code in the window. No delays, no printing: one fraction write, one reading.
  uint32_t last_int = (uint32_t)(n_scaled >> 24);
  const uint32_t t_start_us = micros();
  int done = 0;
  for (int i = 0; i < n_points; ++i) {
    n_scaled = code_lo + i;
    const uint32_t n_int = (uint32_t)(n_scaled >> 24);
    if (n_int != last_int) {             // not expected inside this window, but stay correct
      hmc832_Autocal(true);              // an integer change needs the VCO re-tuned
      hmc832_SetN(n_scaled);
      last_int = n_int;
      settle();
      hmc832_KeepAutocalSubband();
      hmc832_Autocal(false);
    } else if (i > 0) {
      hmc832_sendBytes((uint32_t)(n_scaled & 0xFFFFFF), 0b00100000);  // Reg 0x04 only
    }
    float i_photo;
    if (!measurePhotodiodeOnce(i_photo)) {
      Serial.printf("Error during photodiode read at point %d; sweep aborted\n", i);
      return;
    }
    contrast[i] = i_photo / ref_i;
    locked[i] = digitalRead(MIC_SDO) ? 1 : 0;
    done = i + 1;
    if (Serial.available() > 0) {
      Serial.println("Sweep CANCELLED by user");
      break;
    }
  }
  const uint32_t t_us = micros() - t_start_us;

  // 4. Report (after the timing, so printing is not part of it).
  int unlocked = 0;
  for (int i = 0; i < done; ++i) unlocked += locked[i] ? 0 : 1;
  if (!ld_ok) unlocked = 0;   // the pin means nothing at this R
  Serial.printf("FINE,ref_div=%u,step_hz=%.5f,points=%d,ref_current_a=%.6e\n", (unsigned)FINE_REF_DIV,
                (double)HMC832_XTAL_HZ / FINE_REF_DIV / 16777216.0, done, ref_i);
  Serial.println("DATA_COLUMNS,freq_hz,contrast,locked");
  for (int i = 0; i < done; ++i) {
    Serial.printf("DATA,%.4f,%.6f,%d\n", hmc832_ScaledToHz(code_lo + i, FINE_REF_DIV), contrast[i], ld_ok ? (int)locked[i] : -1);
  }
  Serial.printf("Fine sweep: %d points in %.2f s (%.1f ms per point)%s\n", done, t_us / 1e6,
                done ? t_us / 1000.0 / done : 0.0, !ld_ok ? ", lock NOT verified" : (unlocked ? "" : ", PLL stayed locked"));
  if (unlocked) Serial.printf("WARNING: PLL lock detect was low at %d of %d points\n", unlocked, done);
}

// The full sweep: 1 cycle, 1 sample per point, every 1 MHz (151 points), about 10 s. For averaging use
// "mw sweep <cycles> <samples> 1"; 10 cycles x 100 samples takes about 5 hours.
  void runMicrowaveContrastSweep() {
  runMicrowaveSweep(1, 1, 1);
}

// A rough result in about a minute: 2 cycles, 5 samples, every 5 MHz (31 points).
void runMicrowaveQuickSweep() {
  runMicrowaveSweep(2, 5, 5);
}

bool measureSingleFrequencyContrast(uint16_t freq_mhz, float& contrast_out) {
  if (!microwave_inited) {
    hmc832_Initialize_Microwave_Generator();
    hmc832_sendBytes(0x4DB8, 0b00101000); // max gain
    hmc832_sendBytes(0x90, 0b00101000);   // divider = 1
    hmc832_sendBytes(0x1, 0b00010000);    // ref divider = 1
  }

  if (!ensurePhotodiodeADCConfigured()) {
    Serial.println("Cannot measure contrast: photodiode ADC not configured");
    return false;
  }

  const int samples = 10;
  const int ref_frequency = 1500; // MHz

  // 1. Reference baseline at 1500 MHz
  hmc832_Set_VCO_Frequency(ref_frequency);
  delay(10);

  double low_sum = 0.0;
  for (int s = 0; s < samples; ++s) {
    float i_photo;
    if (!measurePhotodiodeOnce(i_photo)) {
      Serial.println("Error reading reference photodiode");
      return false;
    }
    low_sum += i_photo;
  }

  // 2. Measure at target frequency
  hmc832_Set_VCO_Frequency((int)freq_mhz);
  delay(10);

  double high_sum = 0.0;
  for (int s = 0; s < samples; ++s) {
    float i_photo;
    if (!measurePhotodiodeOnce(i_photo)) {
      Serial.println("Error reading target frequency photodiode");
      hmc832_Set_VCO_Frequency(ref_frequency);
      return false;
    }
    high_sum += i_photo;
  }

  // 3. Return to reference frequency
  hmc832_Set_VCO_Frequency(ref_frequency);

  double denom = low_sum;
  double ratio = (denom > 0.0) ? (high_sum / denom) : 0.0;
  contrast_out = (float)ratio;

  Serial.printf("ODMR Point %u MHz: contrast = %.4f\n", freq_mhz, contrast_out);
  return true;
}
