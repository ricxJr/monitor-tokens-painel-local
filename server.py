#!/usr/bin/env python3
"""Monitor de tokens do Claude Code - lê os transcripts locais e serve um dashboard em 127.0.0.1.

Só biblioteca padrão. Nada sai da máquina. Uso:  python server.py [--port 8765] [--no-browser]
"""
import argparse, base64, bisect, collections, functools, glob, hashlib, json, math, os, re, statistics, struct, sys, threading, time, webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
import socket
import urllib.request

import atualizador

# Como .exe (PyInstaller), o script roda de uma pasta temporária que some ao fechar: os dados do usuário
# (cache, pricing.json editável, pastas.txt) ficam ao lado do .exe (HERE) e só os recursos embutidos
# (index.html e o pricing.json de origem) vêm do pacote (RES).
FROZEN = bool(getattr(sys, "frozen", False))
HERE = os.path.dirname(sys.executable) if FROZEN else os.path.dirname(os.path.abspath(__file__))
RES = getattr(sys, "_MEIPASS", HERE)
PROJECTS = os.environ.get("CLAUDE_PROJECTS_DIR") or os.path.join(os.path.expanduser("~"), ".claude", "projects")
CACHE_PATH = os.path.join(HERE, ".cache", "cache.json")
PASTAS_PATH = os.path.join(HERE, "pastas.txt")
RATE_PATH = os.path.join(HERE, ".cache", "rate_limits.json")
CACHE_VERSION = 4
BLOCK_MS = 5 * 3600 * 1000
CHARS_PER_TOKEN = 3.6  # estimativa para tamanho de tool_result (JSON/pt-BR)
IMAGE_TOK = 1500       # imagem cujo tamanho não dá para ler do cabeçalho

PRICING_PATH = os.path.join(HERE, "pricing.json")


def _copia_pricing():
    """Como .exe, deixa ao lado dele uma cópia editável do pricing.json embutido. Numa versão nova (atualização), a
    cópia é trocada pela tabela nova só se a pessoa não a editou: .cache/pricing.origem guarda o hash da cópia que
    o programa deixou. Cópia editada fica como está."""
    import shutil
    origem = os.path.join(RES, "pricing.json")
    marca = os.path.join(HERE, ".cache", "pricing.origem")
    def sha(p):
        with open(p, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    h_origem = sha(origem)
    try:
        with open(marca, encoding="utf-8") as fh:
            h_marca = fh.read().strip()
    except OSError:
        h_marca = None
    if os.path.exists(PRICING_PATH):
        h_local = sha(PRICING_PATH)
        if h_local == h_origem:
            if h_marca == h_origem:
                return PRICING_PATH
        elif h_local != h_marca:
            return PRICING_PATH  # editada (ou de antes da marca): não mexe
    shutil.copyfile(origem, PRICING_PATH)
    os.makedirs(os.path.dirname(marca), exist_ok=True)
    with open(marca, "w", encoding="utf-8") as fh:
        fh.write(h_origem)
    return PRICING_PATH


if FROZEN:
    try:
        PRICING_PATH = _copia_pricing()
    except OSError:
        PRICING_PATH = os.path.join(RES, "pricing.json")
with open(PRICING_PATH, encoding="utf-8") as fh:
    PRICING = json.load(fh)


@functools.lru_cache(maxsize=512)
def modelo_base(model):
    """Nome do modelo sem o sufixo de contexto ("[1m]") e sem data ("-20251001"):
    o custo registrado pelo Claude Code usa "claude-opus-5-5[1m]"; as respostas, "claude-opus-5-5".
    Em cache: são poucos nomes e isto roda centenas de milhares de vezes por leitura do painel."""
    m = re.sub(r"\[[^\]]*\]$", "", model or "")
    return re.sub(r"-\d{8}$", "", m)


SEM_PRECO = {"in": 0.0, "out": 0.0, "cr": 0.0, "w5": 0.0, "w1": 0.0}


def price_for(model, ctx=0):
    """(preço, conhecido). Modelo fora do pricing.json devolve preço zero e conhecido=False: o custo dele
    fica de fora e é sinalizado, nunca estimado com o preço de outro modelo. Se o modelo tem tarifa por
    tamanho de prompt (ex.: Haiku 5.5 acima de 100 mil tokens), `ctx` (entrada + cache lido + cache gravado
    da resposta) escolhe a faixa; a requisição inteira paga o preço da faixa."""
    base = modelo_base(model)
    p = PRICING["models"].get(base)
    if not p:
        return SEM_PRECO, False
    t = (PRICING.get("tiers") or {}).get(base)
    if t and ctx > t["above"]:
        return {k: v * t["mult"] for k, v in p.items()}, True
    return p, True


def ctx_de(r):
    return r["i"] + r["cr"] + r["w5"] + r["w1"]


def tok_de(r):
    """Todos os tokens da resposta: entrada nova + saída + cache lido + cache gravado."""
    return r["i"] + r["o"] + r["cr"] + r["w5"] + r["w1"]


def tokn_de(r):
    """Tokens 'novos': tudo menos a LEITURA de cache. A leitura é ~98% do volume e só mede o tamanho do contexto
    relido a cada resposta; o resto é trabalho novo (o que foi escrito, enviado ou gravado no cache)."""
    return r["i"] + r["o"] + r["w5"] + r["w1"]


def dia_local(ts):
    """Dia (AAAA-MM-DD) no fuso desta máquina, que é o mesmo do navegador que abre o painel."""
    return datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d") if ts else "?"


def novo_dia():
    # cat: [tokens, tokens novos, respostas] por origem: conversa sem skill, sob skill, subagente
    return {"tok": 0, "tokn": 0, "i": 0, "o": 0, "cr": 0, "w": 0, "msgs": 0, "cost": 0.0, "maxCtx": 0, "sess": set(),
            "cat": {"main": [0, 0, 0], "skill": [0, 0, 0], "sub": [0, 0, 0]}, "sk": {},
            "gt400": [0, 0, 0], "rw": [0, 0], "comp": 0}


def _soma3(lst, tk, tkn):
    lst[0] += tk; lst[1] += tkn; lst[2] += 1


# ----------------------------------------------------------------------------- parsing
def parse_ts(s):
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)
    except Exception:
        return 0


def new_state():
    return {"size": 0, "off": 0, "recs": {}, "res": {}, "title": None, "ctitle": None, "cost": None, "cwd": None,
            "inj": [], "comp": []}


CUSTOM_TITLE = b'{"type":"custom-title"'


def titulo_personalizado(path, ate):
    """Último título dado pela pessoa à sessão (linha custom-title) nos primeiros `ate` bytes do arquivo.
    Serve para arquivos já lidos por uma versão que não guardava esse título: procura só essas linhas."""
    with open(path, "rb") as fh:
        dados = fh.read(ate)
    i = dados.rfind(CUSTOM_TITLE)
    while i > 0 and dados[i - 1:i] != b"\n":
        i = dados.rfind(CUSTOM_TITLE, 0, i)
    if i < 0:
        return None
    fim = dados.find(b"\n", i)
    try:
        return json.loads(dados[i:fim if fim >= 0 else None]).get("customTitle") or None
    except ValueError:
        return None


def longo(path):
    """No Windows, caminho com 260+ caracteres só abre com o prefixo de caminho longo (sessões em pastas temporárias)."""
    a = os.path.abspath(path)
    return "\\\\?\\" + a if os.name == "nt" and len(a) >= 250 and not a.startswith("\\\\?\\") else path


def img_tokens(src):
    """Tokens estimados de uma imagem base64: largura e altura do cabeçalho PNG/JPEG, reduzidas como a API
    faz (lado maior até 1568 px e até ~1,15 megapixel), e tokens ~ largura x altura / 750."""
    try:
        data = (src or {}).get("data") or ""
        raw = base64.b64decode(data[:65536])
        w = h = 0
        if raw[:8] == b"\x89PNG\r\n\x1a\n":
            w, h = struct.unpack(">II", raw[16:24])
        elif raw[:2] == b"\xff\xd8":
            i = 2
            while i + 9 < len(raw):
                if raw[i] != 0xFF:
                    i += 1
                    continue
                mk = raw[i + 1]
                if mk in (0xD8, 0x01, 0xFF) or 0xD0 <= mk <= 0xD7:
                    i += 1 if mk == 0xFF else 2
                    continue
                if 0xC0 <= mk <= 0xCF and mk not in (0xC4, 0xC8, 0xCC):
                    h, w = struct.unpack(">HH", raw[i + 5:i + 9])
                    break
                i += 2 + struct.unpack(">H", raw[i + 2:i + 4])[0]
        if not w or not h:
            return IMAGE_TOK
        f = min(1.0, 1568 / max(w, h))
        w, h = w * f, h * f
        if w * h > 1.15e6:
            g = math.sqrt(1.15e6 / (w * h))
            w, h = w * g, h * g
        return max(int(w * h / 750), 1)
    except Exception:
        return IMAGE_TOK


def blocos(c):
    """[caracteres de texto, nº de imagens, tokens das imagens] de um conteúdo de mensagem."""
    if isinstance(c, str):
        return [len(c), 0, 0]
    n = [0, 0, 0]
    if isinstance(c, list):
        for b in c:
            if isinstance(b, dict):
                if b.get("type") == "text":
                    n[0] += len(b.get("text", ""))
                elif b.get("type") == "image":
                    n[1] += 1
                    n[2] += img_tokens(b.get("source"))
    return n


def tool_chars(block):
    """[caracteres (imagens convertidas pelos tokens estimados), nº de imagens, tokens das imagens]."""
    t, ni, it = blocos(block.get("content"))
    return [t + it * CHARS_PER_TOKEN, ni, it]


def texto_len(x):
    if isinstance(x, str):
        return len(x)
    if isinstance(x, list):
        return sum(texto_len(i) for i in x)
    if isinstance(x, dict):
        if x.get("type") == "image":
            return 0
        for k in ("text", "content"):
            if k in x:
                return texto_len(x[k])
        return len(json.dumps(x, ensure_ascii=False))
    return 0


def rotulo(name, inp):
    """Rótulo curto do que foi pedido à ferramenta (só local; não vai para a exportação)."""
    if not isinstance(inp, dict):
        return ""
    for k in ("file_path", "notebook_path", "path"):
        v = inp.get(k)
        if isinstance(v, str) and v:
            b = v.replace("\\", "/").rstrip("/").split("/")[-1]
            if inp.get("offset") or inp.get("limit"):
                b += f" ({inp.get('offset') or 0}+{inp.get('limit') or ''})"
            return b[:60]
    if name in ("Bash", "PowerShell") and isinstance(inp.get("command"), str):
        return inp["command"].strip().splitlines()[0][:50] if inp["command"].strip() else ""
    vals = [f"{k}={v}" for k, v in inp.items() if isinstance(v, (int, float, str)) and 0 < len(str(v)) <= 40][:2]
    return ", ".join(vals)[:60]


def chave_entrada(inp):
    try:
        t = json.dumps(inp, sort_keys=True, ensure_ascii=False)
    except Exception:
        t = str(inp)
    return hashlib.sha1(t.encode("utf-8", "replace")).hexdigest()[:12]


# o que entra no contexto sem ser resultado de ferramenta (campo "rendered" dos anexos)
CAT_ANEXO = {
    "skill_listing": "Lista de skills", "invoked_skills": "Skills reinjetadas após compactação",
    "deferred_tools_delta": "Lista de ferramentas MCP", "mcp_instructions_delta": "Instruções dos servidores MCP",
    "agent_listing_delta": "Lista de subagentes", "hook_success": "Saída de hooks", "hook_additional_context": "Saída de hooks",
    "file": "Arquivos e CLAUDE.md anexados", "instructions": "Arquivos e CLAUDE.md anexados",
    "at_mention_reference": "Arquivos e CLAUDE.md anexados", "compact_file_reference": "Arquivos e CLAUDE.md anexados",
    "edited_text_file": "Aviso de arquivo editado", "queued_command": "Mensagens na fila",
}
MARCAS = (b'"type":"assistant"', b'"type":"user"', b'"type":"attachment"', b'"compact_boundary"')


