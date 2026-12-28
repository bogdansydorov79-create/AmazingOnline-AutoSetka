import time
import threading
import winsound
import os
import sys
import random
import cv2
import numpy as np
import mss
import ctypes
from ctypes import wintypes
from pynput.keyboard import Listener, Key

# ============ НАСТРОЙКИ ============
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ERROR_IMG = os.path.join(BASE_DIR, "error.png")
KEYS_DIR = os.path.join(BASE_DIR, "Keys")
LOG_FILE = os.path.join(BASE_DIR, "log.txt")

# Область плашки ошибки (X1, Y1, X2, Y2)
ERROR_REGION = (40, 680, 270, 750)

# Область подсказки с клавишей (X1, Y1, X2, Y2)
KEY_REGION = (880, 770, 1040, 860)

# Время зажатия клавиши подсказки — случайно от 11.02 до 11.60 сек
HOLD_MIN_MS = 11800
HOLD_MAX_MS = 12150

# --- Параметры цепочки E -> Down x3 -> Enter (основной поток) ---
KEY_HOLD_MS = 120
PAUSE_AFTER_KEY_MS = 220
PAUSE_BETWEEN_DOWNS_MS = 220
PAUSE_AFTER_CHAIN_MS = 800

# --- Параметры второго потока (бывший 124) ---
# Раз в 2–3 минуты: E -> Down x2 -> Enter
SECOND_MIN_SLEEP_SEC = 120
SECOND_MAX_SLEEP_SEC = 180
SECOND_KEY_HOLD_MS = 120
SECOND_PAUSE_AFTER_E_MS = 250
SECOND_PAUSE_BETWEEN_DOWNS_MS = 250
SECOND_PAUSE_AFTER_CHAIN_MS = 500

MATCH_THRESHOLD = 0.70
ERROR_THRESHOLD = 0.65
KEY_WAIT_TIMEOUT = 6.0

# ============ WinAPI ============
user32 = ctypes.WinDLL("user32", use_last_error=True)

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_SCANCODE = 0x0008
KEYEVENTF_EXTENDEDKEY = 0x0001


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _INPUTunion(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTunion)]


KEYMAP = {
    "e":      (0x45, 0x12, False),
    "w":      (0x57, 0x11, False),
    "a":      (0x41, 0x1E, False),
    "s":      (0x53, 0x1F, False),
    "d":      (0x44, 0x20, False),
    "c":      (0x43, 0x2E, False),
    "j":      (0x4A, 0x24, False),
    "k":      (0x4B, 0x25, False),
    "l":      (0x4C, 0x26, False),
    "n":      (0x4E, 0x31, False),
    "q":      (0x51, 0x10, False),
    "r":      (0x52, 0x13, False),
    "down":   (0x28, 0x50, True),
    "enter":  (0x0D, 0x1C, False),
    "lctrl":  (0xA2, 0x1D, False),
    "lalt":   (0xA4, 0x38, False),
    "lshift": (0xA0, 0x2A, False),
}


def _send_input(vk, scan, key_up, extended):
    flags = 0
    if key_up:
        flags |= KEYEVENTF_KEYUP
    if extended:
        flags |= KEYEVENTF_EXTENDEDKEY

    inp = INPUT(
        type=INPUT_KEYBOARD,
        u=_INPUTunion(ki=KEYBDINPUT(
            wVk=vk,
            wScan=scan,
            dwFlags=flags,
            time=0,
            dwExtraInfo=None,
        )),
    )
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def _keybd_event(vk, scan, key_up, extended):
    flags = 0
    if key_up:
        flags |= KEYEVENTF_KEYUP
    if extended:
        flags |= KEYEVENTF_EXTENDEDKEY
    user32.keybd_event(vk, scan, flags, 0)


def send_key_down(name):
    vk, scan, ext = KEYMAP[name]
    _send_input(vk, scan, False, ext)
    time.sleep(0.01)
    _keybd_event(vk, scan, False, ext)


def send_key_up(name):
    vk, scan, ext = KEYMAP[name]
    _send_input(vk, scan, True, ext)
    time.sleep(0.01)
    _keybd_event(vk, scan, True, ext)


