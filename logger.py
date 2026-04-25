import os
import sys
from datetime import datetime
from colorama import init, Fore, Style

init(autoreset=True)

LOG_DIR = os.path.join(os.path.dirname(__file__), "logs")
os.makedirs(LOG_DIR, exist_ok=True)


def _log_file():
    return os.path.join(LOG_DIR, datetime.now().strftime("%Y-%m-%d") + ".log")


def _timestamp():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def _write(level: str, message: str, color: str):
    line = f"{_timestamp()} [{level}] {message}"
    print(f"{color}{line}{Style.RESET_ALL}", flush=True)
    try:
        with open(_log_file(), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def info(message: str):
    _write("INFO   ", message, Fore.WHITE)


def watch(message: str):
    _write("WATCH  ", message, Fore.CYAN)


def ai(message: str):
    _write("AI     ", message, Fore.YELLOW)


def trade(message: str):
    _write("TRADE  ", message, Fore.GREEN + Style.BRIGHT)


def paper(message: str):
    _write("PAPER  ", message, Fore.BLUE)


def skip(message: str):
    _write("SKIP   ", message, Fore.WHITE + Style.DIM)


def risk(message: str):
    _write("RISK   ", message, Fore.RED)


def improve(message: str):
    _write("IMPROVE", message, Fore.MAGENTA)


def error(message: str):
    _write("ERROR  ", message, Fore.RED + Style.BRIGHT)