def _assistant(st, o):
    m = o.get("message") or {}
    model = m.get("model")
    mid = m.get("id")
    if not mid or not model or model == "<synthetic>":
        return
    u = m.get("usage") or {}
    cc = u.get("cache_creation") or {}
    w1, w5 = cc.get("ephemeral_1h_input_tokens", 0) or 0, cc.get("ephemeral_5m_input_tokens", 0) or 0
    tot = u.get("cache_creation_input_tokens", 0) or 0
    if w1 + w5 < tot:
        w5 += tot - (w1 + w5)
    tools = []
    for c in m.get("content") or []:
        if isinstance(c, dict) and c.get("type") == "tool_use":
            inp = c.get("input") or {}
            nm = c.get("name")
            extra = inp.get("skill") if nm == "Skill" else inp.get("subagent_type") if nm in ("Agent", "Task") else None
            tools.append([c.get("id"), nm, extra, chave_entrada(inp), rotulo(nm, inp)])
    rec = {
        "id": mid, "ts": parse_ts(o.get("timestamp", "")), "sid": o.get("sessionId"),
        "ag": o.get("agentId"), "agt": o.get("attributionAgent"), "model": model,
        "i": u.get("input_tokens", 0) or 0, "o": u.get("output_tokens", 0) or 0,
        "th": (u.get("output_tokens_details") or {}).get("thinking_tokens", 0) or 0,
        "cr": u.get("cache_read_input_tokens", 0) or 0, "w5": w5, "w1": w1,
        "sk": o.get("attributionSkill"), "ms": o.get("attributionMcpServer"),
        "cwd": o.get("cwd"), "v": o.get("version"), "ef": o.get("effort"), "en": o.get("entrypoint"), "tools": tools,
    }
    old = st["recs"].get(mid)
    if old:
        seen = {t[0] for t in old["tools"]}
        old["tools"] += [t for t in tools if t[0] not in seen]
        for k in ("i", "o", "th", "cr", "w5", "w1"):
            old[k] = max(old[k], rec[k])
    else:
        st["recs"][mid] = rec
    if o.get("cwd"):
        st["cwd"] = o["cwd"]


def _inj(st, o, cat, nome, chars, ni=0, it=0):
    if chars <= 0 and not ni:
        return
    st["inj"].append([parse_ts(o.get("timestamp", "")), o.get("sessionId"), o.get("agentId") or "", cat, nome or "",
                      chars + it * CHARS_PER_TOKEN, ni, it])


def _user(st, o):
    content = (o.get("message") or {}).get("content")
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id"):
                ch, ni, it = tool_chars(b)
                st["res"][b["tool_use_id"]] = [ch, 1 if b.get("is_error") else 0, ni, it]
    soltos = [b for b in content if isinstance(b, dict) and b.get("type") != "tool_result"] if isinstance(content, list) else content
    if o.get("isCompactSummary"):
        _inj(st, o, "Resumo de compactação", "", blocos(soltos)[0])
    elif o.get("isMeta"):
        txt = soltos if isinstance(soltos, str) else " ".join(b.get("text", "") for b in soltos or [] if b.get("type") == "text")
        ch, ni, it = blocos(soltos)
        if txt.startswith("Base directory for this skill:"):
            nome = txt.split("\n", 1)[0].rstrip("\\/ ").replace("\\", "/").split("/")[-1]
            _inj(st, o, "Texto de skill carregada", nome, ch, ni, it)
        elif txt.startswith("Another Claude session sent a message") or "coordinator sent a message" in txt[:80]:
            _inj(st, o, "Mensagens de outras sessões", "", ch, ni, it)
        elif ni:
            _inj(st, o, "Imagens coladas", "", ch, ni, it)
        else:
            _inj(st, o, "Lembretes do sistema", "", ch)
    else:
        ch, ni, it = blocos(soltos)
        if ni:
            _inj(st, o, "Imagens coladas", "", 0, ni, it)


def _anexo(st, o):
    r = o.get("rendered")
    if r is None:
        return
    a = o.get("attachment") or {}
    tp = a.get("type") or "?"
    cat = CAT_ANEXO.get(tp, "Lembretes do sistema")
    nome = ""
    if cat == "Saída de hooks":
        nome = a.get("hookName") or a.get("hookEvent") or ""
    elif tp in ("file", "edited_text_file", "compact_file_reference"):
        nome = str(a.get("displayPath") or a.get("filename") or "").replace("\\", "/").split("/")[-1]
    elif tp == "instructions":
        fs = a.get("files") or []
        nome = ", ".join(str((f.get("path") if isinstance(f, dict) else f) or "").replace("\\", "/").split("/")[-1] for f in fs[:3])
    _inj(st, o, cat, nome[:60], texto_len(r))


def ingest_line(st, line):
    if line.startswith(b'{"type":"'):
        # linhas de metadado: só interessam o custo registrado e o título; api-request* são grandes e ficam de fora
        if line.startswith(b'{"type":"cost-state"'):
            try:
                o = json.loads(line)
            except Exception:
                return
            if not st["cost"] or o.get("totalCostUSD", 0) >= st["cost"]["total"]:
                st["cost"] = {"total": o.get("totalCostUSD", 0), "models": o.get("modelUsage") or {}}
        elif line.startswith(CUSTOM_TITLE):
            # título dado pela pessoa (sessão renomeada): vale mais que o gerado; vazio volta ao gerado
            try:
                st["ctitle"] = json.loads(line).get("customTitle") or None
            except Exception:
                pass
        elif line.startswith(b'{"type":"ai-title"'):
            try:
                t = json.loads(line).get("aiTitle")
                if t:
                    st["title"] = t
            except Exception:
                pass
        return
    if not any(m in line for m in MARCAS):
        return
    try:
        o = json.loads(line)
    except Exception:
        return
    t = o.get("type")
    if t == "assistant":
        _assistant(st, o)
    elif t == "user":
        _user(st, o)
    elif t == "attachment":
        _anexo(st, o)
    elif t == "system" and o.get("subtype") == "compact_boundary":
        cm = o.get("compactMetadata") or {}
        st["comp"].append([parse_ts(o.get("timestamp", "")), o.get("sessionId"), o.get("agentId") or "",
                           cm.get("trigger") or "?", cm.get("preTokens") or 0, cm.get("postTokens") or 0])


def ler_pastas():
    """[(rótulo, pasta)] de pastas.txt (histórico copiado de OUTRAS máquinas), mais a desta máquina.
    A desta máquina não tem prefixo na chave do cache (compatível com caches antigos); as outras usam "@Nome/"."""
    out = [("", PROJECTS)]
    try:
        with open(PASTAS_PATH, encoding="utf-8-sig") as fh:
            for ln in fh:
                ln = ln.strip()
                if not ln or ln.startswith("#") or "=" not in ln:
                    continue
                nome, _, pasta = ln.partition("=")
                nome, pasta = nome.strip().replace("/", "-").replace("@", ""), pasta.strip().strip('"')
                if nome and pasta:
                    out.append((nome, pasta))
    except OSError:
        pass
    return out


def sid_da_chave(key):
    """Id da sessão a partir da chave do cache ("[@Máquina/]projeto/<sessão>.jsonl" ou ".../<sessão>/subagents/x.jsonl")."""
    if key.startswith("@"):
        key = key.split("/", 1)[1] if "/" in key else key
    parts = key.split("/")
    return parts[1].split(".")[0] if len(parts) > 1 else key


SALVAR_A_CADA = 60  # s: o cache.json inteiro (dezenas de MB) não é regravado a cada resposta nova
TOK_CAMPOS = ("i", "o", "th", "cr", "w5", "w1")


class Store:
    def __init__(self):
        self.lock = threading.Lock()
        self.files = {}
        self.last_scan = 0
        self.scan_seconds = 0
        self.prog = [0, 0]
        self.gen = 0            # muda a cada leitura que trouxe algo novo (chave do cache de respostas da API)
        self.dirty = False      # há leitura ainda não gravada no cache.json
        self.saved_at = 0.0
        self.pastas_ausentes = []
        self.avisados = set()   # arquivos que não abriram (o aviso sai uma vez só)
        self._load()

    def _load(self):
        try:
            with open(CACHE_PATH, encoding="utf-8") as fh:
                d = json.load(fh)
            if d.get("v") == CACHE_VERSION:
                self.files = d["files"]
        except Exception:
            self.files = {}

    def _save(self):
        """Grava o cache. Se não der (pasta só de leitura, disco cheio), avisa no console e o painel segue:
        só a próxima abertura relê mais. Antes, o erro virava 500 na requisição que trouxe dado novo."""
        try:
            os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
            tmp = CACHE_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"v": CACHE_VERSION, "files": self.files}, fh)
            os.replace(tmp, CACHE_PATH)
            self.dirty = False
        except OSError as e:
            print(f"ATENÇÃO: não foi possível gravar o cache em {CACHE_PATH} ({e}). O painel continua funcionando.", flush=True)
        self.saved_at = time.time()

    def flush(self):
        """Grava o que ainda não foi gravado (ao encerrar). Não espera mais que 5 s por uma leitura em andamento."""
        if self.lock.acquire(timeout=5):
            try:
                if self.dirty:
                    self._save()
            finally:
                self.lock.release()

    def scan(self, force=False):
        with self.lock:
            if not force and time.time() - self.last_scan < 2:
                return
            t0 = time.time()
            changed = False
            seen = set()
            paths = []
            self.pastas_ausentes = []
            for rot, base in ler_pastas():
                achados = glob.glob(os.path.join(base, "**", "*.jsonl"), recursive=True)
                if not achados and rot and not os.path.isdir(base):
                    self.pastas_ausentes.append(rot)
                prefixo = f"@{rot}/" if rot else ""
                paths += [(p, prefixo + os.path.relpath(p, base).replace(os.sep, "/")) for p in achados]
            self.prog = [0, len(paths)]
            for n, (path, key) in enumerate(paths):
                self.prog[0] = n + 1
                seen.add(key)
                path = longo(path)
                try:
                    size = os.path.getsize(path)
                except OSError:
                    continue
                st = self.files.get(key)
                if st and st.pop("gone", None):
                    changed = True
                if st and "ctitle" not in st:
                    # cache de versão anterior, que não guardava o título personalizado: busca única só dele
                    try:
                        st["ctitle"] = titulo_personalizado(path, st["off"])
                        changed = True
                    except OSError:
                        pass
                if st and st["size"] == size:
                    continue
                if not st or size < st["off"]:
                    st = new_state()
                    self.files[key] = st
                # Um arquivo que não abre agora (sem permissão, travado pelo antivírus, só na nuvem, apagado entre a
                # listagem e a leitura) ou uma linha de formato inesperado não podem parar a leitura dos outros: antes,
                # a exceção virava erro 500 em toda requisição e os arquivos seguintes nunca eram lidos.
                pos, ok = st["off"], True
                try:
                    with open(path, "rb") as fh:
                        fh.seek(pos)
                        for line in fh:
                            if not line.endswith(b"\n"):
                                break
                            pos += len(line)
                            try:
                                ingest_line(st, line)
                            except Exception:
                                pass  # linha com estrutura inesperada: pula só ela
                except OSError as e:
                    ok = False
                    if key not in self.avisados:
                        self.avisados.add(key)
                        print(f"ATENÇÃO: não foi possível ler {path} ({e.__class__.__name__}); tento de novo depois.", flush=True)
                # parcial: guarda até onde leu e força nova tentativa (tamanho -1 nunca bate com o do disco);
                # um arquivo que segue ilegível sem ler nada não conta como mudança (não invalida o cache da API)
                if ok or pos != st["off"]:
                    changed = True
                st["off"], st["size"] = pos, size if ok else -1
            # arquivo que sumiu do disco (o Claude Code apaga transcritos antigos; o histórico pode ter vindo de
            # outra máquina) NÃO é apagado do cache: fica marcado como arquivado e continua nas somas.
            for k, st in self.files.items():
                if k not in seen and not st.get("gone"):
                    st["gone"] = True
                    changed = True
            if changed:
                self.gen += 1
                self.dirty = True
            if self.dirty and (force or time.time() - self.saved_at >= SALVAR_A_CADA):
                self._save()
            self.last_scan = time.time()
            self.scan_seconds = self.last_scan - t0

    def info(self):
        with self.lock:
            return {"arquivados": sum(1 for st in self.files.values() if st.get("gone")),
                    "maquinas": sorted({k.split("/", 1)[0][1:] for k in self.files if k.startswith("@")}),
                    "pastasAusentes": list(self.pastas_ausentes)}

    def snapshot(self):
        """(respostas, resultados, títulos, custos, pastas, nº de arquivos, texto injetado, compactações).
        Não altera os registros do cache: a mesma resposta lida em dois arquivos (sessão retomada ou bifurcada,
        outra máquina) vira uma cópia com as ferramentas de todos e o maior valor de cada contagem, como já é
        feito dentro de um arquivo. Os extras voltam junto (antes ficavam num atributo que outra requisição
        simultânea podia trocar entre a leitura e o uso)."""
        with self.lock:
            recs, res, titles, costs, cwds, ctitles = {}, {}, {}, {}, {}, {}
            inj, comp = set(), set()
            for key, st in self.files.items():
                for mid, r in st["recs"].items():
                    o = recs.get(mid)
                    if o is None:
                        recs[mid] = r
                        continue
                    vistos = {t[0] for t in o["tools"]}
                    novas = [t for t in r["tools"] if t[0] not in vistos]
                    if novas or any(r.get(k, 0) > o.get(k, 0) for k in TOK_CAMPOS):
                        recs[mid] = dict(o, tools=o["tools"] + novas, **{k: max(o.get(k, 0), r.get(k, 0)) for k in TOK_CAMPOS})
                res.update(st["res"])
                inj.update(tuple(x) for x in st.get("inj", ()))
                comp.update(tuple(x) for x in st.get("comp", ()))
                sid = sid_da_chave(key)
                if st["title"]:
                    titles[sid] = st["title"]
                if st.get("ctitle"):
                    ctitles[sid] = st["ctitle"]
                if st["cost"]:
                    if sid not in costs or st["cost"]["total"] >= costs[sid]["total"]:
                        costs[sid] = st["cost"]
                if st["cwd"]:
                    cwds.setdefault(sid, st["cwd"])
            titles.update(ctitles)  # o título que a pessoa deu à sessão vale mais que o gerado
            # sem ordenar: as somas não dependem da ordem, e ordenar tuplas com sessionId ausente (None)
            # junto de texto podia quebrar com TypeError
            return list(recs.values()), res, titles, costs, cwds, len(self.files), list(inj), list(comp)