def press_and_hold_scan(name, hold_ms, pause_ms):
    send_key_down(name)
    time.sleep(hold_ms / 1000.0)
    send_key_up(name)
    time.sleep(pause_ms / 1000.0)


# ============ Синхронизация потоков ============
main_busy = threading.Event()   # установлен, когда основной поток работает
stop_event = threading.Event()  # для корректной остановки

# ============ Вспомогательные ============
script_active = True
log_lock = threading.Lock()
sct = mss.MSS()


def log(msg):
    with log_lock:
        t = time.strftime("%H:%M:%S")
        line = f"[{t}] {msg}"
        print(line)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def beep(freq, dur=100):
    try:
        winsound.Beep(freq, dur)
    except Exception:
        pass


def grab_region(region):
    left, top, right, bottom = region
    monitor = {"left": left, "top": top, "width": right - left, "height": bottom - top}
    img = np.array(sct.grab(monitor))
    return cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)


def load_error_template():
    if not os.path.exists(ERROR_IMG):
        log("ОШИБКА: error.png не найден")
        sys.exit(1)
    return cv2.imread(ERROR_IMG, cv2.IMREAD_COLOR)


def load_key_templates():
    if not os.path.isdir(KEYS_DIR):
        log("ОШИБКА: папка Keys не найдена")
        sys.exit(1)
    templates = {}
    for fname in os.listdir(KEYS_DIR):
        if not fname.lower().endswith(".png"):
            continue
        name = os.path.splitext(fname)[0].lower()
        img = cv2.imread(os.path.join(KEYS_DIR, fname), cv2.IMREAD_COLOR)
        if img is None:
            continue
        templates[name] = img
    log(f"Загружено шаблонов клавиш: {list(templates.keys())}")
    return templates


def white_mask(img):
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    lower = np.array([0, 0, 180])
    upper = np.array([180, 60, 255])
    return cv2.inRange(hsv, lower, upper)


def find_white_text(img):
    return cv2.countNonZero(white_mask(img))


def match_template_by_mask(region_img, template_img):
    region_mask = white_mask(region_img)
    tmpl_mask = white_mask(template_img)

    ys, xs = np.where(tmpl_mask > 0)
    if len(xs) == 0:
        return 0.0, (0, 0)
    x0, x1 = xs.min(), xs.max() + 1
    y0, y1 = ys.min(), ys.max() + 1
    tmpl_crop = tmpl_mask[y0:y1, x0:x1]

    th, tw = tmpl_crop.shape[:2]
    rh, rw = region_mask.shape[:2]
    if th > rh or tw > rw:
        return 0.0, (0, 0)

    tmpl_f = tmpl_crop.astype(np.float32) / 255.0
    region_f = region_mask.astype(np.float32) / 255.0

    res = cv2.matchTemplate(region_f, tmpl_f, cv2.TM_CCOEFF_NORMED)
    _, max_val, _, max_loc = cv2.minMaxLoc(res)
    return max_val, max_loc


def find_error(template):
    region_img = grab_region(ERROR_REGION)
    res = cv2.matchTemplate(region_img, template, cv2.TM_CCOEFF_NORMED)
    _, max_val, _, max_loc = cv2.minMaxLoc(res)
    if max_val >= ERROR_THRESHOLD:
        log(f"Ошибка найдена: max_val={max_val:.3f}")
    return max_val, max_loc


def press_error_sequence():
    main_busy.set()
    try:
        log("НАЙДЕНА ОШИБКА! Жму E -> Down x3 -> Enter")
        beep(1200, 100)

        press_and_hold_scan("e", KEY_HOLD_MS, PAUSE_AFTER_KEY_MS)

        for _ in range(3):
            press_and_hold_scan("down", KEY_HOLD_MS, PAUSE_BETWEEN_DOWNS_MS)

        press_and_hold_scan("enter", KEY_HOLD_MS, PAUSE_AFTER_CHAIN_MS)

        beep(900, 80)
        time.sleep(0.08)
        beep(900, 80)
        log("Цепочка выполнена, жду клавишу...")
    finally:
        main_busy.clear()


