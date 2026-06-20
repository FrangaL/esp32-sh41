import uasyncio as asyncio
import wifi_service

async def main():
    await wifi_service.start()

asyncio.run(main())
