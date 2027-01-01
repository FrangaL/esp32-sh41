from machine import I2C
import utime


def _crc8(data):
    """CRC-8 Sensirion: polinomio 0x31, valor inicial 0xFF"""
    crc = 0xFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 0x80:
                crc = ((crc << 1) ^ 0x31) & 0xFF
            else:
                crc = (crc << 1) & 0xFF
    return crc


class SHT41:

    # Constantes pre-compiladas
    DEFAULT_ADDR = 0x44
    CMD_MEASURE_HIGH_PREC = b'\xfd'
    CMD_SOFT_RESET = b'\x94'

    # Pre-calcular constantes de conversión (datasheet SHT4x)
    TEMP_SCALE = 175.0 / 65535.0
    TEMP_OFFSET = -45.0
    HUM_SCALE = 125.0 / 65535.0
    HUM_OFFSET = -6.0

    # Usar __slots__ para reducir memoria
    __slots__ = ['i2c', 'addr', '_buffer']

    def __init__(self, i2c: I2C, addr=DEFAULT_ADDR):
        self.i2c = i2c
        self.addr = addr
        # Buffer reutilizable para reducir allocaciones
        self._buffer = bytearray(6)
        # Reset por software: además falla (OSError) si el sensor no responde
        self.i2c.writeto(self.addr, self.CMD_SOFT_RESET)
        utime.sleep_ms(2)

    def _read_raw(self):
        """Lee datos raw del sensor y verifica los CRC"""
        self.i2c.writeto(self.addr, self.CMD_MEASURE_HIGH_PREC)
        utime.sleep_ms(10)
        # Leer directamente al buffer
        self.i2c.readfrom_into(self.addr, self._buffer)
        data = self._buffer
        if _crc8(data[0:2]) != data[2] or _crc8(data[3:5]) != data[5]:
            raise ValueError("CRC incorrecto")
        return data

    def read(self):
        """Lee temperatura y humedad"""
        data = self._read_raw()

        # Unpack optimizado con bit shifting
        temp_raw = (data[0] << 8) | data[1]
        hum_raw = (data[3] << 8) | data[4]

        # Usar constantes pre-calculadas
        temperature = self.TEMP_OFFSET + (temp_raw * self.TEMP_SCALE)
        humidity = self.HUM_OFFSET + (hum_raw * self.HUM_SCALE)

        # La fórmula puede salirse ligeramente de 0-100 %
        humidity = min(100.0, max(0.0, humidity))

        return temperature, humidity

    def read_raw_values(self):
        """Lee valores raw sin conversión para debugging"""
        data = self._read_raw()
        temp_raw = (data[0] << 8) | data[1]
        hum_raw = (data[3] << 8) | data[4]
        return temp_raw, hum_raw, data[2], data[5]  # Incluye checksums