STORE = Store()


# ----------------------------------------------------------------------------- aggregation
def msg_cost(r):
    p, _ = price_for(r["model"], ctx_de(r))
    parts = {
        "in": r["i"] * p["in"] / 1e6, "out": r["o"] * p["out"] / 1e6, "cr": r["cr"] * p["cr"] / 1e6,
        "w5": r["w5"] * p["w5"] / 1e6, "w1": r["w1"] * p["w1"] / 1e6,
    }
    return sum(parts.values()), parts


def project_label(cwd):
    if not cwd:
        return "(desconhecido)"
    c = cwd.replace("\\", "/").rstrip("/")
    low = c.lower()
    if "scratch-workspaces" in low:
        return "(sessão sem pasta)"
    if "/temp/" in low or low.endswith("/temp"):
        return "(temp)"
    parts = [x for x in c.split("/") if x]
    return "/".join(parts[-2:]) if len(parts) > 1 else c


def mcp_split(name):
    if not name or not name.startswith("mcp__"):
        return None, name
    rest = name[5:]
    server, _, tool = rest.partition("__")
    fam = re.sub(r"^(claude_ai_|plugin_[^_]+_)", "", server).lower()
    return fam, tool


def norm_server(s):
    if not s:
        return None
    return re.sub(r"^(claude\.ai |plugin:[^:]+:)", "", s).lower().replace(" ", "-")


def nome_skill(recs):
    """Função que leva o nome de uma skill chamada (ferramenta Skill, às vezes "plugin:x") ao nome com que o Claude
    Code marca as respostas feitas sob ela (às vezes só "x"). Sem isso a mesma skill virava duas linhas: uma com as
    respostas e 0 invocações, outra com as invocações e 0 respostas. Só junta quando o nome curto é inequívoco."""
    marcadas = {r["sk"] for r in recs if r["sk"]}
    curtos = collections.defaultdict(set)
    for k in marcadas:
        curtos[k.split(":")[-1]].add(k)

    def canon(k):
        if not k or k in marcadas:
            return k
        c = curtos.get(k.split(":")[-1])
        return next(iter(c)) if c and len(c) == 1 else k
    return canon


def build_threads(recs):
    th = collections.defaultdict(list)
    for r in recs:
        th[(r["sid"], r["ag"] or "")].append(r)
    for v in th.values():
        v.sort(key=lambda x: x["ts"])
    return th


def segments(msgs):
    """Divide a thread em segmentos entre compactações (queda brusca do contexto)."""
    segs, start, prev = [], 0, 0
    for j, r in enumerate(msgs):
        ctx = r["i"] + r["cr"] + r["w5"] + r["w1"]
        if j and prev > 20000 and ctx < 0.6 * prev:
            segs.append((start, j))
            start = j
        prev = ctx
    segs.append((start, len(msgs)))
    return segs


FAIXAS_CTX = [(0, 100e3, "até 100 mil"), (100e3, 200e3, "100 a 200 mil"), (200e3, 400e3, "200 a 400 mil"),
              (400e3, 600e3, "400 a 600 mil"), (600e3, float("inf"), "mais de 600 mil")]
CAUSAS = ["pausa de 1 a 4 h", "pausa de 4 a 18 h", "pausa de mais de 18 h", "pausa de 5 a 60 min",
          "compactação", "sem pausa (troca de modelo, esforço ou ferramentas)"]


def faixa_ctx(ctx):
    return next(n for lo, hi, n in FAIXAS_CTX if lo <= ctx < hi)


def regravou(r):
    """A resposta gravou no cache mais da metade do contexto: o cache tinha expirado ou mudou o prefixo."""
    ctx = r["i"] + r["cr"] + r["w5"] + r["w1"]
    return ctx > 30000 and (r["w5"] + r["w1"]) >= 0.5 * ctx


def causa_regravacao(gap_min, apos_compactacao):
    if apos_compactacao:
        return "compactação"
    if gap_min >= 18 * 60:
        return "pausa de mais de 18 h"
    if gap_min >= 4 * 60:
        return "pausa de 4 a 18 h"
    if gap_min >= 60:
        return "pausa de 1 a 4 h"
    if gap_min >= 5:
        return "pausa de 5 a 60 min"
    return "sem pausa (troca de modelo, esforço ou ferramentas)"


EDITA = {"Edit", "Write", "NotebookEdit"}
# só consultas contam como releitura; repetir uma ação (compilar, executar, rodar comando) é normal
RE_CONSULTA = re.compile(r"^(Read|Grep|Glob|WebFetch|WebSearch)$|^(get|read|find|search|list|fetch|buscar|consultar|query)_"
                         r"|^iris_(doc|global|query|symbols|table_info|search|info|macro)$|^(docs_introspect|global_preview|browser_snapshot)$")


def eh_consulta(name):
    return bool(RE_CONSULTA.search(mcp_split(name)[1] or ""))


def tool_group(name, extra=None):
    fam, tool = mcp_split(name)
    if fam:
        return fam, tool
    return "(nativas)", name


# ----------------------------------------------------------------------------- câmbio (PTAX, Banco Central)
FX_PATH = os.path.join(HERE, ".cache", "cambio.json")
_FX = {"t": 0, "v": None}


def _fetch_ptax():
    """Última PTAX (venda) publicada pelo BCB. Hoje costuma estar vazia até ~13h: volta até 10 dias."""
    day = datetime.now()
    for _ in range(11):
        url = ("https://olinda.bcb.gov.br/olinda/servico/PTAX/versao/v1/odata/CotacaoDolarDia(dataCotacao=@dataCotacao)"
               "?@dataCotacao='%s'&$top=1&$format=json&$orderby=dataHoraCotacao%%20desc" % day.strftime("%m-%d-%Y"))
        with urllib.request.urlopen(url.replace(" ", "%20"), timeout=8) as r:
            vals = json.load(r).get("value") or []
        if vals:
            return {"rate": vals[0]["cotacaoVenda"], "buy": vals[0]["cotacaoCompra"], "at": vals[0]["dataHoraCotacao"],
                    "source": "PTAX - Banco Central do Brasil (venda)", "stale": False}
        day -= timedelta(days=1)
    raise RuntimeError("sem cotação nos últimos 10 dias")


_FX_LOCK = threading.Lock()


