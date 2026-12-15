import time
import board
import busio
import adafruit_ads1x15.ads1115 as ADS
from adafruit_ads1x15.analog_in import AnalogIn

ads = ADS.ADS1115(busio.I2C(board.SCL, board.SDA), address=0x48)
ads.gain = 2 / 3
chan = AnalogIn(ads, 0)

for _ in range(10):
    print("raw:", chan.value, "volts:", round(chan.voltage, 3))
    time.sleep(1)
