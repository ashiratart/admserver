#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bot-status-win.py — Bot Telegram para Windows Server 2012 R2
(fastfetch, IIS, recursos, serviços, eventos, certificados, alertas e ações)

Requisitos: Python 3.9+ | pip install requests psutil | executar como Administrador

Uso:
  python bot-status-win.py           # envia fastfetch uma vez (Task Scheduler)
  python bot-status-win.py --iis     # envia status IIS uma vez
  python bot-status-win.py --bot     # modo bot interativo + alertas proativos

Segurança:
  Só responde a usuários (ID numérico do Telegram) listados em
  [Telegram] usr_validos no config.ini. Os demais são ignorados (e logados).
  Ações que alteram o servidor pedem confirmação "SIM" (expira em 60 s).
"""

import argparse
import configparser
import html
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Optional

import psutil
import requests
import builtins

_print_original = builtins.print


def _print_seguro(*args, **kwargs):
    try:
        _print_original(*args, **kwargs)
    except Exception:
        try:
            txt = " ".join(str(a) for a in args)
            _print_original(txt.encode("ascii", "replace").decode("ascii"), flush=True)
        except Exception:
            pass


builtins.print = _print_seguro

try:
    requests.packages.urllib3.disable_warnings()  # sites internos com SSL self-signed
except Exception:
    pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.ini")  # não depende do diretório atual

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")
TG_MAX = 4000
CONFIRM_TTL = 60  # segundos para responder SIM

MENU_TEXTO = (
    "👋 Olá! Escolha uma opção:\n\n"
    "1️⃣ <b>Status do servidor</b> (fastfetch)\n"
    "2️⃣ <b>Sites IIS</b> (online/offline)\n"
    "3️⃣ <b>Recursos</b> (CPU, RAM, discos, uptime)\n"
    "4️⃣ <b>Serviços</b> (críticos e automáticos parados)\n"
    "5️⃣ <b>Erros recentes</b> do Windows (/erros 12 = últimas 12h)\n"
    "6️⃣ <b>Certificados SSL</b>\n"
    "7️⃣ <b>Falhas de login</b> (evento 4625, /logins 6 = últimas 6h)\n\n"
    "🛠️ <b>Ações</b> (pedem confirmação):\n"
    "/pools — lista app pools\n"
    "/reciclar NomeDoPool\n"
    "/site_iniciar NomeDoSite\n"
    "/site_parar NomeDoSite\n"
    "/reiniciar NomeDoServico\n\n"
    "💡 Envie <b>oi, tudo bem?</b> para receber o status direto."
)

SAUDACAO_MENU = {
    "oi", "ola", "olá", "eae", "eai", "hey", "start", "menu",
    "bom dia", "boa tarde", "boa noite", "ajuda", "help",
}

SAUDACAO_STATUS = {
    "oi tudo bem", "oi tudo bom", "oi td bem", "oi td bom",
    "oi como vai", "oi tudo bem com voce", "oi tudo bem voce",
    "e ai tudo bem", "eae tudo bem", "eai tudo bem",
}

# nome da ação -> apelidos aceitos (texto normalizado ou comando sem a barra)
OPCOES = {
    "status": {"1", "status", "status do servidor", "status servidor", "servidor",
               "relatorio", "relatório", "fastfetch", "info", "sistema"},
    "iis": {"2", "sites", "site", "iis", "sites iis", "site iis",
            "websites", "web", "sites online", "status sites"},
    "recursos": {"3", "recursos", "cpu", "ram", "disco", "memoria", "memória", "uptime"},
    "servicos": {"4", "servicos", "serviços", "servico", "serviço"},
    "erros": {"5", "erros", "eventos", "logs"},
    "certs": {"6", "certs", "certificados", "certificado", "ssl"},
    "logins": {"7", "logins", "login", "rdp", "falhas"},
    "pools": {"pools", "apppools"},
}

# confirmações pendentes: {user_id: {...}}
PENDENTES: dict = {}


# ------------------------------------------------------------------ helpers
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


def _lista_ids(valor: str) -> list:
    """"'111','222', 333" -> ['111', '222', '333']"""
    return re.findall(r"[^\s,;'\"]+", valor)


def _lista_texto(valor: str) -> list:
    """"'W3SVC', 'Meu Servico'" -> ['W3SVC', 'Meu Servico'] (aceita espaços)"""
    itens = [i.strip().strip("'\"").strip() for i in valor.split(",")]
    return [i for i in itens if i]


def _resolver_nome(nome: str, opcoes: list) -> Optional[str]:
    for o in opcoes:
        if o.lower() == nome.strip().lower():
            return o
    return None


def montar_pre(titulo: str, corpo: str) -> str:
    """Monta 'titulo + <pre>corpo</pre>' sem estourar o limite e sem quebrar a tag."""
    limite = TG_MAX - len(titulo) - 30
    while True:
        c = corpo if len(corpo) <= limite else corpo[:limite] + "\n… (truncado)"
        texto = f"{titulo}\n<pre>{html.escape(c)}</pre>"
        if len(texto) <= TG_MAX or limite <= 100:
            return texto
        limite = int(limite * 0.8)


def rodar_ps(script: str, timeout: int = 30) -> tuple:
    """Executa PowerShell (4.0 do 2012 R2). Retorna (stdout, stderr) em UTF-8."""
    prefixo = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive",
             "-ExecutionPolicy", "Bypass", "-Command", prefixo + script],
            capture_output=True, timeout=timeout,
        )
    except FileNotFoundError:
        return "", "powershell não encontrado"
    except subprocess.TimeoutExpired:
        return "", f"PowerShell excedeu {timeout}s"
    except Exception as e:
        return "", str(e)
    return (proc.stdout.decode("utf-8", errors="replace").strip(),
            proc.stderr.decode("utf-8", errors="replace").strip())


def _fmt_duracao(segundos: float) -> str:
    s = int(segundos)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, _ = divmod(s, 60)
    return f"{d}d {h}h {m}min"


def _gb(b: float) -> str:
    return f"{b / 1024 ** 3:.1f}"


# ------------------------------------------------------------------ config
def carregar_config() -> dict:
    cp = configparser.ConfigParser(interpolation=None)
    if not cp.read(CONFIG_PATH, encoding="utf-8"):
        raise RuntimeError(f"config.ini não encontrado em {CONFIG_PATH}")

    def g(sec, key, fb=""):
        return cp.get(sec, key, fallback=fb).strip()

    return {
        "token": cp["Telegram"]["token"].strip(),
        "chat_id": str(cp["Telegram"]["chat_id"]).strip(),
        "usuarios": set(_lista_ids(g("Telegram", "usr_validos"))),
        "ff_path": g("Fastfetch", "path", "fastfetch.exe"),
        "ff_args": g("Fastfetch", "extra_args", "--logo none"),
        "mon_ativo": cp.getboolean("Monitor", "ativo", fallback=True),
        "mon_intervalo": cp.getint("Monitor", "intervalo", fallback=60),
        "mon_confirmacoes": max(1, cp.getint("Monitor", "confirmacoes", fallback=2)),
        "lim_cpu": cp.getfloat("Monitor", "cpu", fallback=90),
        "lim_ram": cp.getfloat("Monitor", "ram", fallback=90),
        "lim_disco": cp.getfloat("Monitor", "disco", fallback=90),
        "servicos_criticos": _lista_texto(g("Monitor", "servicos_criticos")),
        "cert_dias": cp.getint("Monitor", "cert_dias", fallback=30),
        "servicos_permitidos": _lista_texto(g("Acoes", "servicos_permitidos")),
    }


# ------------------------------------------------------------------ fastfetch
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
    return montar_pre("🖥️ <b>Relatório do Servidor</b>", saida)


# ------------------------------------------------------------------ IIS
def _appcmd_path() -> str:
    p = shutil.which("appcmd")
    if p:
        return p
    for c in (r"C:\Windows\System32\inetsrv\appcmd.exe",
              r"C:\Windows\Sysnative\inetsrv\appcmd.exe"):
        if os.path.exists(c):
            return c
    return "appcmd"


_APPCMD_LINE = re.compile(r'SITE\s+"([^"]+)"\s+\(id:(\d+),bindings:(.*?),state:(\w+)\)')


def listar_sites_iis() -> list:
    """Retorna [{nome, id, state, bindings: [{protocolo, ip, porta, host}]}]."""
    try:
        proc = subprocess.run([_appcmd_path(), "list", "sites"],
                              capture_output=True, timeout=10)
    except FileNotFoundError:
        return [{"erro": "appcmd.exe não encontrado (IIS instalado?)"}]
    except Exception as e:
        return [{"erro": str(e)}]

    saida = _decodificar(proc.stdout)
    if not saida.strip():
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
            if "/" not in b:
                continue
            proto, resto = b.split("/", 1)
            partes = resto.split(":", 2)
            if len(partes) < 2:
                continue
            bindings.append({
                "protocolo": proto.lower(),
                "ip": partes[0],
                "porta": partes[1],
                "host": partes[2] if len(partes) > 2 else "",
            })
        sites.append({"nome": nome, "id": int(sid), "state": state, "bindings": bindings})
    return sites


def testar_binding(binding: dict) -> tuple:
    proto = binding["protocolo"]
    if proto not in ("http", "https"):
        return False, f"protocolo {proto} não suportado"
    url = f"{proto}://127.0.0.1:{binding['porta']}/"
    headers = {"Host": binding["host"]} if binding["host"] else {}
    try:
        r = requests.get(url, headers=headers, timeout=5, verify=False, allow_redirects=False)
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
        if s["state"] == "Started":
            linhas.append(f"🟢 {s['nome']} (Started)")
        else:
            linhas += [f"🔴 {s['nome']} ({s['state']})", "   ⏸️  parado no IIS — não testado", ""]
            continue
        if not s["bindings"]:
            linhas += ["   ⚠️  sem bindings configurados", ""]
            continue
        for b in s["bindings"]:
            ok, msg = testar_binding(b)
            label = f'{b["protocolo"]}://{b["host"] or "*"}:{b["porta"]}'
            linhas.append(f"   {'✅' if ok else '❌'} {label} → {msg}")
        linhas.append("")

    return montar_pre(f"🌐 <b>Relatório de Sites IIS</b> — {len(sites)} site(s)",
                      "\n".join(linhas).rstrip())


def listar_apppools() -> list:
    try:
        proc = subprocess.run([_appcmd_path(), "list", "apppools", "/text:name"],
                              capture_output=True, timeout=10)
    except Exception:
        return []
    return [l.strip() for l in _decodificar(proc.stdout).splitlines() if l.strip()]


def _appcmd_exec(args: list, timeout: int = 30) -> str:
    try:
        proc = subprocess.run([_appcmd_path()] + args, capture_output=True, timeout=timeout)
    except Exception as e:
        return f"❌ {html.escape(str(e))}"
    saida = _decodificar(proc.stdout).strip() or _decodificar(proc.stderr).strip()
    return html.escape(saida or "(sem saída)")


def reciclar_apppool(nome_real: str) -> str:
    return "♻️ " + _appcmd_exec(["recycle", "apppool", nome_real])


def iniciar_site(nome_real: str) -> str:
    return "▶️ " + _appcmd_exec(["start", "site", nome_real])


def parar_site(nome_real: str) -> str:
    return "⏹️ " + _appcmd_exec(["stop", "site", nome_real])


# ------------------------------------------------------------------ recursos
def coletar_discos() -> list:
    """[(ponto_montagem, percentual, total_b, usado_b)]"""
    discos = []
    for part in psutil.disk_partitions(all=False):
        if "cdrom" in part.opts or not part.fstype:
            continue
        try:
            u = psutil.disk_usage(part.mountpoint)
        except OSError:
            continue
        discos.append((part.mountpoint, u.percent, u.total, u.used))
    return discos


def gerar_relatorio_recursos() -> str:
    cpu = psutil.cpu_percent(interval=1)
    vm = psutil.virtual_memory()
    linhas = [
        f"CPU : {cpu:5.1f}%",
        f"RAM : {vm.percent:5.1f}%  ({_gb(vm.used)} / {_gb(vm.total)} GB)",
        "",
    ]
    for mp, pct, total, usado in coletar_discos():
        linhas.append(f"Disco {mp:<4}: {pct:5.1f}%  ({_gb(usado)} / {_gb(total)} GB)")
    linhas += ["", f"Uptime: {_fmt_duracao(time.time() - psutil.boot_time())}",
               f"Último boot: {time.strftime('%d/%m/%Y %H:%M', time.localtime(psutil.boot_time()))}"]
    return montar_pre("📊 <b>Recursos do Servidor</b>", "\n".join(linhas))


# ------------------------------------------------------------------ serviços
def nomes_servicos() -> list:
    nomes = []
    for s in psutil.win_service_iter():
        try:
            nomes.append(s.name())
        except Exception:
            continue
    return nomes


def gerar_relatorio_servicos(cfg: dict) -> str:
    linhas = []
    criticos = cfg["servicos_criticos"]
    if criticos:
        linhas.append("— Críticos —")
        for nome in criticos:
            try:
                st = psutil.win_service_get(nome).status()
                linhas.append(f"{'🟢' if st == 'running' else '🔴'} {nome} ({st})")
            except Exception:
                linhas.append(f"⚠️ {nome} (não encontrado)")
        linhas.append("")

    parados = []
    for s in psutil.win_service_iter():
        try:
            if s.start_type() == "automatic" and s.status() != "running" and s.name() not in criticos:
                parados.append(f"🔴 {s.name()} — {s.display_name()}")
        except Exception:
            continue
    linhas.append(f"— Automáticos parados: {len(parados)} —")
    linhas += parados[:25]
    if len(parados) > 25:
        linhas.append(f"… +{len(parados) - 25}")
    linhas += ["", "ℹ️ Alguns serviços 'automáticos' param sozinhos de propósito",
               "(início atrasado/por gatilho). Use servicos_criticos no ini."]
    return montar_pre("🛎️ <b>Serviços do Windows</b>", "\n".join(linhas))


def reiniciar_servico(nome_real: str) -> str:
    seguro = nome_real.replace("'", "''")
    out, err = rodar_ps(f"Restart-Service -Name '{seguro}' -Force -ErrorAction Stop", timeout=90)
    if err:
        return f"❌ Falha ao reiniciar: {html.escape(err[:500])}"
    try:
        st = psutil.win_service_get(nome_real).status()
    except Exception:
        st = "desconhecido"
    return f"🔄 Serviço {html.escape(nome_real)} reiniciado (status: {st})."


# ------------------------------------------------------------------ eventos
def gerar_relatorio_erros(arg: str) -> str:
    horas = _int_arg(arg, 24, 1, 168)
    ps = (
        "$ErrorActionPreference='SilentlyContinue'; "
        "Get-WinEvent -FilterHashtable @{LogName='Application','System';Level=1,2;"
        "StartTime=(Get-Date).AddHours(-__H__)} -MaxEvents 10 | ForEach-Object { "
        "'{0:dd/MM HH:mm} [{1}] {2}' -f $_.TimeCreated,$_.ProviderName,"
        "(($_.Message -split [char]10)[0]).Trim() }"
    ).replace("__H__", str(horas))
    out, err = rodar_ps(ps, timeout=40)
    if not out:
        return f"📋 <b>Erros (últimas {horas}h)</b>\nNenhum erro no período 🎉" if not err \
            else f"❌ {html.escape(err[:400])}"
    return montar_pre(f"📋 <b>Erros recentes (últimas {horas}h)</b>", out)


def gerar_relatorio_logins(arg: str) -> str:
    horas = _int_arg(arg, 24, 1, 168)
    ps = (
        "$ErrorActionPreference='SilentlyContinue'; "
        "$ev=@(Get-WinEvent -FilterHashtable @{LogName='Security';Id=4625;"
        "StartTime=(Get-Date).AddHours(-__H__)} -MaxEvents 5000); "
        "if($ev.Count -eq 0){'Nenhuma falha de login no periodo'}else{ "
        "'Falhas analisadas: '+$ev.Count; 'Top origens (IP):'; "
        "$ev | ForEach-Object { ([xml]$_.ToXml()).Event.EventData.Data | "
        "Where-Object { $_.Name -eq 'IpAddress' } | ForEach-Object { $_.'#text' } } | "
        "Group-Object | Sort-Object Count -Descending | Select-Object -First 5 | "
        "ForEach-Object { '{0,-22} {1}' -f $_.Name,$_.Count } }"
    ).replace("__H__", str(horas))
    out, err = rodar_ps(ps, timeout=60)
    if not out:
        return f"❌ {html.escape(err[:400] or 'sem saída (precisa ser Administrador)')}"
    return montar_pre(f"🔐 <b>Falhas de login (últimas {horas}h)</b>", out)


def _int_arg(arg: str, padrao: int, minimo: int, maximo: int) -> int:
    try:
        return max(minimo, min(maximo, int(arg)))
    except (ValueError, TypeError):
        return padrao


# ------------------------------------------------------------------ certificados
def _thumbs_em_uso() -> set:
    """Thumbprints ligados ao HTTP.sys (usados pelos bindings HTTPS do IIS)."""
    try:
        proc = subprocess.run(["netsh", "http", "show", "sslcert"],
                              capture_output=True, timeout=10)
    except Exception:
        return set()
    txt = _decodificar(proc.stdout)
    return {h.upper() for h in re.findall(r"\b[0-9a-fA-F]{40}\b", txt)}


def listar_certificados() -> list:
    """[{dias, thumb, subject, em_uso}] ordenado por validade."""
    ps = (
        r"Get-ChildItem Cert:\LocalMachine\My | Sort-Object NotAfter | ForEach-Object { "
        r"'{0}|{1}|{2}' -f [int]($_.NotAfter-(Get-Date)).TotalDays,$_.Thumbprint,$_.Subject }"
    )
    out, _ = rodar_ps(ps, timeout=30)
    em_uso = _thumbs_em_uso()
    certs = []
    for linha in out.splitlines():
        partes = linha.split("|", 2)
        if len(partes) != 3:
            continue
        try:
            dias = int(partes[0])
        except ValueError:
            continue
        thumb = partes[1].strip().upper()
        certs.append({"dias": dias, "thumb": thumb, "subject": partes[2].strip(),
                      "em_uso": thumb in em_uso})
    return certs


def gerar_relatorio_certs(cfg: dict) -> str:
    certs = listar_certificados()
    if not certs:
        return "⚠️ Nenhum certificado em LocalMachine\\My (ou falha ao consultar)."
    linhas = []
    for c in certs:
        icone = "🔴" if c["dias"] < 0 else ("🟡" if c["dias"] < cfg["cert_dias"] else "🟢")
        uso = " [IIS]" if c["em_uso"] else ""
        linhas.append(f"{icone} {c['dias']:>5}d{uso} {c['subject'][:60]}")
    return montar_pre("🔒 <b>Certificados SSL</b> ([IIS] = em uso em binding)", "\n".join(linhas))


# ------------------------------------------------------------------ alertas
_CERT_CACHE = {"ts": 0.0, "prob": {}}


def _problemas_certs(cfg: dict) -> dict:
    if time.time() - _CERT_CACHE["ts"] < 3600:  # checa no máximo 1x por hora
        return _CERT_CACHE["prob"]
    prob = {}
    for c in listar_certificados():
        if c["em_uso"] and c["dias"] < cfg["cert_dias"]:
            estado = "VENCIDO" if c["dias"] < 0 else f"vence em {c['dias']}d"
            prob[f"cert:{c['thumb']}"] = f"Certificado {c['subject'][:50]} {estado}"
    _CERT_CACHE.update(ts=time.time(), prob=prob)
    return prob


def coletar_problemas(cfg: dict) -> dict:
    """{chave: descrição}. Vazio = tudo ok."""
    p = {}

    cpu = psutil.cpu_percent(interval=2)
    if cpu >= cfg["lim_cpu"]:
        p["cpu"] = f"CPU em {cpu:.0f}%"
    ram = psutil.virtual_memory().percent
    if ram >= cfg["lim_ram"]:
        p["ram"] = f"RAM em {ram:.0f}%"
    for mp, pct, _, _ in coletar_discos():
        if pct >= cfg["lim_disco"]:
            p[f"disco:{mp}"] = f"Disco {mp} em {pct:.0f}%"

    for nome in cfg["servicos_criticos"]:
        try:
            st = psutil.win_service_get(nome).status()
            if st != "running":
                p[f"svc:{nome}"] = f"Serviço {nome} está {st}"
        except Exception:
            p[f"svc:{nome}"] = f"Serviço {nome} não encontrado"

    for s in listar_sites_iis():
        if "erro" in s:
            continue
        if s["state"] != "Started":
            p[f"iis:{s['nome']}"] = f"Site IIS '{s['nome']}' parado ({s['state']})"
            continue
        for b in s["bindings"]:
            ok, msg = testar_binding(b)
            if not ok:
                p[f"iis:{s['nome']}:{b['protocolo']}:{b['porta']}"] = (
                    f"Site '{s['nome']}' ({b['protocolo']}:{b['porta']}) falhou: {msg}")

    p.update(_problemas_certs(cfg))
    return p


def loop_monitor(cfg: dict) -> None:
    """Alerta só na mudança de estado e só após N checagens seguidas com problema."""
    contagem: dict = {}
    ativos: dict = {}
    while True:
        try:
            atual = coletar_problemas(cfg)

            for k in list(contagem):
                if k not in atual:
                    del contagem[k]

            novos = {}
            for k, v in atual.items():
                contagem[k] = contagem.get(k, 0) + 1
                if contagem[k] >= cfg["mon_confirmacoes"] and k not in ativos:
                    novos[k] = v
                    ativos[k] = v

            resolvidos = {k: v for k, v in ativos.items() if k not in atual}
            for k in resolvidos:
                del ativos[k]

            linhas = [f"🚨 {html.escape(v)}" for v in novos.values()]
            linhas += [f"✅ Normalizado: {html.escape(v)}" for v in resolvidos.values()]
            if linhas:
                enviar_mensagem("\n".join(linhas), cfg["token"], cfg["chat_id"])
        except Exception as e:
            print(f"❌ monitor: {e}", flush=True)
        time.sleep(cfg["mon_intervalo"])


# ------------------------------------------------------------------ telegram
def enviar_mensagem(texto: str, token: str, chat_id: str, parse_mode: str = "HTML") -> bool:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {"chat_id": chat_id, "text": texto, "disable_web_page_preview": True}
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


def get_updates(token: str, offset=None, timeout: int = 25) -> list:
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
        time.sleep(5)  # evita loop apertado se a rede cair
        return []


# ------------------------------------------------------------------ ações com confirmação
def pedir_confirmacao(uid: str, tipo: str, nome: str, descricao: str) -> str:
    PENDENTES[uid] = {"tipo": tipo, "nome": nome, "exp": time.time() + CONFIRM_TTL}
    return (f"⚠️ {descricao}\n"
            f"Responda <b>SIM</b> em até {CONFIRM_TTL}s para confirmar "
            f"(qualquer outra resposta cancela).")


def executar_pendente(p: dict) -> str:
    tipo, nome = p["tipo"], p["nome"]
    if tipo == "reciclar":
        return reciclar_apppool(nome)
    if tipo == "site_parar":
        return parar_site(nome)
    if tipo == "reiniciar":
        return reiniciar_servico(nome)
    return "❌ Ação desconhecida."


def cmd_reciclar(arg: str, uid: str) -> str:
    pools = listar_apppools()
    if not arg:
        return "Uso: /reciclar NomeDoPool\nPools: " + html.escape(", ".join(pools) or "(nenhum)")
    real = _resolver_nome(arg, pools)
    if not real:
        return "❌ App pool não encontrado. Use /pools para ver a lista."
    return pedir_confirmacao(uid, "reciclar", real, f"Reciclar app pool <b>{html.escape(real)}</b>?")


def cmd_site(arg: str, uid: str, iniciar: bool) -> str:
    sites = [s["nome"] for s in listar_sites_iis() if "erro" not in s]
    cmd = "/site_iniciar" if iniciar else "/site_parar"
    if not arg:
        return f"Uso: {cmd} NomeDoSite\nSites: " + html.escape(", ".join(sites) or "(nenhum)")
    real = _resolver_nome(arg, sites)
    if not real:
        return "❌ Site não encontrado. Use /sites para ver a lista."
    if iniciar:
        return iniciar_site(real)
    return pedir_confirmacao(uid, "site_parar", real, f"Parar o site <b>{html.escape(real)}</b>?")


def cmd_reiniciar(arg: str, uid: str, cfg: dict) -> str:
    permitidos = cfg["servicos_permitidos"]
    if not permitidos:
        return "🚫 Reinício de serviços desativado. Defina servicos_permitidos em [Acoes] no config.ini."
    if not arg:
        return "Uso: /reiniciar NomeDoServico\nPermitidos: " + html.escape(", ".join(permitidos))
    real = _resolver_nome(arg, permitidos)
    if not real:
        return "🚫 Serviço fora da lista permitida.\nPermitidos: " + html.escape(", ".join(permitidos))
    real = _resolver_nome(real, nomes_servicos())
    if not real:
        return "❌ Serviço não existe neste servidor."
    return pedir_confirmacao(uid, "reiniciar", real, f"Reiniciar o serviço <b>{html.escape(real)}</b>?")


# ------------------------------------------------------------------ interpretação
def _executar_acao(acao: str, arg: str, cfg: dict) -> str:
    if acao == "status":
        return gerar_relatorio_fastfetch(cfg["ff_path"], cfg["ff_args"])
    if acao == "iis":
        return gerar_relatorio_iis()
    if acao == "recursos":
        return gerar_relatorio_recursos()
    if acao == "servicos":
        return gerar_relatorio_servicos(cfg)
    if acao == "erros":
        return gerar_relatorio_erros(arg)
    if acao == "certs":
        return gerar_relatorio_certs(cfg)
    if acao == "logins":
        return gerar_relatorio_logins(arg)
    if acao == "pools":
        return "🏊 <b>App pools</b>\n" + html.escape("\n".join(listar_apppools()) or "(nenhum)")
    return "❌ Ação desconhecida."


def _achar_acao(chave: str) -> Optional[str]:
    for nome, apelidos in OPCOES.items():
        if chave in apelidos:
            return nome
    return None


def processar_mensagem(texto: str, uid: str, cfg: dict) -> Optional[str]:
    t = texto.strip()
    t_norm = _normalizar(t)

    # 1) confirmação pendente?
    pend = PENDENTES.pop(uid, None)
    if pend and time.time() <= pend["exp"]:
        if t_norm == "sim":
            return executar_pendente(pend)
        if t_norm in ("nao", "não", "cancelar"):
            return "↩️ Ação cancelada."
        # qualquer outra coisa cancela e segue o fluxo normal

    # 2) comandos com barra
    if t.startswith("/"):
        partes = t.split(maxsplit=1)
        cmd = partes[0].lower().split("@")[0]
        arg = partes[1].strip() if len(partes) > 1 else ""

        if cmd in ("/start", "/menu", "/ajuda", "/help"):
            return MENU_TEXTO
        if cmd == "/reciclar":
            return cmd_reciclar(arg, uid)
        if cmd == "/site_iniciar":
            return cmd_site(arg, uid, iniciar=True)
        if cmd == "/site_parar":
            return cmd_site(arg, uid, iniciar=False)
        if cmd == "/reiniciar":
            return cmd_reiniciar(arg, uid, cfg)
        acao = _achar_acao(cmd[1:])
        if acao:
            return _executar_acao(acao, arg, cfg)
        return "🤔 Comando desconhecido. Envie /menu."

    # 3) texto livre
    if t_norm in SAUDACAO_STATUS:
        return _executar_acao("status", "", cfg)
    if t_norm in SAUDACAO_MENU:
        return MENU_TEXTO
    acao = _achar_acao(t.lower()) or _achar_acao(t_norm)
    if acao:
        return _executar_acao(acao, "", cfg)

    return "🤔 Não entendi. Envie <b>oi</b> para ver o menu."


# ------------------------------------------------------------------ modo bot
def loop_bot(cfg: dict) -> None:
    token = cfg["token"]

    if not cfg["usuarios"]:
        print("❌ usr_validos vazio no config.ini — por segurança o bot não inicia.", flush=True)
        return

    try:
        pendentes = get_updates(token, offset=-1, timeout=0)
        offset = (pendentes[-1]["update_id"] + 1) if pendentes else None  # ignora mensagens antigas
    except Exception:
        offset = None

    if cfg["mon_ativo"]:
        threading.Thread(target=loop_monitor, args=(cfg,), daemon=True).start()

    print(f"🤖 Bot iniciado. Usuários autorizados: {len(cfg['usuarios'])}. Ctrl+C encerra.\n", flush=True)
    enviar_mensagem("🤖 Bot iniciado no servidor.", token, cfg["chat_id"])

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
            msg = upd.get("message")
            if not msg:
                continue

            chat_id = str(msg["chat"]["id"])
            user = msg.get("from", {})
            uid = str(user.get("id", ""))
            nome = user.get("first_name", "?")
            texto = msg.get("text", "") or ""

            if uid not in cfg["usuarios"]:
                print(f"🚫 Não autorizado [{nome} | user {uid} | chat {chat_id}] {texto[:50]!r}", flush=True)
                continue

            print(f"📩 [{nome} | user {uid}] {texto!r}", flush=True)
            try:
                resposta = processar_mensagem(texto, uid, cfg)
            except Exception as e:
                print(f"❌ Erro ao processar: {e}", flush=True)
                resposta = f"❌ Erro interno: {html.escape(type(e).__name__)}"

            if resposta:
                enviar_mensagem(resposta, token, chat_id)


# ------------------------------------------------------------------ main
def main() -> None:
    parser = argparse.ArgumentParser(description="Bot Telegram para Windows Server")
    parser.add_argument("--bot", action="store_true", help="modo bot interativo + alertas")
    parser.add_argument("--iis", action="store_true", help="envia só o status dos sites IIS")
    args = parser.parse_args()

    try:
        cfg = carregar_config()
    except Exception as e:
        print(f"❌ Erro ao carregar config.ini: {e}", flush=True)
        return

    if args.bot:
        loop_bot(cfg)
        return

    rel = gerar_relatorio_iis() if args.iis else gerar_relatorio_fastfetch(cfg["ff_path"], cfg["ff_args"])
    print(rel, flush=True)
    enviar_mensagem(rel, cfg["token"], cfg["chat_id"])


if __name__ == "__main__":
    main()
