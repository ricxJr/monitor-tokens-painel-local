#!/usr/bin/env python3
"""Captura os limites do plano que o PRÓPRIO Claude Code informa na status line e grava em .cache/rate_limits.json,
para o painel mostrar o percentual real (em vez de estimar uma cota).

Uso como statusLine no settings.json do Claude Code (o JSON chega pela entrada padrão):
    "statusLine": {"type": "command", "command": "python C:/caminho/monitor-tokens/statusline-captura.py"}
Para manter uma status line que você já tem, passe o comando dela depois de --then:
    python statusline-captura.py --then "node meu-statusline.js"
O JSON é repassado a ela e a saída dela é a que aparece.

Só biblioteca padrão. Nada sai da máquina. Grava apenas rate_limits (percentuais e horários de reinício);
não grava prompt, caminho nem nome de sessão.
"""
import json, os, subprocess, sys, time

# como .exe, grava ao lado dele (mesma pasta do monitor-tokens.exe); como script, ao lado do .py
HERE = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
DESTINO = os.path.join(HERE, ".cache", "rate_limits.json")


def gravar(dados):
    rl = (dados or {}).get("rate_limits")
    if not isinstance(rl, dict):
        return None
    out = {"at": time.time()}
    for k in ("five_hour", "seven_day", "spend_limit"):
        w = rl.get(k)
        if isinstance(w, dict):
            out[k] = {c: w[c] for c in ("used_percentage", "resets_at", "used_usd", "limit_usd", "period") if c in w}
    try:
        os.makedirs(os.path.dirname(DESTINO), exist_ok=True)
        tmp = DESTINO + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(out, fh)
        os.replace(tmp, DESTINO)
    except OSError:
        pass  # a status line nunca pode quebrar por causa da captura
    return out


def pct(w):
    v = (w or {}).get("used_percentage")
    return f"{v:.0f}%" if isinstance(v, (int, float)) else None


def main():
    argv = sys.argv[1:]
    then = None
    if "--then" in argv:
        i = argv.index("--then")
        then = " ".join(argv[i + 1:]) or None
    bruto = sys.stdin.buffer.read()
    try:
        dados = json.loads(bruto.decode("utf-8", "replace") or "{}")
    except ValueError:
        dados = {}
    cap = gravar(dados)
    if then:
        try:
            r = subprocess.run(then, input=bruto, shell=True, capture_output=True, timeout=10)
            sys.stdout.buffer.write(r.stdout)
        except (OSError, subprocess.SubprocessError):
            pass
        return
    partes = []
    if cap:
        if pct(cap.get("five_hour")):
            partes.append("5h " + pct(cap["five_hour"]))
        if pct(cap.get("seven_day")):
            partes.append("7d " + pct(cap["seven_day"]))
    sys.stdout.buffer.write((" · ".join(partes) + "\n").encode("utf-8"))


if __name__ == "__main__":
    main()
