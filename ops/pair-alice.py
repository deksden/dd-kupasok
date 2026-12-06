import argparse
import asyncio
import json
import logging
import subprocess
from pathlib import Path
from urllib.parse import quote, urlsplit

import qrcode
from aiohttp import ClientSession, ClientTimeout
from alice_vendor.yandex_dialog import YandexDialog
from alice_vendor.yandex_session import YandexSession

from alice_import import fetch_list
from kupasok import MAX_ITEM, MAX_SNAPSHOT_ITEMS


IOT = "https://iot.quasar.yandex.ru"


async def connect(login, qr_path):
    timeout = ClientTimeout(total=25)
    async with ClientSession(timeout=timeout) as http:
        session = YandexSession(http)
        url = await session.get_qr()
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname not in {"passport.yandex.ru", "ya.ru", "yandex.ru"}:
            raise ValueError("Unexpected QR destination")
        with qr_path.open("xb") as output:
            qrcode.make(url).save(output, format="PNG")
        print(f"QR ready: {qr_path}", flush=True)
        try:
            async with asyncio.timeout(300):
                while not (result := await session.login_qr()).ok:
                    await asyncio.sleep(3)
        finally:
            qr_path.unlink(missing_ok=True)
        if result.display_login.lower() != login.lower() or not result.x_token:
            raise PermissionError("Unexpected Yandex account")
        token = result.x_token
        session.x_token = token
        print("Yandex login verified", flush=True)
        async with await session.get(f"{IOT}/m/v3/user/devices") as response:
            devices = await response.json()
        speaker = next(
            device for home in devices["households"] if "sharing_info" not in home
            for device in home["all"] if device["type"].startswith("devices.types.smart_speaker")
        )
        speaker_id = quote(speaker["id"], safe="")
        async with await session.get(f"{IOT}/m/user/devices/{speaker_id}/configuration") as response:
            settings = (await response.json())["quasar_info"]

    device_id, platform = settings["device_id"], settings["platform"]
    async with ClientSession(timeout=timeout) as http:
        session = YandexSession(http, x_token=token)
        if not await session.login_token(token):
            raise PermissionError("Could not restore Yandex session")
        titles = await fetch_list(YandexDialog(session, device_id, platform), MAX_ITEM, MAX_SNAPSHOT_ITEMS)
        print(f"Read {len(titles)} items using a restored session", flush=True)
    return {"x_token": token, "device_id": device_id, "platform": platform}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("host")
    parser.add_argument("login")
    parser.add_argument("qr", type=Path)
    settings = parser.parse_args()
    logging.getLogger("alice_vendor").disabled = True
    logging.getLogger("alice_vendor.yandex_session").disabled = True
    try:
        data = asyncio.run(connect(settings.login, settings.qr))
        subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", settings.host,
             "sudo -n /opt/dd-kupasok/configure-alice-import enable"],
            input=json.dumps(data).encode(), check=True, timeout=45,
        )
    except Exception as error:
        raise SystemExit(f"Pairing failed ({type(error).__name__})") from None


if __name__ == "__main__":
    main()
