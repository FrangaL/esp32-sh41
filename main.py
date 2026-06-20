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

# Pre-compilar strings repetidos
STATUS_OK = "200 OK"
STATUS_404 = "404 Not Found"
STATUS_401 = "401 Unauthorized"
CONTENT_JSON = "application/json"
CONTENT_TEXT = "text/plain"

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
    
    __slots__ = ['i2c', 'sensor', 'last_read', 'last_ok_time', 'error_count', '_reinit_needed']
    
    def __init__(self):
        self.i2c = None
        self.sensor = None
        self.last_read = None
        self.last_ok_time = 0
        self.error_count = 0
        self._reinit_needed = False
        self.init_sensor()

    def init_sensor(self):
        """Inicializa el bus I2C y el sensor"""
        try:
            if self.i2c:
                try:
                    self.i2c.deinit()
                except:
                    pass
            
            self.i2c = I2C(0, scl=Pin(I2C_SCL), sda=Pin(I2C_SDA), freq=I2C_FREQ)
            self.sensor = SHT41(self.i2c)
            self.error_count = 0
            self._reinit_needed = False
            log("Sensor SHT41 inicializado")
            return True
        except Exception as e:
            log("Error iniciando sensor: {}".format(e))
            self.sensor = None
            return False

    async def read_loop(self):
        """Loop principal de lectura del sensor"""
        while True:
            try:
                # Reinicializar si es necesario
                if self._reinit_needed or self.sensor is None:
                    if not self.init_sensor():
                        await asyncio.sleep(5)
                        continue

                # Leer sensor
                t, h = self.sensor.read()

                # Actualizar última lectura
                self.last_read = {
                    "temperature": round(t, 2),
                    "humidity": round(h, 2),
                    "timestamp": time.time()
                }
                self.last_ok_time = time.time()
                self.error_count = 0

                log("Lectura OK: T={:.2f}°C H={:.2f}%".format(t, h))

            except Exception as e:
                self.error_count += 1
                log("Fallo lectura SHT41 (error #{}): {}".format(self.error_count, e))
                
                # Marcar para reinicialización tras múltiples fallos
                if self.error_count >= 3:
                    log("Marcando sensor para reinicialización...")
                    self._reinit_needed = True

            feed_watchdog()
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

async def send_response(writer, status, content_type, body):
    """Envía una respuesta HTTP completa"""
    try:
        # Construir headers
        writer.write("HTTP/1.1 {}\r\n".format(status).encode())
        writer.write("Content-Type: {}\r\n".format(content_type).encode())
        writer.write(b"Connection: close\r\n\r\n")
        
        # Enviar body (puede ser str o bytes)
        if isinstance(body, str):
            writer.write(body.encode())
        else:
            writer.write(body)
        
        await writer.drain()
    finally:
        await writer.aclose()

async def send_unauthorized(writer):
    """Envía respuesta 401"""
    try:
        writer.write(HTTP_401_RESPONSE)
        await writer.drain()
    finally:
        await writer.aclose()

async def http_handler(reader, writer):
    """Maneja peticiones HTTP"""
    auth_header = None
    
    try:
        # Leer request line
        line = await reader.readline()
        if not line:
            await writer.aclose()
            return

        # Parsear método y path
        parts = line.decode().strip().split(None, 2)
        if len(parts) < 2:
            await writer.aclose()
            return
            
        method, path = parts[0], parts[1]

        # Leer headers - solo buscar Authorization
        # FIX: añadido "not header_line" para salir si el cliente cierra la
        # conexión antes de enviar \r\n (evita loop infinito sobre b"")
        while True:
            header_line = await reader.readline()
            if not header_line or header_line == b"\r\n":
                break
            
            # Buscar Authorization header
            if header_line[:14].lower() == b"authorization:":
                auth_header = header_line[14:].decode().strip()

        # Verificar autenticación
        if not check_auth(auth_header):
            await send_unauthorized(writer)
            return

        # Routing
        if path == "/api/sensor":
            response = json.dumps(sensor_manager.last_read or {})
            await send_response(writer, STATUS_OK, CONTENT_JSON, response)

        elif path == "/api/health":
            is_connected = wlan.isconnected()
            response = json.dumps({
                "status": "ok",
                "wifi_connected": is_connected,
                "ip": wlan.ifconfig()[0] if is_connected else None,
                "uptime_sec": time.ticks_ms() // 1000,
                "last_sensor_ok": sensor_manager.last_ok_time,
                "sensor_error_count": sensor_manager.error_count
            })
            await send_response(writer, STATUS_OK, CONTENT_JSON, response)

        elif path == "/api/logs":
            response = json.dumps({"logs": list(logs)})
            await send_response(writer, STATUS_OK, CONTENT_JSON, response)

        elif path == "/api/mem":
            # FIX: gc.collect() retorna None en MicroPython, no bytes liberados.
            # Medimos mem_free() antes y después para calcular bytes reales liberados.
            mem_before = gc.mem_free()
            gc.collect()
            free = gc.mem_free()
            alloc = gc.mem_alloc()
            response = json.dumps({
                "heap_free": free,
                "heap_alloc": alloc,
                "gc_freed_bytes": free - mem_before,
                "heap_total": free + alloc
            })
            await send_response(writer, STATUS_OK, CONTENT_JSON, response)

        elif path == "/log.txt":
            try:
                with open(LOG_FILE, "r") as f:
                    content = f.read()
            except:
                content = "No log file available"

            await send_response(writer, STATUS_OK, CONTENT_TEXT, content)

        else:
            writer.write(HTTP_404_RESPONSE)
            await writer.drain()
            await writer.aclose()

        feed_watchdog()

    except Exception as e:
        log("Error HTTP: {}".format(e))
        try:
            await writer.aclose()
        except:
            pass

async def start_http_server():
    """Inicia el servidor HTTP"""
    while not wlan.isconnected():
        log("Esperando WiFi antes de iniciar API...")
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

async def maintenance_loop():
    """Loop de mantenimiento periódico"""
    gc_counter = 0
    
    while True:
        feed_watchdog()
        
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
