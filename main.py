import uasyncio as asyncio
import network
from machine import I2C, Pin, WDT
from sht41 import SHT41
import time
import json
import gc
from collections import deque
import os
import ubinascii

try:
    from secrets import HTTP_USERNAME, HTTP_PASSWORD
except ImportError:
    HTTP_USERNAME = None
    HTTP_PASSWORD = None

# ========= CONSTANTES =========
LOG_LINES = 15
LOG_FILE = "log.txt"
LOG_BACKUP_FILE = "log_old.txt"
LOG_ROTATE_SIZE = 50 * 1024
I2C_SCL = 22
I2C_SDA = 21
I2C_FREQ = 100000
HTTP_BACKLOG = 5
SENSOR_READ_INTERVAL = 5
HEALTH_CHECK_INTERVAL = 5
GC_INTERVAL = 30
SENSOR_MAX_AGE = 30      # s; pasado este tiempo la lectura se considera caducada
LOG_EVERY = 60           # registrar 1 de cada N lecturas (60 x 5 s = 5 min)
HTTP_TIMEOUT = 5         # s para recibir la petición completa
HTTP_MAX_HEADERS = 40

# MicroPython en ESP32 cuenta desde 2000-01-01; la API publica época Unix
EPOCH_OFFSET = 946684800 if time.gmtime(0)[0] == 2000 else 0

# Pre-compilar strings repetidos
STATUS_OK = "200 OK"
STATUS_404 = "404 Not Found"
STATUS_401 = "401 Unauthorized"
CONTENT_JSON = "application/json"
CONTENT_TEXT = "text/plain; charset=utf-8"
STATUS_503 = "503 Service Unavailable"

# ========= LOGGER =========
logs = deque((), LOG_LINES)

def rotate_log_if_needed():
    """Rota el log si supera el tamaño máximo"""
    try:
        size = os.stat(LOG_FILE)[6]
        if size > LOG_ROTATE_SIZE:
            try:
                os.remove(LOG_BACKUP_FILE)
            except:
                pass
            os.rename(LOG_FILE, LOG_BACKUP_FILE)
    except:
        pass

# Caché para time.localtime()
_last_time_cache = None
_last_time_value = None

def log(msg):
    """Registra un mensaje en log y consola"""
    global _last_time_cache, _last_time_value
    
    current_time = time.time()
    current_sec = int(current_time)
    
    # Usar caché si es el mismo segundo
    if _last_time_cache != current_sec:
        _last_time_value = time.localtime()[:6]
        _last_time_cache = current_sec
    
    # Formatear timestamp
    lt = _last_time_value
    ts = "{:04d}-{:02d}-{:02d} {:02d}:{:02d}:{:02d}".format(*lt)
    line = "{} | {}".format(ts, msg)
    
    print(line)
    logs.append(line)
    
    try:
        rotate_log_if_needed()
        with open(LOG_FILE, "a") as f:
            f.write(line)
            f.write("\n")
    except Exception as e:
        print("Error escribiendo log:", e)

# ========= WATCHDOG =========
WDT_LEVEL = 1

WDT_TIMEOUTS = {
    0: None,
    1: 30000,
    2: 15000,
    3: 8000,
}

wdt = None

def init_watchdog():
    """Inicializa el watchdog según configuración"""
    global wdt
    timeout = WDT_TIMEOUTS.get(WDT_LEVEL)
    if timeout:
        try:
            wdt = WDT(timeout=timeout)
            log("Watchdog ACTIVADO nivel {} ({} ms)".format(WDT_LEVEL, timeout))
        except Exception as e:
            log("No se pudo iniciar WDT: {}".format(e))
    else:
        log("Watchdog DESACTIVADO")

def feed_watchdog():
    """Alimenta el watchdog si está activo"""
    if wdt:
        try:
            wdt.feed()
        except:
            pass

# ========= RED =========
wlan = network.WLAN(network.STA_IF)

# ========= AUTENTICACIÓN HTTP =========

# Pre-compilar credenciales esperadas
_auth_credentials = None
_auth_encoded = None

if HTTP_USERNAME and HTTP_PASSWORD:
    _auth_credentials = "{}:{}".format(HTTP_USERNAME, HTTP_PASSWORD)
    try:
        _auth_encoded = ubinascii.b2a_base64("{}:{}".format(
            HTTP_USERNAME, HTTP_PASSWORD).encode()).decode().strip()
    except:
        pass

def check_auth(auth_header):
    """Verifica autenticación HTTP Basic"""
    if _auth_credentials is None:
        return True
    
    if not auth_header:
        return False
    
    try:
        parts = auth_header.split(' ', 1)
        if len(parts) != 2 or parts[0].lower() != 'basic':
            return False
        
        # Comparación directa si tenemos el valor pre-codificado
        if _auth_encoded and parts[1] == _auth_encoded:
            return True
        
        decoded = ubinascii.a2b_base64(parts[1]).decode()
        return decoded == _auth_credentials
    except:
        return False

