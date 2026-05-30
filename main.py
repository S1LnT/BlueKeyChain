import asyncio
import os
import signal
import sys
import dbus
import logging
import time
import configparser
import shutil
from json import loads
from pathlib import Path
from bleak import BleakScanner
from systemd.journal import JournalHandler
from notifypy import Notify
from evdev import InputDevice, ecodes

# --- Environment ---
# os.environ["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/run/user/1000/bus"

usr_config_dir = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
root_path = Path(__file__).resolve().parent
conf_path = os.path.join(usr_config_dir, "bluekeychain")
conf_file = os.path.join(conf_path, "bluekeychain.conf")

if not os.path.exists(conf_path):
    os.makedirs(conf_path)
if not os.path.exists(conf_file):
    shutil.copyfile(os.path.join(root_path, "bluekeychain.conf"), conf_file)

# --- Config ---
config = configparser.ConfigParser()
config.read(conf_file)

# hardware
dev_path = config["hardware"]["input_dev"]
screen_class_loc = config["hardware"]["screen_class_loc"]
battery_class_loc = config["hardware"]["battery_class_loc"]
min_battery_perc = int(config["hardware"]["min_battery_perc"])

# bluetooth
MIN_RSSI = int(config["bluetooth"]["min_rssi"])
allowed_devices = config["bluetooth"]["allowed_devices"]

# key reader
KEY_DEBOUNCE_SEC = float(config["key_reader"]["key_debounce_sec"])
UNLOCK_REQUEST_TTL = float(config["key_reader"]["unlock_request_ttl"])
DESIRED_KEY = "KEY_" + config["key_reader"]["key"].upper()

# debug
enable_debug = loads(config["debug"]["enable_debug"].lower())

# --- State ---
session_lock = "idle"
unlock_request = asyncio.Event()
unlock_request_task = None

keyreader_stop = asyncio.Event()
keyreader_task = None
last_key_time = 0

last_rssi = -1000
last_seen = 0
bt_lock = asyncio.Lock()

main_loop = None

scanner_running = False
# --- Logging ---
logger = logging.getLogger(__name__)
logger.propagate = False
journal_handler = JournalHandler()
journal_handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
logger.addHandler(journal_handler)
logger.setLevel(logging.DEBUG if enable_debug else logging.WARNING)
logger.debug(f"logging debug mode = {enable_debug}")


# --- Exception handling ---
def handle_exception(exc_type, exc_value, exc_traceback):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return
    logger.critical("Uncaught exception", exc_info=(exc_type, exc_value, exc_traceback))


sys.excepthook = handle_exception

# --- Notifications ---
icon_path = os.path.join(root_path, "assets/icon.png")
notification = Notify()
notification.application_name = "BlueKeyChain"
notification.title = "Session unlocked"
notification.icon = icon_path


# --- Signals ---
def handle_sigterm(signum, frame):
    sys.exit(0)


signal.signal(signal.SIGTERM, handle_sigterm)
signal.signal(signal.SIGINT, handle_sigterm)

# --- DBus ---
bus = None
while True:
    try:
        bus = dbus.SessionBus()
        break
    except dbus.exceptions.DBusException:
        logger.warning("DBus session bus not ready yet, retrying...")
        time.sleep(5)
logger.debug("Connected to DBus session")

screensaver = bus.get_object("org.freedesktop.ScreenSaver", "/ScreenSaver")
iface = dbus.Interface(screensaver, "org.freedesktop.ScreenSaver")


# --- Utils ---
def get_screen_status():
    try:
        with open(screen_class_loc) as f:
            return f.read().strip()
    except Exception:
        return "disabled"


def get_battery_capacity():
    try:
        with open(battery_class_loc) as f:
            return int(f.read().strip())
    except Exception:
        return 100


def notify_user():
    logger.debug("notifying")
    notification.send()


# --- Bluetooth scan ---
async def scan():
    global last_rssi, last_seen, scanner_running, session_lock

    def detection_callback(device, advertisement_data):
        if device.address != allowed_devices:
            return

        rssi = advertisement_data.rssi
        if rssi is None:
            rssi = -1000

        async def update():
            global last_rssi, last_seen
            async with bt_lock:
                last_rssi = rssi
                last_seen = time.time()

            alias = device.name or "unknown"
            notification.message = f"by {alias}"
            logger.debug(f"RSSI: {rssi}")
            logger.debug(f"session status:{session_lock}")
            await update_session_lock()

        asyncio.get_running_loop().create_task(update())

    scanner = BleakScanner(detection_callback)

    while True:
        try:
            if iface.GetActive() != 1:
                if scanner_running:
                    await scanner.stop()
                    scanner_running = False
                    logger.debug("Bluetooth scanner stopped")
                await asyncio.sleep(0.5)
                continue

            if not scanner_running:
                await scanner.start()
                scanner_running = True
                logger.debug("Bluetooth scanner started")

            await asyncio.sleep(1)

        except Exception as e:
            if "No discovery started" not in str(e):
                logger.error(f"Scanner error: {e}")
            scanner_running = False


