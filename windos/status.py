#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bot-status-win.py — Bot Telegram + fastfetch + IIS (Windows Server 2012 R2)

Uso:
  python bot-status-win.py           # envia fastfetch uma vez (Task Scheduler / cron)
  python bot-status-win.py --iis     # envia status IIS uma vez
  python bot-status-win.py --bot     # modo bot interativo

Comandos no Telegram:
  "oi"                  → menu
  "oi, tudo bem?"       → fastfetch direto
  "1" / "status"        → fastfetch
  "2" / "sites" / "iis" → status dos sites IIS
"""

import argparse
import configparser
import html
import os
import re
import shutil
import subprocess
import time
import warnings

import requests

# silencia aviso de SSL self-signed (usamos verify=False nos sites internos)
try:
    requests.packages.urllib3.disable_warnings()
except Exception:
    pass

# ---------------------------------------------------------------- constantes
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")

MENU_TEXTO = (
    "👋 Olá! Escolha uma opção:\n\n"
    "1️⃣ <b>Status do servidor</b> (fastfetch) — envie <b>1</b>\n"
    "2️⃣ <b>Sites IIS</b> (online/offline) — envie <b>2</b>\n\n"
    "💡 Dica: envie <b>oi, tudo bem?</b> para receber o status direto."
)

SAUDACAO_MENU = {
    "oi", "ola", "olá", "eae", "eai", "hey", "start", "menu",
    "bom dia", "boa tarde", "boa noite", "ajuda", "help",
    "/start", "/menu",
}

SAUDACAO_STATUS = {
    "oi tudo bem", "oi tudo bom", "oi td bem", "oi td bom",
    "oi como vai", "oi tudo bem com voce", "oi tudo bem voce",
    "e ai tudo bem", "eae tudo bem", "eai tudo bem",
}

OPCOES_STATUS = {
    "1", "status", "status do servidor", "status servidor",
    "servidor", "relatorio", "relatório", "fastfetch", "info", "sistema",
}

OPCOES_IIS = {
    "2", "sites", "site", "iis", "sites iis", "site iis",
    "websites", "web", "sites online", "status sites",
}

TG_MAX = 4000


# ---------------------------------------------------------------- helpers
def _normalizar(texto: str) -> str:
    t = re.sub(r"[^\w\s]", "", texto.lower(), flags=re.UNICODE)
    return re.sub(r"\s+", " ", t).strip()


def _decodificar(data: bytes) -> str:
    for enc in ("utf-8", "cp1252", "cp850"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


# ---------------------------------------------------------------- fastfetch
def rodar_fastfetch(caminho: str, extra_args: str) -> str:
    cmd = [caminho]
    if extra_args:
        cmd.extend(extra_args.split())

    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=25)
    except FileNotFoundError:
        return "❌ fastfetch.exe não encontrado. Ajuste 'path' no config.ini."
    except subprocess.TimeoutExpired:
        return "❌ fastfetch demorou mais de 25s."
    except Exception as e:
        return f"❌ Erro ao executar fastfetch: {e}"

    saida = ANSI_RE.sub("", _decodificar(proc.stdout))
    linhas = [l.rstrip() for l in saida.splitlines()]
    while linhas and not linhas[0].strip():
        linhas.pop(0)
    while linhas and not linhas[-1].strip():
        linhas.pop()
    return "\n".join(linhas) or "⚠️ fastfetch não retornou dados."


def gerar_relatorio_fastfetch(caminho: str, extra_args: str) -> str:
    saida = rodar_fastfetch(caminho, extra_args)
    if saida.startswith("❌") or saida.startswith("⚠️"):
        return saida
    texto = f"🖥️ <b>Relatório do Servidor</b>\n<pre>{html.escape(saida)}</pre>"
    if len(texto) > TG_MAX:
        texto = texto[:TG_MAX - 20] + "\n… (truncado)</pre>"
    return texto


# ---------------------------------------------------------------- IIS
def _appcmd_path() -> str:
    p = shutil.which("appcmd")
    if p:
        return p
    for c in (
        r"C:\Windows\System32\inetsrv\appcmd.exe",
        r"C:\Windows\Sysnative\inetsrv\appcmd.exe",
    ):
        if os.path.exists(c):
            return c
    return "appcmd"  # fallback (vai falhar se IIS não instalado)


_APPCMD_LINE = re.compile(
    r'SITE\s+"([^"]+)"\s+\(id:(\d+),bindings:(.*?),state:(\w+)\)'
)


def listar_sites_iis() -> list[dict]:
    """Retorna [{nome, id, state, bindings: [{proto, porta, host}]}]."""
    try:
        proc = subprocess.run(
            [_appcmd_path(), "list", "sites"],
            capture_output=True, timeout=10,
        )
    except FileNotFoundError:
        return [{"erro": "appcmd.exe não encontrado (IIS instalado?)"}]
    except Exception as e:
        return [{"erro": str(e)}]

    saida = _decodificar(proc.stdout)
    if not saida.strip():
        # pode ter dado erro em stderr
        err = _decodificar(proc.stderr).strip()
        return [{"erro": err or "sem saída do appcmd"}]

    sites = []
    for linha in saida.splitlines():
        m = _APPCMD_LINE.search(linha)
        if not m:
            continue
        nome, sid, raw_bind, state = m.groups()

        bindings = []
        for b in raw_bind.split(","):
            b = b.strip()
            # formato: protocolo/ip:porta:hostheader
            if "/" not in b:
                continue
            proto, resto = b.split("/", 1)
            partes = resto.split(":", 2)
            if len(partes) < 2:
                continue
            ip   = partes[0]
            porta = partes[1]
            host  = partes[2] if len(partes) > 2 else ""
            bindings.append({
                "protocolo": proto.lower(),
                "ip": ip,
                "porta": porta,
                "host": host,
            })

        sites.append({
            "nome": nome,
            "id": int(sid),
            "state": state,
            "bindings": bindings,
        })
    return sites


def testar_binding(binding: dict) -> tuple[bool, str]:
    proto = binding["protocolo"]
    if proto not in ("http", "https"):
        return False, f"protocolo {proto} não suportado"

    url = f"{proto}://127.0.0.1:{binding['porta']}/"
    headers = {}
    if binding["host"]:
        headers["Host"] = binding["host"]

    try:
        r = requests.get(
            url, headers=headers, timeout=5,
            verify=False, allow_redirects=False,
        )
        return True, f"HTTP {r.status_code}"
    except requests.exceptions.Timeout:
        return False, "timeout"
    except requests.exceptions.SSLError:
        return False, "erro SSL"
    except requests.exceptions.ConnectionError:
        return False, "sem conexão"
    except Exception as e:
        return False, type(e).__name__


def gerar_relatorio_iis() -> str:
    sites = listar_sites_iis()
    if not sites:
        return "⚠️ Nenhum site IIS encontrado."
    if len(sites) == 1 and "erro" in sites[0]:
        return f"❌ Erro ao consultar IIS: {html.escape(sites[0]['erro'])}"

    linhas = []
    for s in sites:
        nome = s["nome"]  # sem <b> — dentro de <pre> não funciona
        if s["state"] == "Started":
            linhas.append(f"🟢 {nome} (Started)")
        else:
            linhas.append(f"🔴 {nome} ({s['state']})")
            linhas.append("   ⏸️  parado no IIS — não testado")
            linhas.append("")
            continue

        if not s["bindings"]:
            linhas.append("   ⚠️  sem bindings configurados")
            linhas.append("")
            continue

        for b in s["bindings"]:
            ok, msg = testar_binding(b)
            icone = "✅" if ok else "❌"
            host_disp = b["host"] or "*"
            label = f'{b["protocolo"]}://{host_disp}:{b["porta"]}'
            linhas.append(f"   {icone} {label} → {msg}")
        linhas.append("")  # linha em branco entre sites (facilita leitura)

    corpo = "\n".join(linhas).rstrip()
    titulo = f"🌐 <b>Relatório de Sites IIS</b> — {len(sites)} site(s)"
    corpo_esc = html.escape(corpo)
    resultado = f"{titulo}\n<pre>{corpo_esc}</pre>"

    if len(resultado) > TG_MAX:
        limite = TG_MAX - len(titulo) - len("<pre></pre>") - 30
        if limite < 100:
            limite = 100
        corpo_esc = corpo_esc[:limite] + "\n… (truncado)"
        resultado = f"{titulo}\n<pre>{corpo_esc}</pre>"

    return resultado

# ---------------------------------------------------------------- telegram
def carregar_config():
    cfg = configparser.ConfigParser()
    if not cfg.read("config.ini", encoding="utf-8"):
        raise RuntimeError("config.ini não encontrado")
    token   = cfg["Telegram"]["token"].strip()
    chat_id = str(cfg["Telegram"]["chat_id"]).strip()
    ff_path = cfg.get("Fastfetch", "path",       fallback="fastfetch.exe").strip()
    ff_args = cfg.get("Fastfetch", "extra_args", fallback="--logo none").strip()
    return token, chat_id, ff_path, ff_args


def enviar_mensagem(texto: str, token: str, chat_id: str, parse_mode: str = "HTML") -> bool:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": texto,
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    try:
        r = requests.post(url, data=payload, timeout=15)
        if r.status_code != 200:
            print(f"❌ API Telegram: {r.text}", flush=True)
        r.raise_for_status()
        return True
    except requests.exceptions.RequestException as e:
        print(f"❌ Falha ao enviar: {e}", flush=True)
        return False


def get_updates(token: str, offset=None, timeout: int = 25):
    url = f"https://api.telegram.org/bot{token}/getUpdates"
    payload = {"timeout": timeout, "allowed_updates": ["message"]}
    if offset is not None:
        payload["offset"] = offset
    try:
        r = requests.post(url, json=payload, timeout=timeout + 10)
        r.raise_for_status()
        return r.json().get("result", [])
    except requests.exceptions.RequestException as e:
        print(f"❌ getUpdates: {e}", flush=True)
        return []


# ---------------------------------------------------------------- interpretação
def processar_mensagem(texto: str):
    """
    Retorna (resposta_pronta, acao).
    acao: None → usa resposta_pronta; "status" → fastfetch; "iis" → sites IIS
    """
    t      = texto.strip().lower()
    t_norm = _normalizar(texto)

    if t_norm in SAUDACAO_STATUS:
        return None, "status"
    if t_norm in SAUDACAO_MENU or t in SAUDACAO_MENU:
        return MENU_TEXTO, None
    if t in OPCOES_STATUS or t_norm in OPCOES_STATUS:
        return None, "status"
    if t in OPCOES_IIS or t_norm in OPCOES_IIS:
        return None, "iis"

    return (
        "🤔 Não entendi.\n\n"
        "Envie <b>oi</b> para o menu, <b>1</b> para o status do servidor "
        "ou <b>2</b> para os sites IIS.",
        None,
    )


# ---------------------------------------------------------------- modo bot
def loop_bot(token, chat_id_padrao, ff_path, ff_args) -> None:
    try:
        pendentes = get_updates(token, offset=-1, timeout=0)
        offset = (pendentes[-1]["update_id"] + 1) if pendentes else None
    except Exception:
        offset = None

    print("🤖 Bot iniciado. Envie 'oi' no Telegram. Ctrl+C encerra.\n", flush=True)

    while True:
        try:
            updates = get_updates(token, offset=offset, timeout=25)
        except KeyboardInterrupt:
            print("\n👋 Encerrando bot.", flush=True)
            return
        except Exception as e:
            print(f"❌ Erro no loop: {e}", flush=True)
            time.sleep(3)
            continue

        for upd in updates:
            offset = upd["update_id"] + 1
            msg = upd.get("message") or upd.get("edited_message")
            if not msg:
                continue

            chat_id = str(msg["chat"]["id"])
            texto   = msg.get("text", "") or ""
            nome    = msg.get("from", {}).get("first_name", "?")
            print(f"📩 [{nome} | chat {chat_id}] {texto!r}", flush=True)

            # Restringir ao chat do config.ini (descomente se quiser):
            # if chat_id != chat_id_padrao:
            #     continue

            resposta, acao = processar_mensagem(texto)
            if acao == "status":
                resposta = gerar_relatorio_fastfetch(ff_path, ff_args)
            elif acao == "iis":
                try:
                    resposta = gerar_relatorio_iis()
                except Exception as e:
                    resposta = f"❌ Erro ao consultar IIS: {html.escape(str(e))}"

            if resposta:
                enviar_mensagem(resposta, token, chat_id)


# ---------------------------------------------------------------- main
def main() -> None:
    parser = argparse.ArgumentParser(description="Bot Telegram + fastfetch + IIS")
    parser.add_argument("--bot", action="store_true", help="modo bot")
    parser.add_argument("--iis", action="store_true", help="envia só o status dos sites IIS")
    args = parser.parse_args()

    try:
        token, chat_id, ff_path, ff_args = carregar_config()
    except Exception as e:
        print(f"❌ Erro ao carregar config.ini: {e}", flush=True)
        return

    if args.bot:
        loop_bot(token, chat_id, ff_path, ff_args)
        return

    if args.iis:
        rel = gerar_relatorio_iis()
    else:
        rel = gerar_relatorio_fastfetch(ff_path, ff_args)

    print(rel, flush=True)
    enviar_mensagem(rel, token, chat_id)


if __name__ == "__main__":
    main()