def find_key(templates):
    region_img = grab_region(KEY_REGION)
    if find_white_text(region_img) < 50:
        return None, 0.0, (0, 0)

    best_name = None
    best_score = 0.0
    best_loc = (0, 0)

    for name, tmpl in templates.items():
        score, loc = match_template_by_mask(region_img, tmpl)
        if score > best_score:
            best_score = score
            best_name = name
            best_loc = loc

    return best_name, best_score, best_loc


def hold_key_scan(name):
    if name not in KEYMAP:
        log(f"НЕТ КОДА ДЛЯ: {name} — пропускаю")
        return None
    hold_ms = random.randint(HOLD_MIN_MS, HOLD_MAX_MS)
    main_busy.set()
    try:
        send_key_down(name)
        time.sleep(hold_ms / 1000.0)
        send_key_up(name)
    finally:
        main_busy.clear()
    return hold_ms


def on_press(key):
    global script_active
    if key == Key.f8:
        script_active = not script_active
        log("=== АКТИВЕН ===" if script_active else "=== ПАУЗА ===")
        beep(1000 if script_active else 500, 150)


# ============ Второй поток: раз в 2-3 минуты E -> Down x2 -> Enter ============
def second_worker():
    log("Второй поток запущен: раз в 2–3 мин E -> Down x2 -> Enter")
    while not stop_event.is_set():
        sleep_sec = random.randint(SECOND_MIN_SLEEP_SEC, SECOND_MAX_SLEEP_SEC)
        log(f"Второй поток: сплю {sleep_sec} сек")
        # спим, но реагируем на stop_event
        if stop_event.wait(sleep_sec):
            break

        # Ждём, пока основной поток освободится
        while main_busy.is_set() and not stop_event.is_set():
            time.sleep(0.2)
        if stop_event.is_set():
            break

        main_busy.set()
        try:
            log("Второй поток: делаю E -> Down x2 -> Enter")
            beep(1000, 100)

            press_and_hold_scan("e", SECOND_KEY_HOLD_MS, SECOND_PAUSE_AFTER_E_MS)
            press_and_hold_scan("down", SECOND_KEY_HOLD_MS, SECOND_PAUSE_BETWEEN_DOWNS_MS)
            press_and_hold_scan("down", SECOND_KEY_HOLD_MS, SECOND_PAUSE_BETWEEN_DOWNS_MS)
            press_and_hold_scan("enter", SECOND_KEY_HOLD_MS, SECOND_PAUSE_AFTER_CHAIN_MS)

            beep(700, 100)
            log("Второй поток: цепочка выполнена")
        finally:
            main_busy.clear()


# ============ Основной цикл ============
def main():
    log("Скрипт запущен и АКТИВЕН сразу. F8 — пауза/продолжить.")
    log(f"Зажатие клавиши: случайно от {HOLD_MIN_MS} до {HOLD_MAX_MS} мс")
    error_tmpl = load_error_template()
    key_templates = load_key_templates()

    listener = Listener(on_press=on_press)
    listener.daemon = True
    listener.start()

    # Запускаем второй поток
    t2 = threading.Thread(target=second_worker, daemon=True)
    t2.start()

    waiting_for_key = False
    wait_start = 0
    cooldown_until = 0

    while True:
        if not script_active:
            time.sleep(0.1)
            continue

        now = time.time()
        if now < cooldown_until:
            time.sleep(0.05)
            continue

        # Если второй поток занят — не мешаем ему
        if main_busy.is_set():
            time.sleep(0.05)
            continue

        if not waiting_for_key:
            score, loc = find_error(error_tmpl)
            if score >= ERROR_THRESHOLD:
                press_error_sequence()
                waiting_for_key = True
                wait_start = time.time()
        else:
            name, score, loc = find_key(key_templates)
            if name and score >= MATCH_THRESHOLD:
                log(f"НАЙДЕНА КЛАВИША: {name} (score={score:.3f}) в {loc}")
                beep(700, 120)

                planned_ms = hold_key_scan(name)

                log(f"Зажал {name} на {planned_ms} мс")
                beep(400, 120)

                waiting_for_key = False
                cooldown_until = time.time() + 0.8
            else:
                if time.time() - wait_start > KEY_WAIT_TIMEOUT:
                    log("Таймаут: клавиша не появилась, возвращаюсь к поиску ошибки")
                    waiting_for_key = False

        time.sleep(0.05)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        stop_event.set()
        log("Остановлено пользователем")