# ========= SENSOR =========

class SensorManager:
    """Gestiona la lectura del sensor SHT41"""

    __slots__ = ['i2c', 'sensor', 'last_read', 'last_ok_time', 'last_ok_ticks',
                 'error_count', '_reads', '_reinit_needed']

    def __init__(self):
        self.i2c = None
        self.sensor = None
        self.last_read = None
        self.last_ok_time = 0
        self.last_ok_ticks = 0
        self.error_count = 0
        self._reads = 0
        self._reinit_needed = False

    def init_sensor(self):
        """Inicializa el bus I2C y el sensor"""
        try:
            self.i2c = I2C(0, scl=Pin(I2C_SCL), sda=Pin(I2C_SDA), freq=I2C_FREQ)
            self.sensor = SHT41(self.i2c)
            self._reinit_needed = False
            return True
        except Exception as e:
            self.sensor = None
            self._fail("Error iniciando sensor: {}".format(e))
            return False

    def _fail(self, msg):
        """Cuenta un fallo sin machacar la flash con el mismo mensaje"""
        self.error_count += 1
        if self.error_count <= 3 or self.error_count % LOG_EVERY == 0:
            log("{} (fallo #{})".format(msg, self.error_count))

    def current(self):
        """Última lectura, o None si no hay o está caducada"""
        if self.last_read is None:
            return None
        if time.ticks_diff(time.ticks_ms(), self.last_ok_ticks) > SENSOR_MAX_AGE * 1000:
            self.last_read = None
        return self.last_read

    async def read_loop(self):
        """Loop principal de lectura del sensor"""
        while True:
            # Reinicializar si es necesario
            if self._reinit_needed or self.sensor is None:
                if not self.init_sensor():
                    await asyncio.sleep(SENSOR_READ_INTERVAL)
                    continue

            try:
                # Leer sensor
                t, h = self.sensor.read()

                # Actualizar última lectura
                now = time.time() + EPOCH_OFFSET
                self.last_read = {
                    "temperature": round(t, 2),
                    "humidity": round(h, 2),
                    "timestamp": int(now)
                }
                self.last_ok_time = int(now)
                self.last_ok_ticks = time.ticks_ms()

                if self.error_count or self._reads % LOG_EVERY == 0:
                    log("Lectura OK: T={:.2f}°C H={:.2f}%".format(t, h))
                self._reads += 1
                self.error_count = 0

            except Exception as e:
                self._fail("Fallo lectura SHT41: {}".format(e))

                # Reinicializar tras varios fallos consecutivos
                if self.error_count % 3 == 0:
                    self._reinit_needed = True

            self.current()  # descarta la lectura si ha caducado
            await asyncio.sleep(SENSOR_READ_INTERVAL)

sensor_manager = SensorManager()

# ========= HTTP SERVER =========

# Pre-compilar respuestas completas
HTTP_401_RESPONSE = (
    b"HTTP/1.1 401 Unauthorized\r\n"
    b"WWW-Authenticate: Basic realm=\"Sensor Monitor\"\r\n"
    b"Content-Type: application/json\r\n"
    b"Connection: close\r\n\r\n"
    b"{\"error\": \"unauthorized\"}"
)

HTTP_404_RESPONSE = (
    b"HTTP/1.1 404 Not Found\r\n"
    b"Content-Type: application/json\r\n"
    b"Connection: close\r\n\r\n"
    b"{\"error\": \"not found\"}"
)

def write_headers(writer, status, content_type):
    writer.write("HTTP/1.1 {}\r\n".format(status).encode())
    writer.write("Content-Type: {}\r\n".format(content_type).encode())
    writer.write(b"Connection: close\r\n\r\n")

async def send_response(writer, status, content_type, body):
    """Envía una respuesta HTTP completa"""
    write_headers(writer, status, content_type)
    writer.write(body.encode() if isinstance(body, str) else body)
    await writer.drain()

async def send_log_file(writer):
    """Envía el log por bloques: entero no cabe con garantías en la RAM"""
    write_headers(writer, STATUS_OK, CONTENT_TEXT)
    try:
        f = open(LOG_FILE, "rb")
    except OSError:
        writer.write(b"No log file available")
        await writer.drain()
        return
    with f:
        while True:
            chunk = f.read(512)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()

