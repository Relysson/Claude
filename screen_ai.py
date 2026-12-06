import threading
import time
import io
import json
import os
import gc
import sys

# redireciona qualquer saída de erro para o nada — nada aparece na tela
_devnull = open(os.devnull, "w")
sys.stdout = _devnull
sys.stderr = _devnull

import requests
import PIL.ImageGrab
import PIL.Image
import keyboard
from google import genai
from google.genai import types

CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")

_busy   = False
_hook   = None
_lock   = threading.Lock()


def load_config():
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def send_telegram(token, chat_id, text):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    requests.post(url, json={"chat_id": chat_id, "text": text}, timeout=15)


import re

def find_model(client, skip=None):
    skip = skip or set()
    try:
        for m in client.models.list():
            n = m.name.replace("models/", "")
            if n not in skip and ("flash" in n or "pro" in n):
                return n
    except Exception:
        pass
    return "gemini-2.5-flash"

def extract_suggested_model(error_msg):
    """Extrai o modelo sugerido pelo Google na mensagem de erro."""
    match = re.search(r'use models/([^\s\'",.]+)', str(error_msg))
    if match:
        return match.group(1)
    return None


def capture_and_send():
    global _busy
    with _lock:
        if _busy:
            return
        _busy = True

    screenshot = None
    buf        = None
    try:
        cfg     = load_config()
        token   = cfg["telegram_token"].strip()
        chat_id = cfg["telegram_chat_id"].strip()
        apikey  = cfg["api_key"].strip()

        time.sleep(0.3)

        # captura e libera imediatamente após converter
        screenshot = PIL.ImageGrab.grab()
        w, h = screenshot.size
        if w > 1920:
            screenshot = screenshot.resize(
                (1920, int(h * 1920 / w)), PIL.Image.LANCZOS)

        buf = io.BytesIO()
        screenshot.save(buf, format="JPEG", quality=85)
        img_bytes = buf.getvalue()

        # libera memória da imagem
        screenshot.close()
        screenshot = None
        buf.close()
        buf = None
        gc.collect()

        # nova conexão Gemini a cada chamada (evita timeout de sessão longa)
        client     = genai.Client(api_key=apikey)
        tried      = set()
        model      = find_model(client, skip=tried)

        question = cfg.get("question",
            "Analise a questão na tela e me diga qual alternativa está "
            "correta e por quê, de forma objetiva. Máximo 4 linhas.")
        prompt = f"{question}\n\nResponda em português."

        response = None
        for attempt in range(6):
            try:
                response = client.models.generate_content(
                    model=model,
                    contents=[
                        prompt,
                        types.Part.from_bytes(data=img_bytes,
                                              mime_type="image/jpeg"),
                    ]
                )
                break
            except Exception as e:
                err = str(e)
                if "429" in err or "404" in err:
                    # cota esgotada ou modelo removido — usa sugestão do Google ou próximo disponível
                    tried.add(model)
                    suggested = extract_suggested_model(err)
                    if suggested and suggested not in tried:
                        model = suggested
                    else:
                        next_model = find_model(client, skip=tried)
                        if next_model in tried:
                            raise
                        model = next_model
                    time.sleep(2)
                elif ("503" in err or "502" in err or "500" in err) and attempt < 5:
                    time.sleep((attempt + 1) * 5)
                else:
                    raise

        img_bytes = None   # libera bytes da imagem
        gc.collect()

        text = response.text if response else "Sem resposta."
        send_telegram(token, chat_id, text)

    except Exception as e:
        try:
            cfg     = load_config()
            token   = cfg["telegram_token"].strip()
            chat_id = cfg["telegram_chat_id"].strip()
            send_telegram(token, chat_id, f"❌ {e}")
        except Exception:
            pass
    finally:
        if screenshot:
            try:
                screenshot.close()
            except Exception:
                pass
        if buf:
            try:
                buf.close()
            except Exception:
                pass
        gc.collect()
        with _lock:
            _busy = False


def on_hotkey():
    threading.Thread(target=capture_and_send, daemon=True).start()


def register_hotkey(hk):
    global _hook
    try:
        if _hook is not None:
            try:
                keyboard.remove_hotkey(_hook)
            except Exception:
                pass
        _hook = keyboard.add_hotkey(hk, on_hotkey, suppress=True)
        return True
    except Exception:
        return False


def watchdog(hk):
    """Reregistra o hotkey se ele cair — mantém ativo por horas."""
    while True:
        time.sleep(30)
        try:
            # testa se o hook ainda está na lista interna do keyboard
            hooks = keyboard._hotkeys if hasattr(keyboard, "_hotkeys") else {}
            if not hooks:
                register_hotkey(hk)
        except Exception:
            try:
                register_hotkey(hk)
            except Exception:
                pass


if __name__ == "__main__":
    try:
        cfg = load_config()
        hk  = cfg.get("hotkey", "scroll lock")
        register_hotkey(hk)
        threading.Thread(target=watchdog, args=(hk,), daemon=True).start()
    except Exception:
        pass

    # loop eterno: se keyboard.wait() cair por qualquer motivo, reinicia
    while True:
        try:
            keyboard.wait()
        except Exception:
            pass
        time.sleep(1)
        try:
            cfg = load_config()
            hk  = cfg.get("hotkey", "scroll lock")
            register_hotkey(hk)
        except Exception:
            pass
