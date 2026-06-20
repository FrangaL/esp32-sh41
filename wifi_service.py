import network
import uasyncio as asyncio
import socket
import ntptime
import time

try:
    from secrets import WIFI_SSID, WIFI_PASSWORD, STATIC_IP, NTP_SERVERS
except ImportError:
    print("ERROR: Falta archivo secrets.py - ver secrets.py.example")
    WIFI_SSID = "Red_Principal"
    WIFI_PASSWORD = "clave1"
    STATIC_IP = ("192.168.1.50", "255.255.255.0", "192.168.1.1", "8.8.8.8")
    NTP_SERVERS = ["pool.ntp.org", "time.google.com"]

# ========= CONFIG WIFI - CONSTANTES =========
RECONNECT_INTERVAL = 10
CONNECT_TIMEOUT = 10
CHECK_INTERVAL = 30
NTP_SYNC_INTERVAL = 3600
INTERNET_CHECK_TIMEOUT = 2
DNS_SERVER = "8.8.8.8"
DNS_PORT = 53

# Pre-resolver dirección DNS para internet check
_dns_addr = None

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
    """Verifica si hay conexión a internet real"""
    global _dns_addr
    
    try:
        # Caché de la dirección DNS
        if _dns_addr is None:
            _dns_addr = socket.getaddrinfo(DNS_SERVER, DNS_PORT)[0][-1]
        
        s = socket.socket()
        s.settimeout(INTERNET_CHECK_TIMEOUT)
        try:
            s.connect(_dns_addr)
            return True
        finally:
            s.close()
    except:
        # Invalidar caché si falló
        _dns_addr = None
        return False


async def connect_to_network():
    """Conecta a la red WiFi con IP estática"""
    if wlan.isconnected():
        return True

    print("🔄 Conectando a WiFi:", WIFI_SSID)
    
    # Disconnect antes de conectar para limpiar estado
    try:
        wlan.disconnect()
    except:
        pass
    
    await asyncio.sleep_ms(500)
    wlan.connect(WIFI_SSID, WIFI_PASSWORD)

    # Polling optimizado - check cada 500ms
    timeout = CONNECT_TIMEOUT
    while timeout > 0:
        if wlan.isconnected():
            wlan.ifconfig(STATIC_IP)
            print("✅ Conectado. IP:", wlan.ifconfig()[0])
            return True
        
        await asyncio.sleep_ms(500)
        timeout -= 0.5

    print("❌ No se pudo conectar al WiFi")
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
    """Supervisa conectividad real a internet"""
    consecutive_failures = 0
    
    while True:
        if wlan.isconnected():
            ok = await internet_ok()
            
            if not ok:
                consecutive_failures += 1
                print("🌐 Sin internet (fallo #{}). Verificando...".format(consecutive_failures))
                
                # Solo reiniciar tras 3 fallos consecutivos
                if consecutive_failures >= 3:
                    print("Reiniciando WiFi tras múltiples fallos...")
                    try:
                        wlan.disconnect()
                    except:
                        pass
                    consecutive_failures = 0
            else:
                # Reset contador en éxito
                if consecutive_failures > 0:
                    print("✅ Conectividad a internet restaurada")
                    consecutive_failures = 0
        else:
            consecutive_failures = 0
        
        await asyncio.sleep(CHECK_INTERVAL)


async def ntp_sync_loop():
    """Sincroniza hora con servidores NTP"""
    ntp_failures = {}  # Track failures por servidor
    last_success_server = None
    
    while True:
        if wlan.isconnected():
            synced = False
            
            # Intentar primero con el último servidor exitoso
            server_list = list(NTP_SERVERS)
            if last_success_server and last_success_server in server_list:
                server_list.remove(last_success_server)
                server_list.insert(0, last_success_server)
            
            for server in server_list:
                # Skip servidores con 5+ fallos recientes
                if ntp_failures.get(server, 0) >= 5:
                    continue
                
                try:
                    ntptime.host = server
                    ntptime.settime()
                    
                    # Convertir timestamp a struct_time
                    lt = time.localtime()
                    print("🕒 Hora sincronizada desde {}: {:04d}-{:02d}-{:02d} {:02d}:{:02d}:{:02d}".format(
                        server, lt[0], lt[1], lt[2], lt[3], lt[4], lt[5]))
                    
                    synced = True
                    last_success_server = server
                    ntp_failures[server] = 0  # Reset failures
                    break
                    
                except Exception as e:
                    ntp_failures[server] = ntp_failures.get(server, 0) + 1
                    print("⚠️ Error NTP {} (fallo #{}): {}".format(
                        server, ntp_failures[server], e))
                    continue
            
            if not synced:
                print("❌ No se pudo sincronizar con ningún servidor NTP")
                # Reset failure counters después de un ciclo completo fallido
                ntp_failures = {}
        
        await asyncio.sleep(NTP_SYNC_INTERVAL)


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