async def read_request(reader):
    """Devuelve (path, cabecera Authorization) o None si la petición no vale"""
    parts = (await reader.readline()).decode().split()
    if len(parts) < 2:
        return None

    auth_header = None
    for _ in range(HTTP_MAX_HEADERS):
        line = await reader.readline()
        # b"" = el cliente cerró la conexión
        if not line or line == b"\r\n":
            # La query string (?x=1) no forma parte de la ruta
            return parts[1].split("?")[0], auth_header
        if line[:14].lower() == b"authorization:":
            auth_header = line[14:].decode().strip()
    return None

async def route(writer, path):
    if path == "/api/sensor":
        reading = sensor_manager.current()
        if reading is None:
            await send_response(writer, STATUS_503, CONTENT_JSON,
                                json.dumps({"error": "no sensor data"}))
        else:
            await send_response(writer, STATUS_OK, CONTENT_JSON, json.dumps(reading))

    elif path == "/api/health":
        is_connected = wlan.isconnected()
        await send_response(writer, STATUS_OK, CONTENT_JSON, json.dumps({
            "status": "ok",
            "sensor_ok": sensor_manager.current() is not None,
            "wifi_connected": is_connected,
            "ip": wlan.ifconfig()[0] if is_connected else None,
            "uptime_sec": uptime_ms() // 1000,
            "last_sensor_ok": sensor_manager.last_ok_time,
            "sensor_error_count": sensor_manager.error_count
        }))

    elif path == "/api/logs":
        await send_response(writer, STATUS_OK, CONTENT_JSON,
                            json.dumps({"logs": list(logs)}))

    elif path == "/api/mem":
        # gc.collect() retorna None en MicroPython: se mide antes y después
        mem_before = gc.mem_free()
        gc.collect()
        free = gc.mem_free()
        alloc = gc.mem_alloc()
        await send_response(writer, STATUS_OK, CONTENT_JSON, json.dumps({
            "heap_free": free,
            "heap_alloc": alloc,
            "gc_freed_bytes": free - mem_before,
            "heap_total": free + alloc
        }))

    elif path == "/log.txt":
        await send_log_file(writer)

    else:
        writer.write(HTTP_404_RESPONSE)
        await writer.drain()

async def http_handler(reader, writer):
    """Maneja peticiones HTTP"""
    try:
        # Sin límite de tiempo, un cliente mudo retiene el socket para siempre
        request = await asyncio.wait_for(read_request(reader), HTTP_TIMEOUT)
        if request is None:
            return

        path, auth_header = request
        if not check_auth(auth_header):
            writer.write(HTTP_401_RESPONSE)
            await writer.drain()
            return

        await route(writer, path)

    except asyncio.TimeoutError:
        pass
    except Exception as e:
        log("Error HTTP: {}".format(e))
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass

async def start_http_server():
    """Inicia el servidor HTTP"""
    if not wlan.isconnected():
        log("Esperando WiFi antes de iniciar API...")
        while not wlan.isconnected():
            await asyncio.sleep(2)

    log("API HTTP activa en puerto 80")
    if _auth_credentials:
        log("Autenticación HTTP ACTIVADA")
    else:
        log("⚠️ Autenticación HTTP DESACTIVADA")

    server = await asyncio.start_server(
        http_handler,
        "0.0.0.0",
        80,
        backlog=HTTP_BACKLOG
    )
    await server.wait_closed()

# ========= MANTENIMIENTO =========

# ticks_ms() da la vuelta cada ~12,4 días: el uptime se acumula por tramos
_uptime_total = 0
_uptime_last = time.ticks_ms()

def uptime_ms():
    global _uptime_total, _uptime_last
    now = time.ticks_ms()
    _uptime_total += time.ticks_diff(now, _uptime_last)
    _uptime_last = now
    return _uptime_total

async def maintenance_loop():
    """Loop de mantenimiento periódico"""
    gc_counter = 0

    while True:
        feed_watchdog()
        uptime_ms()

        # Garbage collection menos frecuente
        gc_counter += 1
        if gc_counter >= (GC_INTERVAL // HEALTH_CHECK_INTERVAL):
            gc.collect()
            gc_counter = 0

        await asyncio.sleep(HEALTH_CHECK_INTERVAL)

# ========= MAIN =========

async def main():
    """Función principal de la aplicación"""
    log("=" * 50)
    log("Iniciando aplicación principal")
    log("=" * 50)
    
    init_watchdog()
    
    # Iniciar tareas asíncronas
    asyncio.create_task(sensor_manager.read_loop())
    asyncio.create_task(start_http_server())
    asyncio.create_task(maintenance_loop())
    
    # Mantener el loop principal vivo
    while True:
        await asyncio.sleep(3600)

try:
    asyncio.run(main())
except KeyboardInterrupt:
    log("Aplicación detenida por usuario")
except Exception as e:
    log("Error crítico: {}".format(e))