# --- Unlock request timer ---
async def reset_unlock_request_after_delay():
    try:
        await asyncio.sleep(UNLOCK_REQUEST_TTL)
        unlock_request.clear()
        logger.debug("unlock_request cleared by TTL")
    except Exception as e:
        logger.debug(f"there was an error while resetting unlock request: {e}")


def set_unlock_request():
    if not main_loop:
        return

    def _schedule():
        global unlock_request_task

        if not unlock_request.is_set():
            unlock_request.set()
            logger.debug("unlock_request set")

        # restart TTL watchdog
        if unlock_request_task and not unlock_request_task.done():
            unlock_request_task.cancel()

        unlock_request_task = asyncio.create_task(reset_unlock_request_after_delay())

    main_loop.call_soon_threadsafe(_schedule)


# --- Session logic ---
async def update_session_lock():
    logger.debug("updating session_lock")
    global session_lock
    async with bt_lock:
        rssi = last_rssi
        seen_ago = time.time() - last_seen

    if seen_ago > 10:
        rssi = -1000

    if rssi >= MIN_RSSI:
        logger.debug("session unlocked")
        session_lock = "unlocked"
    elif rssi < MIN_RSSI:
        logger.debug("session locked")
        session_lock = "locked"


async def unlock():
    global session_lock
    logger.debug("unlocking")
    if get_screen_status() == "enabled" and iface.GetActive() == 1:
        if session_lock == "unlocked":
            await asyncio.create_subprocess_exec("loginctl", "unlock-session")
            logger.debug("unlocked session")
            session_lock = "idle"
            notify_user()


# --- Key reader ---
async def key_reader():
    global last_key_time
    logger.debug("called key reader function")
    try:
        dev = InputDevice(dev_path)

        async for event in dev.async_read_loop():
            if keyreader_stop.is_set():
                break

            if (
                event.type == ecodes.EV_KEY
                and event.code == getattr(ecodes, DESIRED_KEY)
                and event.value == 1
            ):
                now = time.time()
                if now - last_key_time >= KEY_DEBOUNCE_SEC:
                    last_key_time = now
                    set_unlock_request()

    except Exception as e:
        logger.debug(f"there was an error while starting Keyreader task: {e}")
        await asyncio.sleep(1)
    else:
        logger.debug("Input device reconnected")


def start_keyreader():
    global keyreader_task
    logger.debug("starting key reader")
    if keyreader_task and not keyreader_task.done():
        return

    keyreader_stop.clear()
    keyreader_task = asyncio.create_task(key_reader())


def stop_keyreader():
    logger.debug("stopping key reader")
    keyreader_stop.set()


# --- Tasks ---
async def keyreader_controller_task():
    global session_lock
    while get_battery_capacity() > min_battery_perc:
        if (get_screen_status() == "enabled" and iface.GetActive() == 0) and session_lock != "idle":
            session_lock = "idle"
        if get_screen_status() == "enabled" and iface.GetActive() == 1:
            start_keyreader()
        elif not keyreader_stop.is_set():
            if get_screen_status() == "enabled" and iface.GetActive() == 0:
                stop_keyreader()
        await asyncio.sleep(0.5)


async def unlock_monitor_task():
    global unlock_request_task
    logger.debug("unlocking monitor")
    while True:
        await unlock_request.wait()

        # While request is valid, keep checking
        while unlock_request.is_set():
            if iface.GetActive() == 0:
                unlock_request.clear()
                break

            if session_lock == "unlocked":
                await unlock()

                unlock_request.clear()

                if unlock_request_task and not unlock_request_task.done():
                    unlock_request_task.cancel()
                break


# --- Main ---
async def main():
    global main_loop
    main_loop = asyncio.get_running_loop()

    await asyncio.gather(scan(), keyreader_controller_task(), unlock_monitor_task())


if __name__ == "__main__":
    asyncio.run(main())
