from machine import I2C
import utime

class SHT41:
    
    # Constantes pre-compiladas
    DEFAULT_ADDR = 0x44
    CMD_MEASURE_HIGH_PREC = b'\xfd'
    
    # Pre-calcular constantes de conversión
    TEMP_SCALE = 175.0 / 65535.0
    TEMP_OFFSET = -45.0
    HUM_SCALE = 100.0 / 65535.0
    
    # Usar __slots__ para reducir memoria
    __slots__ = ['i2c', 'addr', '_buffer']

    def __init__(self, i2c: I2C, addr=DEFAULT_ADDR):
        self.i2c = i2c
        self.addr = addr
        # Buffer reutilizable para reducir allocaciones
        self._buffer = bytearray(6)

    def _read_raw(self):
        """Lee datos raw del sensor"""
        self.i2c.writeto(self.addr, self.CMD_MEASURE_HIGH_PREC)
        utime.sleep_ms(10)
        # Leer directamente al buffer
        self.i2c.readfrom_into(self.addr, self._buffer)
        return self._buffer

    def read(self):
        """Lee temperatura y humedad"""
        data = self._read_raw()

        # Unpack optimizado con bit shifting
        temp_raw = (data[0] << 8) | data[1]
        hum_raw = (data[3] << 8) | data[4]

        # Usar constantes pre-calculadas
        temperature = self.TEMP_OFFSET + (temp_raw * self.TEMP_SCALE)
        humidity = hum_raw * self.HUM_SCALE

        return temperature, humidity
    
    def read_raw_values(self):
        """Lee valores raw sin conversión para debugging"""
        data = self._read_raw()
        temp_raw = (data[0] << 8) | data[1]
        hum_raw = (data[3] << 8) | data[4]
        return temp_raw, hum_raw, data[2], data[5]  # Incluye checksums
