import network
import uasyncio as asyncio
import ntptime
import time

try:
    from secrets import WIFI_SSID, WIFI_PASSWORD, STATIC_IP, NTP_SERVERS
except ImportError:
    print("ERROR: Falta archivo secrets.py - ver secrets.py.example")
    WIFI_SSID = None
    WIFI_PASSWORD = None
    STATIC_IP = None
    NTP_SERVERS = []

# ========= CONFIG WIFI - CONSTANTES =========
RECONNECT_INTERVAL = 10
CONNECT_TIMEOUT = 10
CHECK_INTERVAL = 30
NTP_SYNC_INTERVAL = 3600
NTP_RETRY_INTERVAL = 60
NTP_WAIT_WIFI = 5
INTERNET_CHECK_TIMEOUT = 2
DNS_SERVER = "8.8.8.8"
DNS_PORT = 53

# ========= INICIALIZACIÓN =========
wlan = network.WLAN(network.STA_IF)
wlan.active(True)

# Deshabilitar power management para estabilidad
try:
    wlan.config(pm=0xa11140)
except:
    pass

# ========= FUNCIONES HELPER =========

async def internet_ok():
    """Verifica si hay conexión a internet real, sin bloquear el resto de tareas"""
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(DNS_SERVER, DNS_PORT), INTERNET_CHECK_TIMEOUT)
        # open_connection no detecta una conexión rechazada: hay que escribir
        writer.write(b"\x00\x00")
        await writer.drain()
        writer.close()
        await writer.wait_closed()
        return True
    except Exception:
        return False


async def connect_to_network():
    """Conecta a la red WiFi con IP estática"""
    if WIFI_SSID is None:
        return False

    # Nunca propagar excepciones: matarían a la tarea supervisora
    try:
        # La IP estática se fija antes de conectar (así no se pide DHCP)
        wlan.ifconfig(STATIC_IP)

        if wlan.isconnected():
            return True

        print("🔄 Conectando a WiFi:", WIFI_SSID)

        # Disconnect antes de conectar para limpiar estado
        try:
            wlan.disconnect()
        except Exception:
            pass

        await asyncio.sleep_ms(500)
        wlan.connect(WIFI_SSID, WIFI_PASSWORD)

        # Polling optimizado - check cada 500ms
        for _ in range(CONNECT_TIMEOUT * 2):
            if wlan.isconnected():
                print("✅ Conectado. IP:", wlan.ifconfig()[0])
                return True
            await asyncio.sleep_ms(500)

        print("❌ No se pudo conectar al WiFi")
    except Exception as e:
        print("❌ Error WiFi:", e)
    return False


async def wifi_supervisor():
    """Supervisa y reconecta WiFi si se cae"""
    reconnect_attempts = 0
    
    while True:
        if not wlan.isconnected():
            reconnect_attempts += 1
            print("⚠️ WiFi caído (intento #{}). Reconectando...".format(reconnect_attempts))
            
            # Disconnect explícito antes de reconectar
            try:
                wlan.disconnect()
            except:
                pass
            
            await asyncio.sleep(1)
            
            if await connect_to_network():
                reconnect_attempts = 0
            else:
                # Backoff exponencial limitado a 30 segundos
                delay = min(reconnect_attempts * 2, 30)
                print("Reintentando en {} segundos...".format(delay))
                await asyncio.sleep(delay)
        else:
            # Reset contador si está conectado
            if reconnect_attempts > 0:
                reconnect_attempts = 0
            await asyncio.sleep(RECONNECT_INTERVAL)


async def internet_supervisor():
    """Informa de la conectividad a internet.

    No reinicia el WiFi: si cae el router/ISP, la API debe seguir
    accesible desde la red local.
    """
    was_ok = True

    while True:
        if wlan.isconnected():
            ok = await internet_ok()
            if ok != was_ok:
                print("✅ Conectividad a internet restaurada" if ok else "🌐 Sin internet")
                was_ok = ok

        await asyncio.sleep(CHECK_INTERVAL)


async def ntp_sync_loop():
    """Sincroniza hora con servidores NTP"""
    last_success_server = None

    while True:
        delay = NTP_WAIT_WIFI

        if wlan.isconnected():
            delay = NTP_RETRY_INTERVAL

            # Intentar primero con el último servidor exitoso
            server_list = list(NTP_SERVERS)
            if last_success_server in server_list:
                server_list.remove(last_success_server)
                server_list.insert(0, last_success_server)

            for server in server_list:
                try:
                    ntptime.host = server
                    ntptime.settime()
                    lt = time.localtime()
                    print("🕒 Hora sincronizada desde {}: {:04d}-{:02d}-{:02d} {:02d}:{:02d}:{:02d}".format(
                        server, lt[0], lt[1], lt[2], lt[3], lt[4], lt[5]))
                    last_success_server = server
                    delay = NTP_SYNC_INTERVAL
                    break
                except Exception as e:
                    print("⚠️ Error NTP {}: {}".format(server, e))
                    # ntptime bloquea: ceder el turno entre intentos
                    await asyncio.sleep_ms(0)
            else:
                print("❌ No se pudo sincronizar con ningún servidor NTP")

        await asyncio.sleep(delay)


async def start():
    """Inicia todos los servicios de red"""
    print("🚀 Iniciando servicio WiFi...")
    
    # Conectar inicial
    if not await connect_to_network():
        print("⚠️ Fallo en conexión inicial, supervisores se encargarán...")
    
    # Iniciar supervisores
    asyncio.create_task(wifi_supervisor())
    asyncio.create_task(internet_supervisor())
    asyncio.create_task(ntp_sync_loop())
    
    print("✅ Servicios WiFi iniciados")
