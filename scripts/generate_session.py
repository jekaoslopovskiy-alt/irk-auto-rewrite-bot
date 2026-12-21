"""Helper script to authorize and generate a Telethon StringSession.

Supports:
1. QR-code login (Recommended - instantly scans via Telegram app -> Settings -> Devices -> Link Device).
2. Phone number + confirmation code (code arrives in the official Telegram app chat, 5 digits).

Automatically saves the resulting TELEGRAM_SESSION_STRING into .env.
"""
import asyncio
import os
import re
import sys
from pathlib import Path
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession

try:
    import qrcode
except ImportError:
    qrcode = None


def load_env_values() -> tuple[int, str, str]:
    env_path = Path(".env")
    api_id = 0
    api_hash = ""
    phone = ""

    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("TELEGRAM_API_ID="):
                val = line.split("=", 1)[1].strip().strip('"').strip("'")
                try:
                    api_id = int(val)
                except ValueError:
                    pass
            elif line.startswith("TELEGRAM_API_HASH="):
                api_hash = line.split("=", 1)[1].strip().strip('"').strip("'")
            elif line.startswith("TELEGRAM_PHONE="):
                phone = line.split("=", 1)[1].strip().strip('"').strip("'")

    return api_id, api_hash, phone


def update_env_session(new_session_str: str) -> bool:
    env_path = Path(".env")
    if not env_path.exists():
        return False

    content = env_path.read_text(encoding="utf-8")
    if re.search(r"^TELEGRAM_SESSION_STRING=.*$", content, flags=re.MULTILINE):
        updated = re.sub(
            r"^TELEGRAM_SESSION_STRING=.*$",
            f"TELEGRAM_SESSION_STRING={new_session_str}",
            content,
            flags=re.MULTILINE,
        )
    else:
        updated = content + f"\nTELEGRAM_SESSION_STRING={new_session_str}\n"

    env_path.write_text(updated, encoding="utf-8")
    return True


async def login_via_qr(client: TelegramClient) -> bool:
    """Login by scanning QR code from Telegram mobile app."""
    print("\nГенерируем QR-код для входа...")
    qr_login = await client.qr_login()

    if qrcode:
        qr = qrcode.QRCode()
        qr.add_data(qr_login.url)
        qr.make()
        print("\n" + "=" * 50)
        print("ОТСКАНИРУЙТЕ ЭТОТ QR-КОД В ПРИЛОЖЕНИИ TELEGRAM:")
        print("В Telegram на телефоне: Настройки -> Устройства -> Подключить устройство")
        print("=" * 50 + "\n")
        qr.print_ascii(invert=True)
        print("\n" + "=" * 50)

        # Also save as image and open it
        try:
            img_path = Path("scripts/telegram_qr.png")
            img = qr.make_image(fill_color="black", back_color="white")
            img.save(str(img_path))
            print(f"QR-код также сохранён как картинка: {img_path.absolute()}")
            if sys.platform == "win32":
                os.startfile(str(img_path))
        except Exception:
            pass
    else:
        print(f"\nСсылка для входа: {qr_login.url}\n")

    print("\nОжидаем сканирования QR-кода на телефоне...")
    try:
        await qr_login.wait(timeout=120)
        return True
    except SessionPasswordNeededError:
        print("\nДля аккаунта включен пароль двухфакторной аутентификации (2FA).")
        password = input("Введите пароль 2FA: ").strip()
        await client.sign_in(password=password)
        return True
    except asyncio.TimeoutError:
        print("\n❌ Время ожидания QR-кода истекло (2 минуты). Попробуйте снова.")
        return False
    except Exception as e:
        print(f"\nОшибка при входе по QR: {e}")
        return False


async def login_via_phone(client: TelegramClient, phone: str) -> bool:
    """Login using phone number and confirmation code."""
    print(f"\nОтправляем запрос на номер: {phone}")
    sent_code = await client.send_code_request(phone)
    print("\n" + "=" * 60)
    print("ВАЖНО: Код (обычно 5 цифр) приходит НЕ по SMS, а прямо")
    print("в приложение Telegram на телефоне (в чат 'Telegram / Служебные уведомления')!")
    print("=" * 60)

    code = input("\nВведите 5-значный код из Telegram: ").strip()
    try:
        await client.sign_in(phone=phone, code=code, phone_code_hash=sent_code.phone_code_hash)
        return True
    except SessionPasswordNeededError:
        print("\nВключена двухфакторная аутентификация (2FA).")
        password = input("Введите ваш 2FA пароль: ").strip()
        await client.sign_in(password=password)
        return True
    except Exception as e:
        print(f"\nОшибка при авторизации: {e}")
        return False


async def main() -> None:
    print("=" * 60)
    print("Авторизация Telethon для бота «На колёсах»")
    print("=" * 60)

    api_id, api_hash, phone = load_env_values()

    if not api_id or not api_hash:
        api_id = int(input("Введите TELEGRAM_API_ID: ").strip())
        api_hash = input("Введите TELEGRAM_API_HASH: ").strip()

    if not phone:
        phone = input("Введите номер телефона (+7...): ").strip()

    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.connect()

    print("\nВыберите способ входа:")
    print("1. По QR-коду (самый простой — без СМС, сканированием с телефона) [По умолчанию]")
    print("2. По номеру телефона и коду из Telegram")
    choice = input("Ваш выбор [1/2, Enter для QR]: ").strip()

    success = False
    if choice == "2":
        success = await login_via_phone(client, phone)
    else:
        success = await login_via_qr(client)

    if success:
        session_str = client.session.save()
        me = await client.get_me()
        print("\n" + "=" * 60)
        print(f"🎉 УСПЕШНАЯ АВТОРИЗАЦИЯ! Аккаунт: {me.first_name} (@{me.username or me.phone})")
        print("=" * 60)

        saved = update_env_session(session_str)
        if saved:
            print("✅ Новая сессия автоматически сохранена в .env (TELEGRAM_SESSION_STRING)!")
        else:
            print(f"Скопируйте строку в .env:\nTELEGRAM_SESSION_STRING={session_str}")

        print("\nТеперь бот сможет читать каналы (@drom, @irkdtp и др.) без ошибок.")
    else:
        print("\n❌ Не удалось авторизоваться. Запустите скрипт еще раз.")

    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