def _fx_gravado():
    try:
        with open(FX_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _atualiza_fx():
    try:
        v = _fetch_ptax()
        try:
            os.makedirs(os.path.dirname(FX_PATH), exist_ok=True)
            with open(FX_PATH, "w", encoding="utf-8") as fh:
                json.dump(v, fh)
        except OSError:
            pass
        _FX["t"], _FX["v"] = time.time(), v
    except Exception:  # sem rede: usa a última cotação gravada, marcada como defasada; tenta de novo em ~5 min
        v = _fx_gravado()
        if v:
            v["stale"] = True
        _FX["t"], _FX["v"] = time.time() - 1500, v
    finally:
        _FX["busy"] = False


def get_fx():
    """Cotação para o painel, sem esperar a rede: a busca no Banco Central roda em segundo plano (antes ela
    rodava dentro do /api/data e, sem rede, cada tentativa segurava a resposta por até 8 s). Até a primeira
    busca terminar, vale a última cotação gravada."""
    with _FX_LOCK:
        if _FX["v"] is None and not _FX["t"]:
            _FX["v"] = _fx_gravado()
        if time.time() - _FX["t"] >= 1800 and not _FX.get("busy"):
            _FX["busy"] = True
            _FX["t"] = time.time()  # não dispara outra busca enquanto esta corre
            threading.Thread(target=_atualiza_fx, daemon=True).start()
    return _FX["v"]



def rate_limits():
    """Limites do plano como o PRÓPRIO Claude Code informa, via status line (`rate_limits.five_hour` / `seven_day` /
    `spend_limit`). O painel não calcula nem estima isso: quem grava o arquivo é statusline-captura.py, que
    precisa estar configurado como statusLine. Sem o arquivo, sem a informação: devolve None.
    Só existe para quem a doc do Claude Code diz (assinantes Pro/Max/Ultra ou gateway com limite de gasto);
    para Team/Enterprise a doc não confirma, e o /usage do Claude Code é a fonte."""
    try:
        with open(RATE_PATH, encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return None
    now = time.time()
    out = {"at": d.get("at") or 0}
    out["idadeSeg"] = max(now - out["at"], 0)
    for k in ("five_hour", "seven_day", "spend_limit"):
        w = d.get(k)
        # como na doc: a janela some quando o resets_at passa
        if isinstance(w, dict) and w.get("used_percentage") is not None and (w.get("resets_at") or 0) > now:
            out[k] = w
    return out if any(k in out for k in ("five_hour", "seven_day", "spend_limit")) else None


CAL_TOLERANCIA = 0.03   # conferência de preço (mediana por sessão)
CAL_TOLER_SOMA = 0.10   # soma calculada x registrada: sessões retomadas/bifurcadas geram diferença que não é de preço


def _mediana_p90(es):
    es = sorted(es)
    return es[len(es) // 2], es[int(len(es) * 0.9)]


def calibracao_sessoes(costs, rec_by_sid_model, comp_by_sid_model):
    """Confere o preço contra o custo que o Claude Code gravou, sessão a sessão. Só relatório: nada é ajustado
    nem gravado, e não há preço "sugerido" (ajustar preço para bater com o registrado esconde erro de modelo).
    - método "tokens registrados x preço": usa os tokens que o próprio Claude Code gravou por sessão e modelo;
      isola o erro de PREÇO (não depende de como o painel atribui as respostas às sessões);
    - método "respostas": só para modelos com tarifa por faixa de prompt (ex.: Haiku 5.5), que exigem o
      tamanho de cada requisição; usa o custo calculado resposta a resposta, e por isso sessões retomadas
      ou bifurcadas também entram como erro."""
    tiers = PRICING.get("tiers") or {}
    por_preco = collections.defaultdict(list)
    for c in costs.values():
        for m, u in c["models"].items():
            base = modelo_base(m)
            if base in tiers or base not in PRICING["models"]:
                continue
            if "cacheCreationEphemeral1hInputTokens" in u and u.get("costUSD", 0) > 0.005:
                p = PRICING["models"][base]
                calc = (u.get("inputTokens", 0) * p["in"] + u.get("outputTokens", 0) * p["out"] + u.get("cacheReadInputTokens", 0) * p["cr"]
                        + u.get("cacheCreationEphemeral5mInputTokens", 0) * p["w5"] + u.get("cacheCreationEphemeral1hInputTokens", 0) * p["w1"]) / 1e6
                por_preco[base].append(abs(calc - u["costUSD"]) / u["costUSD"])
    por_resposta = collections.defaultdict(list)
    registradas = collections.Counter()
    for (sid, m), rec in rec_by_sid_model.items():
        if rec > 0.005:
            registradas[m] += 1
            if m in tiers:
                por_resposta[m].append(abs(comp_by_sid_model.get((sid, m), 0.0) - rec) / rec)
    out = {}
    for m in registradas:
        if m not in PRICING["models"]:
            out[m] = {"amostras": registradas[m], "situacao": "sem preço", "metodo": "—"}
            continue
        es, metodo = (por_resposta[m], "respostas (com faixa de prompt)") if m in tiers else (por_preco[m], "tokens registrados × preço")
        if not es:
            out[m] = {"amostras": 0, "situacao": "sem dados", "metodo": metodo}
            continue
        med, p90 = _mediana_p90(es)
        out[m] = {"amostras": len(es), "erroMediano": med, "erroP90": p90, "metodo": metodo,
                  "situacao": "ok" if med <= CAL_TOLERANCIA else "divergente"}
    return out


def aggregate(frm=0, to=None, blocos_periodo=False):
    recs, res, titles, costs, cwds, nfiles, inj, comp = STORE.snapshot()
    to = to or int(time.time() * 1000) + 1
    all_sorted = sorted(recs, key=lambda r: r["ts"])
    unknown_models = sorted({r["model"] for r in recs if not price_for(r["model"])[1]})

    # custo por mensagem (todo o histórico, para blocos/hourly) --------------------------
    cost_of = {}
    for r in all_sorted:
        cost_of[r["id"]] = msg_cost(r)

    # blocos de 5h (método ccusage) -------------------------------------------------------
    blocks, cur = [], None
    for r in all_sorted:
        if not r["ts"]:
            continue
        if cur is None or r["ts"] >= cur["end"] or r["ts"] - cur["last"] >= BLOCK_MS:
            hs = r["ts"] - r["ts"] % 3600000
            cur = {"start": hs, "end": hs + BLOCK_MS, "first": r["ts"], "last": r["ts"], "cost": 0.0, "tok": 0, "tokIO": 0, "msgs": 0, "models": {}}
            blocks.append(cur)
        c = cost_of[r["id"]][0]
        cur["last"] = r["ts"]
        cur["cost"] += c
        cur["tok"] += r["i"] + r["o"] + r["cr"] + r["w5"] + r["w1"]
        cur["tokIO"] += r["i"] + r["o"] + r["w5"] + r["w1"]
        cur["msgs"] += 1
        cur["models"][r["model"]] = cur["models"].get(r["model"], 0) + c
    now = int(time.time() * 1000)
    ts_sorted = [r["ts"] for r in all_sorted]
    active = None
    if blocks:
        b = blocks[-1]
        if now < b["end"] and now - b["last"] < BLOCK_MS:
            el = max(now - b["first"], 60000) / 60000
            # ritmo recente: a última hora ou, se o bloco começou há menos de 1 h, desde a 1ª mensagem dele.
            # Dividir sempre por 60 min subestimava o ritmo (e a projeção) na 1ª hora do bloco.
            ini = max(now - 3600000, b["first"])
            jan = max(now - ini, 60000) / 60000
            recent = all_sorted[bisect.bisect_left(ts_sorted, ini):]
            rc = sum(cost_of[r["id"]][0] for r in recent)
            rt = sum(tok_de(r) for r in recent)
            rtn = sum(tokn_de(r) for r in recent)
            rem = max(b["end"] - now, 0) / 60000
            active = dict(b, elapsedMin=el, remainingMin=rem, burnCostPerMin=b["cost"] / el, burnTokPerMin=b["tok"] / el,
                          recentMin=jan, recentCostPerMin=rc / jan, recentTokPerMin=rt / jan, recentTokIOPerMin=rtn / jan,
                          projCost=b["cost"] + (rc / jan) * rem, projTok=b["tok"] + (rt / jan) * rem,
                          projTokIO=b["tokIO"] + (rtn / jan) * rem)
    # o painel mede tokens: o maior bloco é o de mais tokens (e o de mais tokens novos, para "sem cache lido"),
    # não o de maior custo (um bloco de modelo caro pode custar mais com menos tokens)
    peak = max(blocks, key=lambda b: b["tok"], default=None)
    peak_io = max(blocks, key=lambda b: b["tokIO"], default=None)
    blocks_out = [dict(b) for b in blocks[-40:]]

    # recorte por intervalo ---------------------------------------------------------------
    sel = all_sorted[bisect.bisect_left(ts_sorted, frm):bisect.bisect_left(ts_sorted, to)]

    # séries horárias (UTC; o cliente agrupa no fuso local), só do período: a hora em que o período começa entra
    # só com as respostas de dentro dele, e a soma dos gráficos bate com os totais ------------------------------
    hourly = {}
    for r in sel:
        h = r["ts"] // 3600000
        e = hourly.setdefault(h, [0.0, 0, 0, 0])  # [custo, tokens, respostas, tokens novos]
        e[0] += cost_of[r["id"]][0]
        e[1] += tok_de(r)
        e[2] += 1
        e[3] += tokn_de(r)
    faixas = {n: {"faixa": n, "msgs": 0, "cost": 0.0, "tok": 0, "tokn": 0} for _, _, n in FAIXAS_CTX}
    tot = collections.Counter()
    kind_cost = collections.Counter()
    by_model, by_proj, by_sess, by_skill, by_agent, by_entry, by_eff = (collections.defaultdict(lambda: collections.Counter()) for _ in range(7))
    sess_meta = {}
    expensive = []
    dias = collections.defaultdict(novo_dia)
    cat_tot = {c: collections.Counter() for c in ("main", "skill", "sub")}
    skill_sess = collections.defaultdict(set)      # skills acionadas em cada sessão
    for r in sel:
        c, parts = cost_of[r["id"]]
        ctx = r["i"] + r["cr"] + r["w5"] + r["w1"]
        tk, tkn = tok_de(r), tokn_de(r)
        for k in ("i", "o", "th", "cr", "w5", "w1"):
            tot[k] += r[k]
        for k, v in parts.items():
            kind_cost[k] += v
        tot["cost"] += c
        tot["msgs"] += 1
        tot["tok"] += tk
        tot["tokn"] += tkn
        f = faixas[faixa_ctx(ctx)]
        f["msgs"] += 1; f["cost"] += c; f["tok"] += tk; f["tokn"] += tkn
        proj = project_label(r["cwd"] or cwds.get(r["sid"]))
        for d, key in ((by_model, r["model"]), (by_proj, proj), (by_sess, r["sid"]), (by_entry, r["en"] or "?"), (by_eff, r["ef"] or "?")):
            e = d[key]
            e["cost"] += c; e["msgs"] += 1; e["out"] += r["o"]; e["cr"] += r["cr"]; e["inp"] += r["i"] + r["w5"] + r["w1"]
            e["tok"] += tk; e["tokn"] += tkn
        sm = sess_meta.setdefault(r["sid"], {"first": r["ts"], "last": r["ts"], "proj": proj, "maxctx": 0, "sub": 0.0,
                                             "subTok": 0, "subTokn": 0})
        sm["first"] = min(sm["first"], r["ts"]); sm["last"] = max(sm["last"], r["ts"]); sm["maxctx"] = max(sm["maxctx"], ctx)
        if r["ag"]:
            sm["sub"] += c; sm["subTok"] += tk; sm["subTokn"] += tkn
        # origem exclusiva de cada resposta: sob skill, em subagente (sem skill) ou conversa principal sem skill
        cat = "skill" if r["sk"] else "sub" if r["ag"] else "main"
        cg = cat_tot[cat]
        cg["tok"] += tk; cg["tokn"] += tkn; cg["msgs"] += 1; cg["ctx"] += ctx; cg["out"] += r["o"]
        dd = dias[dia_local(r["ts"])]
        dd["tok"] += tk; dd["tokn"] += tkn; dd["i"] += r["i"]; dd["o"] += r["o"]; dd["cr"] += r["cr"]
        dd["w"] += r["w5"] + r["w1"]; dd["msgs"] += 1; dd["cost"] += c; dd["sess"].add(r["sid"])
        dd["maxCtx"] = max(dd["maxCtx"], ctx)
        _soma3(dd["cat"][cat], tk, tkn)
        if ctx >= 400000:
            _soma3(dd["gt400"], tk, tkn)
        if r["sk"]:
            skill_sess[r["sid"]].add(r["sk"])
            _soma3(dd["sk"].setdefault(r["sk"], [0, 0, 0]), tk, tkn)
            e = by_skill[r["sk"]]
            e["cost"] += c; e["msgs"] += 1; e["out"] += r["o"]; e["tok"] += tk; e["tokn"] += tkn; e["ctx"] += ctx
        if r["ag"]:
            e = by_agent[(r["agt"] or "?")]
            e["cost"] += c; e["msgs"] += 1; e["out"] += r["o"]; e["tok"] += tk; e["tokn"] += tkn; e["ctx"] += ctx
        expensive.append((c, r, ctx))
    agent_runs = collections.defaultdict(set)
    for r in sel:
        if r["ag"]:
            agent_runs[r["agt"] or "?"].add(r["ag"])

    # ferramentas / MCP: peso no contexto -------------------------------------------------
    # "peso" em tokens = o item entra no contexto uma vez (tok) e é RELIDO do cache por cada resposta seguinte até a
    # próxima compactação (rel). Em "sem cache lido" só conta o tok.
    tools = collections.defaultdict(lambda: {"calls": 0, "chars": 0, "errors": 0, "carry": 0.0, "write": 0.0, "turns": 0, "imgs": 0, "rel": 0.0})
    imgs = collections.defaultdict(lambda: {"n": 0, "tok": 0, "rel": 0.0, "cost": 0.0})
    relidos = collections.defaultdict(lambda: {"n": 0, "tok": 0.0, "rel": 0.0, "cost": 0.0, "label": ""})
    skill_calls, agent_calls = collections.Counter(), collections.Counter()
    threads = build_threads(recs)
    canon_sk = nome_skill(recs)
    # só as conversas com alguma resposta a partir do início do período entram nas contas por período; as
    # segmentações (compactações) saem uma vez só para todas as contas abaixo
    no_periodo = {k: msgs for k, msgs in threads.items() if msgs[-1]["ts"] >= frm}
    segs = {k: segments(msgs) for k, msgs in no_periodo.items()}
    for (sid, ag), msgs in no_periodo.items():
        for s0, s1 in segs[(sid, ag)]:
            seg = msgs[s0:s1]
            use1h = sum(x["w1"] for x in seg) > sum(x["w5"] for x in seg)
            vistos = {}
            for j, r in enumerate(seg):
                dentro = frm <= r["ts"] < to
                p, _ = price_for(r["model"], ctx_de(r))  # faixa da resposta que emitiu a chamada (aproximação)
                # o resultado entra no contexto na resposta seguinte (j+1), onde é gravado no cache, e é RELIDO
                # pelas que vêm depois dela até a compactação: mesma conta do texto injetado (custo_contexto)
                after = max(len(seg) - 2 - j, 0)
                for tt in r["tools"]:
                    tid, name, extra = tt[0], tt[1], tt[2]
                    # releitura: mesma ferramenta, mesma entrada, de novo entre duas compactações (item 6)
                    relido = None
                    if len(tt) > 3 and (name in EDITA or (eh_consulta(name) and not re.search(r"mode=(?!get)", tt[4] or ""))):
                        if name in EDITA and tt[4]:
                            base = tt[4].split(" (")[0]
                            vistos = {k: v for k, v in vistos.items() if v.split(" (")[0] != base}
                        elif (name, tt[3]) in vistos:
                            relido = (sid, name, tt[3])
                        else:
                            vistos[(name, tt[3])] = tt[4]
                    if not dentro:
                        continue
                    fam, tname = tool_group(name)
                    key = (fam, tname)
                    t = tools[key]
                    t["calls"] += 1
                    if name == "Skill" and extra:
                        skill_calls[canon_sk(extra)] += 1
                        skill_sess[sid].add(canon_sk(extra))
                    if name in ("Agent", "Task") and extra:
                        agent_calls[extra] += 1
                    rr = res.get(tid)
                    if rr:
                        tok = rr[0] / CHARS_PER_TOKEN
                        t["chars"] += rr[0]; t["errors"] += rr[1]
                        t["turns"] += after
                        cw = tok * (p["w1"] if use1h else p["w5"]) / 1e6
                        cc = tok * after * p["cr"] / 1e6
                        t["write"] += cw
                        t["carry"] += cc
                        t["rel"] += tok * after
                        if len(rr) > 2 and rr[2]:
                            t["imgs"] += rr[2]
                            im = imgs[(fam, tname)]
                            im["n"] += rr[2]; im["tok"] += rr[3]; im["cost"] += (cw + cc) * rr[3] * CHARS_PER_TOKEN / rr[0]
                            im["rel"] += rr[3] * after
                        if relido and rr[0] >= 1000:
                            e = relidos[relido]
                            e["n"] += 1; e["tok"] += tok; e["rel"] += tok * after; e["cost"] += cw + cc; e["label"] = tt[4]
    tool_rows = []
    for (fam, tname), t in tools.items():
        tok = t["chars"] / CHARS_PER_TOKEN
        tool_rows.append({"family": fam, "tool": tname, "calls": t["calls"], "resultTok": tok, "tok": tok, "rel": t["rel"],
                          "avgTok": tok / t["calls"] if t["calls"] else 0, "errors": t["errors"],
                          "avgTurns": t["turns"] / t["calls"] if t["calls"] else 0, "imgs": t["imgs"],
                          "ctxCost": t["carry"] + t["write"]})
    fam_rows = {}
    for t in tool_rows:
        f = fam_rows.setdefault(t["family"], {"family": t["family"], "calls": 0, "resultTok": 0.0, "tok": 0.0, "rel": 0.0,
                                              "ctxCost": 0.0, "tools": 0, "errors": 0})
        f["calls"] += t["calls"]; f["resultTok"] += t["resultTok"]; f["tok"] += t["tok"]; f["rel"] += t["rel"]
        f["ctxCost"] += t["ctxCost"]; f["tools"] += 1; f["errors"] += t["errors"]
    # custo por servidor MCP atribuído (turnos em que o harness marcou o servidor)
    mcp_attr = collections.defaultdict(lambda: collections.Counter())
    for r in sel:
        s = norm_server(r["ms"])
        if s:
            e = mcp_attr[s]; e["cost"] += cost_of[r["id"]][0]; e["msgs"] += 1
    for f, e in mcp_attr.items():
        row = next((x for k, x in fam_rows.items() if k == f or k.endswith(f) or f.endswith(k)), None)
        if row is not None:
            row["turnCost"] = row.get("turnCost", 0) + e["cost"]

    # regravações do cache (item 1) e sessões paradas com contexto grande (item 2) ----------
    rw_causa = {c: {"causa": c, "n": 0, "cost": 0.0, "tok": 0} for c in CAUSAS}
    rw_sess = collections.defaultdict(lambda: {"n": 0, "cost": 0.0, "tok": 0, "maxCtx": 0})
    rw_eventos = []
    paradas = []
    for (sid, ag), msgs in no_periodo.items():
        inicios = {s0 for s0, _ in segs[(sid, ag)][1:]}
        for j in range(1, len(msgs)):
            r = msgs[j]
            if not (frm <= r["ts"] < to) or not regravou(r):
                continue
            p, _ = price_for(r["model"], ctx_de(r))
            custo = (r["w1"] * p["w1"] + r["w5"] * p["w5"]) / 1e6
            wt = r["w5"] + r["w1"]
            gap = (r["ts"] - msgs[j - 1]["ts"]) / 60000
            causa = causa_regravacao(gap, j in inicios)
            ctx = r["i"] + r["cr"] + r["w5"] + r["w1"]
            e = rw_causa[causa]; e["n"] += 1; e["cost"] += custo; e["tok"] += wt
            rd = dias[dia_local(r["ts"])]["rw"]; rd[0] += 1; rd[1] += wt
            if not causa.startswith("sem pausa") and causa != "compactação":
                s = rw_sess[sid]; s["n"] += 1; s["cost"] += custo; s["tok"] += wt; s["maxCtx"] = max(s["maxCtx"], ctx)
            rw_eventos.append((wt, custo, r["ts"], sid, ctx, gap, causa))
    # sessão parada: só a conversa principal, contexto grande, não limpa, até 7 dias parada (independe do período)
    for (sid, ag), msgs in threads.items():
        if ag or not msgs or now - msgs[-1]["ts"] > 7 * 24 * 3600000:
            continue
        ult = msgs[-1]
        ctx_volta = ult["i"] + ult["cr"] + ult["w5"] + ult["w1"] + ult["o"]
        parada_min = (now - ult["ts"]) / 60000
        limpa = any(t[1] and t[1].endswith("clear_session") for x in msgs[-3:] for t in x["tools"])
        if ctx_volta < 100000 or parada_min > 7 * 24 * 60 or limpa:
            continue
        ttl = 60 if any(x["w1"] for x in msgs[-20:]) else 5
        p, _ = price_for(ult["model"], ctx_volta)
        paradas.append({"id": sid, "title": titles.get(sid) or sid[:8], "project": project_label(cwds.get(sid)),
                        "last": ult["ts"], "paradaMin": parada_min, "ctx": ctx_volta, "ttl": ttl,
                        "quente": parada_min < ttl, "minRestantes": max(ttl - parada_min, 0),
                        "tokVolta": ctx_volta,
                        "custoVolta": ctx_volta * (p["w1"] if ttl == 60 else p["w5"]) / 1e6})
    paradas.sort(key=lambda x: (not x["quente"], -x["tokVolta"]))
    rw_total = {"n": sum(e["n"] for e in rw_causa.values()), "cost": sum(e["cost"] for e in rw_causa.values()),
                "tok": sum(e["tok"] for e in rw_causa.values())}
    rw_eventos.sort(reverse=True)
    regravacoes = {
        "total": rw_total,
        "porCausa": sorted((e for e in rw_causa.values() if e["n"]), key=lambda x: -x["tok"]),
        "porSessao": sorted(({"id": s, "title": titles.get(s) or s[:8], "project": project_label(cwds.get(s)), **v}
                             for s, v in rw_sess.items()), key=lambda x: -x["tok"])[:15],
        "maiores": [{"tok": wt, "cost": c, "ts": ts, "id": s, "title": titles.get(s) or s[:8], "ctx": ctx, "gapMin": g, "causa": ca}
                    for wt, c, ts, s, ctx, g, ca in rw_eventos[:15]],
    }

    # releituras (item 6) ---------------------------------------------------------------------
    rel_tool = collections.defaultdict(lambda: {"n": 0, "tok": 0.0, "rel": 0.0, "cost": 0.0})
    rel_rows = []
    for (s, n, _), v in relidos.items():
        fam, tname = tool_group(n)
        e = rel_tool[(fam, tname)]; e["n"] += v["n"]; e["tok"] += v["tok"]; e["rel"] += v["rel"]; e["cost"] += v["cost"]
        rel_rows.append({"id": s, "title": titles.get(s) or s[:8], "family": fam, "tool": tname, **v})
    rel_rows.sort(key=lambda x: -(x["tok"] + x["rel"]))
    releituras = {"total": {k: sum(v[k] for v in rel_tool.values()) for k in ("n", "tok", "rel", "cost")},
                  "porFerramenta": sorted(({"family": f, "tool": t, **v} for (f, t), v in rel_tool.items()),
                                          key=lambda x: -(x["tok"] + x["rel"]))[:20],
                  "maiores": rel_rows[:25]}

    # o que entra no contexto fora das ferramentas (item 7) e imagens coladas (item 5) -------
    pos_thread = {}
    for kt, msgs in no_periodo.items():
        ends, u1s = [0] * len(msgs), [False] * len(msgs)
        for s0, s1 in segs[kt]:
            u1 = sum(x["w1"] for x in msgs[s0:s1]) > sum(x["w5"] for x in msgs[s0:s1])
            for j in range(s0, s1):
                ends[j], u1s[j] = s1, u1
        pos_thread[kt] = ([x["ts"] for x in msgs], ends, u1s)

    def custo_contexto(sid, ag, ts, tok):
        """Mesma conta das ferramentas: grava uma vez e é relido por cada resposta até a próxima compactação."""
        pt = pos_thread.get((sid, ag or ""))
        if not pt:
            return None
        tss, ends, u1s = pt
        j = bisect.bisect_left(tss, ts)
        if j >= len(tss) or not (frm <= tss[j] < to):
            return None
        mj = threads[(sid, ag or "")][j]
        p, _ = price_for(mj["model"], ctx_de(mj))
        rel = tok * (ends[j] - j - 1)  # tokens relidos do cache pelas respostas seguintes
        return tok * (p["w1"] if u1s[j] else p["w5"]) / 1e6 + rel * p["cr"] / 1e6, rel

    inj_cat = collections.defaultdict(lambda: {"n": 0, "tok": 0.0, "rel": 0.0, "cost": 0.0})
    inj_nome = collections.defaultdict(lambda: {"n": 0, "tok": 0.0, "rel": 0.0, "cost": 0.0})
    coladas = {"n": 0, "tok": 0, "rel": 0.0, "cost": 0.0}
    skill_txt = collections.defaultdict(lambda: {"n": 0, "tok": 0.0})  # texto das skills carregadas, por nome do diretório
    for ts, sid, ag, cat, nome, chars, ni, it in inj:
        tok = chars / CHARS_PER_TOKEN
        cr_ = custo_contexto(sid, ag, ts, tok)
        if cr_ is None:
            continue
        c, rel = cr_
        e = inj_cat[cat]; e["n"] += 1; e["tok"] += tok; e["rel"] += rel; e["cost"] += c
        if nome:
            e = inj_nome[(cat, nome)]; e["n"] += 1; e["tok"] += tok; e["rel"] += rel; e["cost"] += c
        if cat == "Texto de skill carregada" and nome:
            skill_txt[nome]["n"] += 1; skill_txt[nome]["tok"] += tok
        if ni:
            f_img = it * CHARS_PER_TOKEN / chars
            coladas["n"] += ni; coladas["tok"] += it; coladas["rel"] += rel * f_img; coladas["cost"] += c * f_img
    peso = lambda x: -(x["tok"] + x["rel"])
    injetado = {"total": {k: sum(v[k] for v in inj_cat.values()) for k in ("n", "tok", "rel", "cost")},
                "porCategoria": sorted(({"cat": k, **v} for k, v in inj_cat.items()), key=peso),
                "porNome": sorted(({"cat": c, "nome": n, **v} for (c, n), v in inj_nome.items()), key=peso)[:30]}
    img_rows = sorted(({"origem": (f + " · " if f != "(nativas)" else "") + t, **v} for (f, t), v in imgs.items()), key=peso)
    if coladas["n"]:
        img_rows.append({"origem": "coladas na conversa", **coladas})
        img_rows.sort(key=peso)
    imagens = {"total": {k: sum(v[k] for v in img_rows) for k in ("n", "tok", "rel", "cost")}, "porOrigem": img_rows[:20]}

    # piso fixo: contexto da 1ª resposta de cada conversa (item 8) -----------------------------
    piso_dia, piso_origem, piso_sub = (collections.defaultdict(list) for _ in range(3))
    for (sid, ag), msgs in no_periodo.items():
        r = msgs[0]
        if not (frm <= r["ts"] < to):
            continue
        ctx = r["i"] + r["cr"] + r["w5"] + r["w1"]
        if ag:
            piso_sub[r["agt"] or "?"].append(ctx)
        else:
            piso_dia[datetime.fromtimestamp(r["ts"] / 1000).strftime("%Y-%m-%d")].append(ctx)
            piso_origem[r["en"] or "?"].append(ctx)

    def resumo_piso(d, chave):
        return [{chave: k, "n": len(v), "mediana": statistics.median(v), "min": min(v), "max": max(v)} for k, v in d.items()]
    todos = [x for v in piso_dia.values() for x in v]
    piso = {"mediana": statistics.median(todos) if todos else 0, "n": len(todos),
            "porDia": sorted(resumo_piso(piso_dia, "dia"), key=lambda x: x["dia"]),
            "porOrigem": sorted(resumo_piso(piso_origem, "origem"), key=lambda x: -x["n"]),
            "subagentes": sorted(resumo_piso(piso_sub, "tipo"), key=lambda x: -x["n"])[:15]}

    # compactações registradas pelo Claude Code (item 9) --------------------------------------
    comp_rows = sorted(({"ts": ts, "id": sid, "title": titles.get(sid) or (sid or "")[:8], "sub": bool(ag), "trigger": tg,
                         "pre": pre, "post": post} for ts, sid, ag, tg, pre, post in comp if frm <= ts < to), key=lambda x: -x["ts"])
    comp_tot = {}
    for c in comp_rows:
        e = comp_tot.setdefault(c["trigger"], {"trigger": c["trigger"], "n": 0, "pre": 0, "post": 0})
        e["n"] += 1; e["pre"] += c["pre"]; e["post"] += c["post"]
        dias[dia_local(c["ts"])]["comp"] += 1
    for e in comp_tot.values():
        e["preMedio"], e["postMedio"] = e.pop("pre") / e["n"], e.pop("post") / e["n"]
    compactacoes = {"porGatilho": sorted(comp_tot.values(), key=lambda x: -x["n"]), "lista": comp_rows[:40]}

    # sessões -------------------------------------------------------------------------------
    def sess_row(sid, e):
        m = sess_meta[sid]
        return {"id": sid, "title": titles.get(sid) or sid[:8], "project": m["proj"], "first": m["first"], "last": m["last"],
                "cost": e["cost"], "tok": e["tok"], "tokn": e["tokn"], "msgs": e["msgs"], "out": e["out"], "maxCtx": m["maxctx"],
                "subCost": m["sub"], "subTok": m["subTok"], "subTokn": m["subTokn"],
                "skills": sorted(skill_sess.get(sid, ()))[:6], "nSkills": len(skill_sess.get(sid, ())),
                "cacheShare": e["cr"] / (e["cr"] + e["inp"]) if (e["cr"] + e["inp"]) else 0}
    sess_rows = sorted((sess_row(s, e) for s, e in by_sess.items()), key=lambda x: -x["tok"])

    def plain(d, extra=None):
        out = []
        for k, e in d.items():
            row = {"key": k, **{kk: vv for kk, vv in e.items() if isinstance(vv, (int, float))}}
            if extra:
                row.update(extra(k))
            out.append(row)
        return sorted(out, key=lambda x: -x.get("tok", 0))

    # sessões com skill acionada x sem nenhuma: só correlação (sessões com skill costumam ser as mais longas)
    sess_cmp = {g: {"n": 0, "tok": 0, "tokn": 0, "msgs": 0} for g in ("com", "sem")}
    for sid, e in by_sess.items():
        g = sess_cmp["com" if skill_sess.get(sid) else "sem"]
        g["n"] += 1; g["tok"] += e["tok"]; g["tokn"] += e["tokn"]; g["msgs"] += e["msgs"]
    categorias = {c: dict(v) for c, v in cat_tot.items()}

    def info_skill(k):
        sess_n = sum(1 for s in skill_sess.values() if k in s)
        txt = skill_txt.get(k.split(":")[-1], {"n": 0, "tok": 0.0})
        return {"invocations": skill_calls.get(k, 0), "sessions": sess_n, "txtTok": txt["tok"], "txtN": txt["n"]}
    skills = plain(by_skill, info_skill)
    for k, n in skill_calls.items():
        if k not in by_skill:
            skills.append({"key": k, "cost": 0, "msgs": 0, "out": 0, "tok": 0, "tokn": 0, "ctx": 0, **info_skill(k)})
    skills.sort(key=lambda x: (-x["tok"], -x["invocations"]))
    agents = plain(by_agent, lambda k: {"runs": len(agent_runs.get(k, ())), "calls": agent_calls.get(k, 0)})

    def linha_cara(c, r, ctx):
        return {"ts": r["ts"], "cost": c, "tok": tok_de(r), "tokn": tokn_de(r), "ctx": ctx, "out": r["o"], "model": r["model"],
                "sid": r["sid"], "rw": regravou(r), "title": titles.get(r["sid"]) or r["sid"][:8],
                "tools": [t[1] for t in r["tools"]][:4], "sub": bool(r["ag"]), "sk": r["sk"]}
    # as maiores respostas nas duas contagens (todos os tokens e sem cache lido): o painel escolhe
    maiores = {}
    for chave in (lambda x: -tok_de(x[1]), lambda x: -tokn_de(x[1])):
        for c, r, ctx in sorted(expensive, key=chave)[:15]:
            maiores[r["id"]] = (c, r, ctx)
    exp_rows = [linha_cara(*v) for v in maiores.values()]
    exp_rows.sort(key=lambda x: -x["tok"])

    # calibração vs. custo registrado pelo próprio Claude Code --------------------------------
    calib = collections.defaultdict(lambda: {"recorded": 0.0, "computed": 0.0, "sessions": 0})
    comp_by_sid_model = collections.defaultdict(float)
    for r in all_sorted:
        comp_by_sid_model[(r["sid"], modelo_base(r["model"]))] += cost_of[r["id"]][0]
    # o registrado é somado por modelo base antes: uma sessão pode ter "x" e "x[1m]" juntos,
    # e o calculado daquela sessão só pode entrar uma vez
    rec_by_sid_model = collections.defaultdict(float)
    for sid, c in costs.items():
        for m, u in c["models"].items():
            rec_by_sid_model[(sid, modelo_base(m))] += u.get("costUSD", 0)
    for (sid, m), rec in rec_by_sid_model.items():
        e = calib[m]
        e["recorded"] += rec; e["computed"] += comp_by_sid_model.get((sid, m), 0); e["sessions"] += 1
    for m, e in calibracao_sessoes(costs, rec_by_sid_model, comp_by_sid_model).items():
        calib[m].update(e)

    # modelos sem preço: custo fora do total; mostra o que o Claude Code registrou, só como referência
    sem_preco = {}
    for r in recs:
        if not price_for(r["model"])[1]:
            e = sem_preco.setdefault(modelo_base(r["model"]), {"model": modelo_base(r["model"]), "msgs": 0, "tok": 0, "registradoUSD": 0.0})
            e["msgs"] += 1
            e["tok"] += r["i"] + r["o"] + r["cr"] + r["w5"] + r["w1"]
    for (sid, m), rec in rec_by_sid_model.items():
        if m in sem_preco:
            sem_preco[m]["registradoUSD"] += rec

    cache_den = tot["cr"] + tot["i"] + tot["w5"] + tot["w1"]
    dias_rows = [{**{k: v for k, v in d.items() if k != "sess"}, "dia": dia, "sess": len(d["sess"])}
                 for dia, d in sorted(dias.items()) if dia != "?"]
    out = {
        "generatedAt": now, "range": [frm, to], "files": nfiles, "messages": len(recs), "scanSeconds": STORE.scan_seconds,
        "unknownModels": unknown_models, "semPreco": sorted(sem_preco.values(), key=lambda x: -x["registradoUSD"]),
        "calTolerancia": CAL_TOLERANCIA, "calTolerSoma": CAL_TOLER_SOMA, "charsPerToken": CHARS_PER_TOKEN,
        "totals": dict(tot), "costByKind": dict(kind_cost), "cacheHit": tot["cr"] / cache_den if cache_den else 0,
        "byModel": plain(by_model), "byProject": plain(by_proj), "byEntry": plain(by_entry), "byEffort": plain(by_eff),
        "sessions": sess_rows[:200], "sessionCount": len(sess_rows), "skills": skills, "agents": agents,
        # as 120 ferramentas que mais pesaram em TOKENS (resultado + relido), a medida do painel; famílias completas
        "tools": sorted(tool_rows, key=lambda x: -(x["tok"] + x["rel"]))[:120], "toolCount": len(tool_rows),
        "families": sorted(fam_rows.values(), key=lambda x: -x["ctxCost"]),
        "blocks": blocks_out, "activeBlock": active, "peakBlock": peak, "peakBlockIO": peak_io,
        "hourly": {str(k): v for k, v in hourly.items()},
        "expensive": exp_rows, "calibration": [dict(model=m, **v) for m, v in calib.items()],
        "faixasContexto": [faixas[n] for _, _, n in FAIXAS_CTX], "regravacoes": regravacoes, "sessoesParadas": paradas,
        "releituras": releituras, "injetado": injetado, "imagens": imagens, "piso": piso, "compactacoes": compactacoes,
        "dias": dias_rows, "categorias": categorias, "sessCmp": sess_cmp,
        "pricing": PRICING["models"], "pricingTiers": PRICING.get("tiers", {}), "pricingSources": PRICING.get("sources", {}),
        "fx": get_fx(), "rateLimits": rate_limits(),
        "dados": STORE.info(),
    }
    if blocos_periodo:  # exportação: todos os blocos que começaram dentro do período (o painel só usa os recentes)
        out["blocksPeriodo"] = [dict(b) for b in blocks if frm <= b["first"] < to]
    return out


_RESP = collections.OrderedDict()   # chave -> corpo JSON pronto do /api/data
_RESP_LOCK = threading.Lock()


def _mtime(p):
    try:
        return os.stat(p).st_mtime_ns
    except OSError:
        return 0


def dados_json(frm):
    """Corpo do /api/data. O painel pede a cada 10 s (e cada aba aberta pede de novo); a agregação percorre todo
    o histórico. Enquanto nada muda (histórico, limites do plano, cotação), a mesma resposta vale até o minuto
    virar: o que depende do relógio (bloco ativo, sessões paradas) anda de minuto em minuto."""
    chave = (STORE.gen, int(frm) // 60000, int(time.time() // 60), _mtime(RATE_PATH), id(_FX["v"]))
    with _RESP_LOCK:
        corpo = _RESP.get(chave)
        if corpo is not None:
            return corpo
    corpo = json.dumps(aggregate(frm)).encode()
    with _RESP_LOCK:
        _RESP[chave] = corpo
        while len(_RESP) > 6:
            _RESP.popitem(last=False)
    return corpo


def session_detail(sid):
    recs, res, titles, costs, cwds, *_ = STORE.snapshot()
    msgs = sorted((r for r in recs if r["sid"] == sid), key=lambda r: r["ts"])
    main = [r for r in msgs if not r["ag"]]
    turns, cum, cum_tok, cum_tokn = [], 0.0, 0, 0
    prev = 0
    for r in msgs:
        c, _ = msg_cost(r)
        cum += c
        cum_tok += tok_de(r)
        cum_tokn += tokn_de(r)
        ctx = r["i"] + r["cr"] + r["w5"] + r["w1"]
        comp = bool(not r["ag"] and prev > 20000 and ctx < 0.6 * prev)
        if not r["ag"]:
            prev = ctx
        big = sorted(((res.get(t[0], [0, 0])[0] / CHARS_PER_TOKEN, t[1]) for t in r["tools"]), reverse=True)[:2]
        turns.append({"ts": r["ts"], "ctx": ctx, "out": r["o"], "cost": c, "cum": cum, "sub": bool(r["ag"]), "compact": comp,
                      "tok": tok_de(r), "tokn": tokn_de(r), "cumTok": cum_tok, "cumTokn": cum_tokn, "sk": r["sk"],
                      "rw": bool(turns) and regravou(r),
                      "tools": [t[1] for t in r["tools"]][:3], "bigResult": [[round(a), b] for a, b in big if a > 0]})
    return {"id": sid, "title": titles.get(sid) or sid[:8], "project": project_label(cwds.get(sid)), "turns": turns, "mainTurns": len(main)}


def dia_detalhe(dia, frm=0):
    """Tudo o que explica um dia: origem (sem skill / sob skill / subagente), skills, sessões, projetos, horas,
    ferramentas, regravações de cache e respostas com contexto acima de 400 mil. Calculado na hora, só para o dia pedido.
    `frm` é o início do período do painel: o 1º dia de "24 h" é parcial, e o detalhe tem de bater com a linha dele."""
    recs, res, titles, costs, cwds, _, inj, comp = STORE.snapshot()
    no_dia = lambda ts: ts >= frm and dia_local(ts) == dia
    sel = sorted((r for r in recs if no_dia(r["ts"])), key=lambda r: r["ts"])
    canon_sk = nome_skill(recs)
    d = novo_dia()
    horas = [[0, 0] for _ in range(24)]
    sess = {}
    proj = collections.defaultdict(lambda: [0, 0, 0])
    modelo = collections.defaultdict(lambda: [0, 0, 0])
    ferr = collections.defaultdict(lambda: {"calls": 0, "tok": 0.0, "fam": ""})
    skill_calls = collections.Counter()
    for r in sel:
        tk, tkn = tok_de(r), tokn_de(r)
        ctx = ctx_de(r)
        d["tok"] += tk; d["tokn"] += tkn; d["i"] += r["i"]; d["o"] += r["o"]; d["cr"] += r["cr"]; d["w"] += r["w5"] + r["w1"]
        d["msgs"] += 1; d["cost"] += msg_cost(r)[0]; d["sess"].add(r["sid"]); d["maxCtx"] = max(d["maxCtx"], ctx)
        cat = "skill" if r["sk"] else "sub" if r["ag"] else "main"
        _soma3(d["cat"][cat], tk, tkn)
        if ctx >= 400000:
            _soma3(d["gt400"], tk, tkn)
        if r["sk"]:
            _soma3(d["sk"].setdefault(r["sk"], [0, 0, 0]), tk, tkn)
        h = datetime.fromtimestamp(r["ts"] / 1000).hour
        horas[h][0] += tk; horas[h][1] += tkn
        s = sess.setdefault(r["sid"], {"id": r["sid"], "title": titles.get(r["sid"]) or r["sid"][:8],
                                       "project": project_label(r["cwd"] or cwds.get(r["sid"])), "tok": 0, "tokn": 0,
                                       "msgs": 0, "maxCtx": 0, "subTok": 0, "subTokn": 0, "first": r["ts"], "last": r["ts"],
                                       "skills": set(), "tokSkill": 0, "tokKnSkill": 0})
        s["tok"] += tk; s["tokn"] += tkn; s["msgs"] += 1; s["maxCtx"] = max(s["maxCtx"], ctx)
        s["first"] = min(s["first"], r["ts"]); s["last"] = max(s["last"], r["ts"])
        if r["ag"]:
            s["subTok"] += tk; s["subTokn"] += tkn
        if r["sk"]:
            s["skills"].add(r["sk"]); s["tokSkill"] += tk; s["tokKnSkill"] += tkn
        for dct, key in ((proj, project_label(r["cwd"] or cwds.get(r["sid"]))), (modelo, r["model"])):
            _soma3(dct[key], tk, tkn)
        for t in r["tools"]:
            nm = t[1]
            if nm == "Skill" and t[2]:
                skill_calls[canon_sk(t[2])] += 1
                s["skills"].add(canon_sk(t[2]))
            fam, tname = tool_group(nm)
            f = ferr[(fam, tname)]
            f["calls"] += 1
            f["fam"] = fam
            rr = res.get(t[0])
            if rr:
                f["tok"] += rr[0] / CHARS_PER_TOKEN
    # regravações e compactações do dia: precisam da resposta anterior da mesma conversa (só as sessões do dia)
    sids = {r["sid"] for r in sel}
    for msgs in build_threads(r for r in recs if r["sid"] in sids).values():
        for j in range(1, len(msgs)):
            r = msgs[j]
            if no_dia(r["ts"]) and regravou(r):
                d["rw"][0] += 1
                d["rw"][1] += r["w5"] + r["w1"]
    d["comp"] = sum(1 for c in comp if no_dia(c[0]))
    skills = [{"key": k, "tok": v[0], "tokn": v[1], "msgs": v[2], "invocations": skill_calls.get(k, 0)} for k, v in d["sk"].items()]
    for k, n in skill_calls.items():
        if k not in d["sk"]:
            skills.append({"key": k, "tok": 0, "tokn": 0, "msgs": 0, "invocations": n})
    skills.sort(key=lambda x: (-x["tok"], -x["invocations"]))
    pack = lambda dct, nome: sorted(({nome: k, "tok": v[0], "tokn": v[1], "msgs": v[2]} for k, v in dct.items()), key=lambda x: -x["tok"])
    out = {k: v for k, v in d.items() if k not in ("sess", "sk")}
    out.update({"dia": dia, "sess": len(d["sess"]), "skills": skills, "horas": horas,
                "sessoes": sorted(({**s, "skills": sorted(s["skills"])} for s in sess.values()), key=lambda x: -x["tok"])[:15],
                "projetos": pack(proj, "key")[:8], "modelos": pack(modelo, "key"),
                "ferramentas": sorted(({"tool": t, "family": f["fam"], "calls": f["calls"], "tok": f["tok"]}
                                       for (fam, t), f in ferr.items()), key=lambda x: -x["tok"])[:8]})
    return out


DIA_MS = 86400000
CHAVES_TEMPO = ("ts", "first", "last", "start", "end")
AGENTES_NATIVOS = {"general-purpose", "Explore", "Plan", "claude-code-guide", "statusline-setup", "web-fetch", "fork"}


def _dia(ms):
    """Carimbo de tempo (ms) -> só a data, "AAAA-MM-DD", no fuso desta máquina (o mesmo dos dias do painel).
    Uma grade só: misturar dia UTC com dia local deixava reconstruir o uso por faixa de horário."""
    return dia_local(ms) if isinstance(ms, (int, float)) and ms else None


def inicio_periodo(dias, agora_ms=None):
    """Início do período, igual ao do painel: 24 h corridas; 7, 30 e 90 dias são dias inteiros do calendário,
    contando hoje (começam à meia-noite local), para o 1º dia não entrar pela metade."""
    agora_ms = agora_ms or int(time.time() * 1000)
    if not dias:
        return 0
    if dias == 1:
        return agora_ms - DIA_MS
    meia_noite = datetime.fromtimestamp(agora_ms / 1000).replace(hour=0, minute=0, second=0, microsecond=0)
    return int((meia_noite - timedelta(days=dias - 1)).timestamp() * 1000)


def _sem_hora(x):
    """Troca pela data (sem horário) todo carimbo de tempo da estrutura: o horário exato de cada resposta, bloco
    ou sessão revela a rotina de trabalho de quem exporta."""
    if isinstance(x, dict):
        return {k: (_dia(v) if k in CHAVES_TEMPO and isinstance(v, (int, float)) else _sem_hora(v)) for k, v in x.items()}
    if isinstance(x, list):
        return [_sem_hora(i) for i in x]
    return x


def _soma(rows, campos):
    return {c: sum(r.get(c, 0) for r in rows) for c in campos}


def export_summary(days=30):
    """Resumo para compartilhar: números agregados e anonimizados. Sai SEM: títulos de sessão, nomes de projeto,
    caminhos, ids de sessão, conteúdo de mensagens, nomes de skill, de hook, de servidor MCP e de ferramenta MCP,
    e sem horário (só a data, no fuso desta máquina). Ficam os nomes de modelo, de ferramenta nativa e de
    subagente nativo. Os servidores MCP saem como "MCP #1, #2..." na ordem do custo.
    Só o período escolhido: fica de fora o que é do momento (bloco de 5 h em andamento, sessões paradas) e o que
    soma o histórico todo (conferência de preço em dinheiro, modelos sem preço de fora do período)."""
    now = int(time.time() * 1000)
    frm = inicio_periodo(days, now)
    d = aggregate(frm, blocos_periodo=True)
    keep = ("totals", "costByKind", "cacheHit", "byModel", "byEntry", "byEffort", "pricing", "pricingTiers", "charsPerToken",
            "sessionCount")
    out = {k: d[k] for k in keep}
    out["schema"] = 5
    out["generatedAt"] = _dia(now)
    out["range"] = [_dia(frm), _dia(now)]
    out["periodDays"] = days
    # blocos de 5 h que começaram no período (o maior de cada contagem sai deles, não do histórico todo)
    bl = d["blocksPeriodo"]
    for b in bl:
        b.pop("models", None)
    out["blocks"] = bl
    out["peakBlock"] = max(bl, key=lambda b: b["tok"], default=None)
    out["peakBlockIO"] = max(bl, key=lambda b: b["tokIO"], default=None)
    # conferência de preço: só a situação e o erro (os valores somam o histórico todo, não o período)
    out["calibration"] = [{k: c[k] for k in ("model", "situacao", "erroMediano", "erroP90", "metodo") if k in c}
                          for c in d["calibration"] if c.get("situacao")]
    out["unknownModels"] = [m["key"] for m in d["byModel"] if not price_for(m["key"])[1]]
    # por dia (fuso local): a data e só números por origem, sem nomes de skill (substitui o antigo "diario" em UTC)
    out["dias"] = [{"dia": x["dia"], "cost": x["cost"], "tok": x["tok"], "tokn": x["tokn"], "msgs": x["msgs"], "sess": x["sess"],
                    "cat": x["cat"], "nSkills": len(x["sk"]), "gt400": x["gt400"], "rw": x["rw"], "comp": x["comp"]} for x in d["dias"]]
    out["categorias"] = d["categorias"]
    out["sessCmp"] = d["sessCmp"]
    out["sessions"] = [{"n": i + 1, "first": s["first"], "last": s["last"], "cost": s["cost"], "tok": s["tok"], "tokn": s["tokn"],
                        "msgs": s["msgs"], "out": s["out"], "maxCtx": s["maxCtx"], "cacheShare": s["cacheShare"],
                        "subCost": s["subCost"], "subTok": s["subTok"], "subTokn": s["subTokn"], "nSkills": s["nSkills"]}
                       for i, s in enumerate(d["sessions"][:100])]
    out["byProject"] = [{"cost": p["cost"], "tok": p["tok"], "tokn": p["tokn"], "msgs": p["msgs"]} for p in d["byProject"][:20]]

    def so_nativa(nome):
        return nome if nome and not nome.startswith("mcp__") else "MCP"
    out["expensive"] = [{**{k: e[k] for k in ("ts", "cost", "tok", "tokn", "ctx", "out", "model", "sub", "rw")},
                         "tools": [so_nativa(t) for t in e["tools"]]} for e in d["expensive"][:10]]
    # skills e subagentes: sem nomes de skill; subagente só se for nativo
    out["skills"] = {"qtd": len(d["skills"]), **_soma(d["skills"], ("cost", "tok", "tokn", "msgs", "out", "invocations"))}
    nat = [a for a in d["agents"] if a["key"] in AGENTES_NATIVOS]
    pers = [a for a in d["agents"] if a["key"] not in AGENTES_NATIVOS]
    out["agents"] = nat + ([{"key": "(personalizados)", **_soma(pers, ("cost", "tok", "tokn", "msgs", "out", "runs", "calls"))}] if pers else [])
    # ferramentas: nativas pelo nome; MCP agrupado por servidor anônimo
    mcp_ids = {f["family"]: f"MCP #{i + 1}" for i, f in enumerate(x for x in d["families"] if x["family"] != "(nativas)")}
    out["families"] = [{**f, "family": mcp_ids.get(f["family"], f["family"])} for f in d["families"]]
    campos = ("calls", "resultTok", "tok", "rel", "errors", "imgs", "ctxCost")
    out["tools"] = [t for t in d["tools"] if t["family"] == "(nativas)"]
    for fam, rot in mcp_ids.items():
        rows = [t for t in d["tools"] if t["family"] == fam]
        if rows:
            out["tools"].append({"family": rot, "tool": "(todas)", **_soma(rows, campos),
                                 "avgTok": sum(r["resultTok"] for r in rows) / max(sum(r["calls"] for r in rows), 1), "avgTurns": 0})
    # desperdício: só números
    rg = d["regravacoes"]
    out["faixasContexto"] = d["faixasContexto"]
    out["regravacoes"] = {"total": rg["total"], "porCausa": rg["porCausa"],
                          "porSessao": [{k: s[k] for k in ("n", "cost", "tok", "maxCtx")} for s in rg["porSessao"]],
                          "maiores": [{k: e[k] for k in ("cost", "tok", "ts", "ctx", "gapMin", "causa")} for e in rg["maiores"]]}
    rl = d["releituras"]
    out["releituras"] = {"total": rl["total"], "porFerramenta": [
        {**r, "family": mcp_ids.get(r["family"], r["family"]), "tool": r["tool"] if r["family"] == "(nativas)" else "(todas)"}
        for r in rl["porFerramenta"]]}
    ij = d["injetado"]
    out["injetado"] = {"total": ij["total"], "porCategoria": ij["porCategoria"]}  # sem "por nome": são nomes de skill, hook e arquivo
    out["imagens"] = {"total": d["imagens"]["total"]}
    # piso dos subagentes: o nome de subagente personalizado também é nome do usuário (como skill e MCP)
    pers = {}
    out["piso"] = {**d["piso"], "subagentes": [
        {**s, "tipo": s["tipo"] if s["tipo"] in AGENTES_NATIVOS or s["tipo"] == "?"
         else pers.setdefault(s["tipo"], f"(personalizado #{len(pers) + 1})")} for s in d["piso"]["subagentes"]]}
    out["compactacoes"] = {"porGatilho": d["compactacoes"]["porGatilho"],
                           "lista": [{k: c[k] for k in ("ts", "sub", "trigger", "pre", "post")} for c in d["compactacoes"]["lista"]]}
    out["aviso"] = ("Anonimizado: sem títulos, projetos, caminhos, ids, nomes de skill/hook/MCP; datas só com o dia (fuso local), "
                    "sem horário; MCP como 'MCP #n'. Só o período escolhido.")
    return _sem_hora(out)


# ----------------------------------------------------------------------------- http
class ParametroInvalido(ValueError):
    pass


def inteiro(q, nome, padrao, minimo, maximo):
    """Parâmetro inteiro da query dentro de [minimo, maximo]; fora disso é erro 400, não 500 com traceback."""
    bruto = q.get(nome, [str(padrao)])[0]
    try:
        v = int(bruto)
    except ValueError:
        raise ParametroInvalido(f"parametro '{nome}' deve ser um inteiro")
    if not minimo <= v <= maximo:
        raise ParametroInvalido(f"parametro '{nome}' deve estar entre {minimo} e {maximo}")
    return v


ULTIMO_PEDIDO = time.time()  # o app sem janela própria (no navegador) fecha sozinho quando o painel some
AO_MOSTRAR = None            # o app registra como trazer a janela para a frente (POST /api/mostrar)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def setup(self):
        global ULTIMO_PEDIDO
        ULTIMO_PEDIDO = time.time()
        super().setup()

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _origem_ok(self):
        """O servidor só atende o próprio painel. Valida Host (barra DNS rebinding: um site qualquer que aponte
        seu domínio para 127.0.0.1 chega com outro Host) e, se houver, Origin."""
        porta = self.server.server_address[1]
        permitidos = {f"127.0.0.1:{porta}", f"localhost:{porta}"}
        if (self.headers.get("Host") or "").lower() not in permitidos:
            return False
        origem = self.headers.get("Origin")
        return origem is None or urlparse(origem).netloc.lower() in permitidos

    def do_GET(self):
        if not self._origem_ok():
            return self._send(403, b"host ou origem nao permitidos", "text/plain; charset=utf-8")
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path in ("/", "/index.html"):
                with open(os.path.join(RES, "index.html"), "rb") as fh:
                    return self._send(200, fh.read(), "text/html; charset=utf-8")
            if u.path == "/vendor/echarts.min.js":
                # biblioteca de gráficos embutida (Apache 2.0): o painel não busca nada na internet
                with open(os.path.join(RES, "vendor", "echarts.min.js"), "rb") as fh:
                    return self._send(200, fh.read(), "text/javascript; charset=utf-8")
            if u.path in ("/api/data", "/api/session", "/api/dia", "/api/export") and not READY.is_set():
                feitos, total = STORE.prog
                return self._send(200, json.dumps({"loading": True, "done": feitos, "total": total}).encode(), "application/json")
            if u.path == "/api/data":
                frm = inteiro(q, "from", 0, 0, 1 << 62)
                STORE.scan()
                return self._send(200, dados_json(frm), "application/json")
            if u.path == "/api/session":
                STORE.scan()
                return self._send(200, json.dumps(session_detail(q.get("id", [""])[0])).encode(), "application/json")
            if u.path == "/api/dia":
                dia = q.get("d", [""])[0]
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", dia):
                    raise ParametroInvalido("parametro 'd' deve ser AAAA-MM-DD")
                frm = inteiro(q, "from", 0, 0, 1 << 62)
                STORE.scan()
                return self._send(200, json.dumps(dia_detalhe(dia, frm)).encode(), "application/json")
            if u.path == "/api/pricing":
                return self._send(200, json.dumps(PRICING).encode(), "application/json")
            if u.path == "/api/atualizacao":
                # verificar=1: consulta o GitHub só na primeira vez (abertura do app); verificar=forcar: sempre (botão)
                v = q.get("verificar", [""])[0]
                at = atualizador.ATUALIZADOR
                est = at.verificar(forcar=v == "forcar") if v else at.publico()
                return self._send(200, json.dumps(est).encode(), "application/json")
            if u.path in ("/favicon.ico", "/api/ping"):
                self.send_response(204)
                self.end_headers()
                return
            if u.path == "/api/export":
                dias = inteiro(q, "dias", 30, 0, 3650)
                STORE.scan()
                corpo = json.dumps(export_summary(dias), ensure_ascii=False, indent=1).encode("utf-8")
                nome = f"monitor-tokens-resumo-{datetime.now():%Y-%m-%d}-{dias or 'tudo'}d.json"
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{nome}"')
                self.send_header("Content-Length", str(len(corpo)))
                self.end_headers()
                self.wfile.write(corpo)
                return
        except ParametroInvalido as e:
            return self._send(400, str(e).encode("utf-8"), "text/plain; charset=utf-8")
        except Exception:  # o detalhe (caminhos da máquina) fica no console/log, não na resposta
            import traceback
            traceback.print_exc()
            return self._send(500, "erro interno; o detalhe ficou no log do monitor".encode(), "text/plain; charset=utf-8")
        self._send(404, b"not found", "text/plain")

    def do_POST(self):
        """Ações. Além de Host/Origin, exigem o cabeçalho X-Monitor: um site qualquer não manda cabeçalho próprio
        para outra origem sem uma pré-verificação (CORS) que este servidor não responde."""
        if not self._origem_ok() or self.headers.get("X-Monitor") != "1":
            return self._send(403, b"host ou origem nao permitidos", "text/plain; charset=utf-8")
        u = urlparse(self.path)
        if u.path == "/api/atualizacao":
            return self._send(200, json.dumps(atualizador.ATUALIZADOR.instalar()).encode(), "application/json")
        if u.path == "/api/mostrar":
            try:
                if AO_MOSTRAR:
                    AO_MOSTRAR()
            except Exception as e:
                print(f"ATENÇÃO: não foi possível trazer a janela para a frente ({e!r}).", flush=True)
            self.send_response(204)
            self.end_headers()
            return
        self._send(404, b"not found", "text/plain")


READY = threading.Event()


class ServidorExclusivo(ThreadingHTTPServer):
    """No Windows, o padrão (SO_REUSEADDR) deixa dois painéis ouvirem a mesma porta, e o antigo
    continua respondendo. Aqui a porta fica exclusiva: um segundo painel falha e avisa."""
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def primeira_leitura():
    t0 = time.time()
    try:
        STORE.scan(force=True)
    finally:
        READY.set()
    info = STORE.info()
    print(f"{len(STORE.files)} arquivos em {time.time()-t0:.1f}s", flush=True)
    if info["arquivados"]:
        print(f"{info['arquivados']} arquivos do cache não existem mais no disco; o histórico deles foi mantido.", flush=True)
    for rot in info["pastasAusentes"]:
        print(f"ATENÇÃO: a pasta '{rot}' de pastas.txt não foi encontrada.", flush=True)
    for m in sorted({modelo_base(r["model"]) for r in STORE.snapshot()[0] if not price_for(r["model"])[1]}):
        print(f"ATENÇÃO: modelo sem preço em pricing.json: {m} (o custo dele fica de fora dos totais).", flush=True)


def iniciar_leitura():
    """Primeira leitura do histórico e cotação do dólar, em segundo plano: o painel abre na hora e mostra o progresso."""
    print(f"Lendo {PROJECTS} ... a primeira leitura pode levar de alguns segundos a ~1 min; o painel mostra o progresso.", flush=True)
    threading.Thread(target=primeira_leitura, daemon=True, name="primeira-leitura").start()
    get_fx()


def painel_aberto(port):
    """Responde se já há um monitor servindo nesta porta."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/pricing", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    url = f"http://127.0.0.1:{a.port}/"
    try:
        if painel_aberto(a.port):
            raise OSError("porta em uso")
        srv = ServidorExclusivo(("127.0.0.1", a.port), Handler)
    except OSError:
        print(f"A porta {a.port} já está em uso.", flush=True)
        if painel_aberto(a.port):
            print(f"Já existe um monitor aberto em {url} e ele pode ser uma versão antiga.", flush=True)
            print("Feche a janela preta dele (ou encerre o python.exe) e abra este de novo.", flush=True)
        else:
            print("Outro programa está usando a porta. Use outra:  iniciar.bat --port 8766", flush=True)
        sys.exit(1)
    print("Monitor em", url, "(só local; Ctrl+C para sair)", flush=True)
    iniciar_leitura()
    if not a.no_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        STORE.flush()  # o cache é gravado no máximo a cada minuto: grava o que faltou


if __name__ == "__main__":
    main()
