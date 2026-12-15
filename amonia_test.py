"""
Ammonia sensor ON / analog test for Raspberry Pi 4 + ADS1115 (I2C ADC)

Wiring:
  ADS1115 VDD -> Pi 3.3V (pin 1)
  ADS1115 GND -> Pi GND  (pin 6)
  ADS1115 SDA -> Pi SDA  (GPIO2, pin 3)
  ADS1115 SCL -> Pi SCL  (GPIO3, pin 5)
  Sensor  AO  -> ADS1115 A0   (use a voltage divider if the sensor runs on 5V)
  Sensor  VCC -> 5V, GND -> GND (common ground with the Pi)

Setup (once):
  sudo raspi-config        -> Interface Options -> I2C -> Enable
  pip install adafruit-circuitpython-ads1x15 --break-system-packages
  i2cdetect -y 1           -> should show address 48

Run:
  python3 ammonia_test.py
Stop with Ctrl+C. Readings are also saved to ammonia_log.csv
"""

import csv
import time
from datetime import datetime

import board
import busio
import adafruit_ads1x15.ads1115 as ADS
from adafruit_ads1x15.analog_in import AnalogIn

WARMUP_SEC = 20       # sensor warm-up before testing
INTERVAL_SEC = 1      # time between readings
SAMPLES = 10          # readings averaged per output line
CHANGE_THRESHOLD = 0.05  # volts; change bigger than this = "RESPONDING"

# --- setup ADC ---
try:
    i2c = busio.I2C(board.SCL, board.SDA)
    ads = ADS.ADS1115(i2c)
    ads.gain = 1  # +/-4.096 V range (Pi powers ADC at 3.3V, so inputs must stay <= 3.3V)
    chan = AnalogIn(ads, 0)
except Exception as e:
    print("Could not talk to the ADS1115:", e)
    print("Check wiring, that I2C is enabled, and that 'i2cdetect -y 1' shows 48.")
    raise SystemExit(1)


def read_avg():
    total_v = 0.0
    total_raw = 0
    for _ in range(SAMPLES):
        total_v += chan.voltage
        total_raw += chan.value
        time.sleep(0.02)
    return total_raw // SAMPLES, total_v / SAMPLES


print(f"Warming up for {WARMUP_SEC} seconds...")
time.sleep(WARMUP_SEC)

print("Time\t\tRaw\tVoltage\t\tStatus")
last_v = None

with open("ammonia_log.csv", "w", newline="") as f:
    writer = csv.writer(f)
    writer.writerow(["timestamp", "raw", "voltage", "status"])

    try:
        while True:
            raw, volt = read_avg()

            if volt < 0.02:
                status = "NO SIGNAL (check sensor power, ground, AO wire)"
            elif volt > 3.25:
                status = "SATURATED (check wiring / voltage divider)"
            elif last_v is not None and abs(volt - last_v) > CHANGE_THRESHOLD:
                status = "RESPONDING (value changing)"
            else:
                status = "OK (sensor is on, stable analog reading)"

            now = datetime.now().strftime("%H:%M:%S")
            print(f"{now}\t{raw}\t{volt:.3f} V\t{status}")
            writer.writerow([datetime.now().isoformat(), raw, f"{volt:.4f}", status])
            f.flush()

            last_v = volt
            time.sleep(INTERVAL_SEC)
    except KeyboardInterrupt:
        print("\nStopped. Data saved to ammonia_log.csv")
