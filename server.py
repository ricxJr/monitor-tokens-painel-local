#!/usr/bin/env python3
"""Monitor de tokens do Claude Code - lê os transcripts locais e serve um dashboard em 127.0.0.1.

Só biblioteca padrão. Nada sai da máquina. Uso:  python server.py [--port 8765] [--no-browser]
"""
import argparse, base64, bisect, collections, glob, hashlib, json, math, os, re, statistics, struct, sys, threading, time, webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
import socket
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECTS = os.environ.get("CLAUDE_PROJECTS_DIR") or os.path.join(os.path.expanduser("~"), ".claude", "projects")
CACHE_PATH = os.path.join(HERE, ".cache", "cache.json")
CACHE_VERSION = 4
BLOCK_MS = 5 * 3600 * 1000
CHARS_PER_TOKEN = 3.6  # estimativa para tamanho de tool_result (JSON/pt-BR)
IMAGE_TOK = 1500       # imagem cujo tamanho não dá para ler do cabeçalho

with open(os.path.join(HERE, "pricing.json"), encoding="utf-8") as fh:
    PRICING = json.load(fh)


def modelo_base(model):
    """Nome do modelo sem o sufixo de contexto ("[1m]") e sem data ("-20251001"):
    o custo registrado pelo Claude Code usa "claude-opus-5-5[1m]"; as respostas, "claude-opus-5-5"."""
    m = re.sub(r"\[[^\]]*\]$", "", model or "")
    return re.sub(r"-\d{8}$", "", m)


def price_for(model):
    p = PRICING["models"].get(modelo_base(model))
    if p:
        return p, True
    return PRICING["models"][PRICING["fallback"]], False


# ----------------------------------------------------------------------------- parsing
def parse_ts(s):
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)
    except Exception:
        return 0


def new_state():
    return {"size": 0, "off": 0, "recs": {}, "res": {}, "title": None, "cost": None, "cwd": None, "inj": [], "comp": []}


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


class Store:
    def __init__(self):
        self.lock = threading.Lock()
        self.files = {}
        self.last_scan = 0
        self.scan_seconds = 0
        self.prog = [0, 0]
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
        os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
        tmp = CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"v": CACHE_VERSION, "files": self.files}, fh)
        os.replace(tmp, CACHE_PATH)

    def scan(self, force=False):
        with self.lock:
            if not force and time.time() - self.last_scan < 2:
                return
            t0 = time.time()
            changed = False
            seen = set()
            paths = glob.glob(os.path.join(PROJECTS, "**", "*.jsonl"), recursive=True)
            self.prog = [0, len(paths)]
            for n, path in enumerate(paths):
                self.prog[0] = n + 1
                key = os.path.relpath(path, PROJECTS).replace(os.sep, "/")
                seen.add(key)
                path = longo(path)
                try:
                    size = os.path.getsize(path)
                except OSError:
                    continue
                st = self.files.get(key)
                if st and st["size"] == size:
                    continue
                if not st or size < st["off"]:
                    st = new_state()
                    self.files[key] = st
                with open(path, "rb") as fh:
                    fh.seek(st["off"])
                    pos = st["off"]
                    for line in fh:
                        if not line.endswith(b"\n"):
                            break
                        pos += len(line)
                        ingest_line(st, line)
                st["off"], st["size"] = pos, size
                changed = True
            for k in list(self.files):
                if k not in seen:
                    del self.files[k]
                    changed = True
            if changed:
                self._save()
            self.last_scan = time.time()
            self.scan_seconds = self.last_scan - t0

    def snapshot(self):
        with self.lock:
            recs, res, titles, costs, cwds = {}, {}, {}, {}, {}
            for key, st in self.files.items():
                for mid, r in st["recs"].items():
                    if mid not in recs:
                        recs[mid] = r
                    else:
                        o = recs[mid]
                        seen = {t[0] for t in o["tools"]}
                        o["tools"] = o["tools"] + [t for t in r["tools"] if t[0] not in seen]
                res.update(st["res"])
                sid = key.split("/")[1].split(".")[0] if key.count("/") >= 1 else key
                if st["title"]:
                    titles[sid] = st["title"]
                if st["cost"]:
                    if sid not in costs or st["cost"]["total"] >= costs[sid]["total"]:
                        costs[sid] = st["cost"]
                if st["cwd"]:
                    cwds.setdefault(sid, st["cwd"])
            self._extras = (sorted({tuple(x) for st in self.files.values() for x in st.get("inj", [])}),
                            sorted({tuple(x) for st in self.files.values() for x in st.get("comp", [])}))
            return list(recs.values()), res, titles, costs, cwds, len(self.files)


STORE = Store()


# ----------------------------------------------------------------------------- aggregation
def msg_cost(r):
    p, _ = price_for(r["model"])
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
    import urllib.request
    from datetime import timedelta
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


def get_fx():
    if _FX["v"] and time.time() - _FX["t"] < 1800:
        return _FX["v"]
    try:
        v = _fetch_ptax()
        os.makedirs(os.path.dirname(FX_PATH), exist_ok=True)
        with open(FX_PATH, "w", encoding="utf-8") as fh:
            json.dump(v, fh)
    except Exception as e:  # sem rede: usa a última cotação gravada, marcada como defasada
        try:
            with open(FX_PATH, encoding="utf-8") as fh:
                v = json.load(fh)
            v["stale"] = True
        except Exception:
            v = None
        _FX["t"] = time.time() - 1500  # tenta de novo em ~5 min
        _FX["v"] = v
        return v
    _FX["t"], _FX["v"] = time.time(), v
    return v



VERSAO_MINIMA = (2, 1, 334)  # abaixo disso o Opus 5.5 não compacta em ~367k e a sessão cresce até 1M
ROTULO_EN = {"claude-vscode": "VS Code", "claude-desktop": "Desktop", "cli": "Terminal", "sdk-cli": "SDK / claude -p"}
JANELA_AVISO_MS = 14 * 86400000  # só avisa versão antiga de interface usada nos últimos 14 dias


def _vtuple(v):
    try:
        return tuple(int(x) for x in str(v).split(".")[:3])
    except ValueError:
        return None


def env_info(recs):
    """Versão mais recente do Claude Code vista em cada interface (VS Code, Desktop, terminal)."""
    ult = {}
    for r in recs:
        if r.get("v") and r["ts"] and (r.get("en") not in ult or r["ts"] > ult[r.get("en")]["ts"]):
            ult[r.get("en")] = {"ts": r["ts"], "v": r["v"]}
    out = []
    for en, e in sorted(ult.items(), key=lambda kv: -kv[1]["ts"]):
        t = _vtuple(e["v"])
        out.append({"interface": ROTULO_EN.get(en, en or "?"), "versao": e["v"], "ultimoUso": e["ts"],
                    "antiga": bool(t and t < VERSAO_MINIMA and time.time() * 1000 - e["ts"] < JANELA_AVISO_MS)})
    return {"interfaces": out, "minima": ".".join(map(str, VERSAO_MINIMA))}


CAL_RATIOS = [(o, c, 1.25, w) for o in (4, 5, 6) for c in (0.05, 0.1, 0.2) for w in (1.6, 2, 2.5)]
FIELDS = ("in", "out", "cr", "w5", "w1")
CAL_TOLERANCIA = 0.03


def _erros(rows, p):
    e = sorted(abs((r[0] * p[0] + r[1] * p[1] + r[2] * p[2] + r[3] * p[3] + r[4] * p[4]) / 1e6 - r[5]) / r[5] for r in rows)
    return e[len(e) // 2], e[int(len(e) * 0.9)]


def calibracao_sessoes(costs):
    """Confere a tabela de preços sessão a sessão contra o custo gravado pelo Claude Code.
    Só relatório: nunca grava no pricing.json. Sessões sem a divisão cache 5m/1h ficam de fora."""
    rows = collections.defaultdict(list)
    for c in costs.values():
        for m, u in c["models"].items():
            if "cacheCreationEphemeral1hInputTokens" in u and u.get("costUSD", 0) > 0.005:
                rows[modelo_base(m)].append((u.get("inputTokens", 0), u.get("outputTokens", 0), u.get("cacheReadInputTokens", 0),
                                             u.get("cacheCreationEphemeral5mInputTokens", 0), u.get("cacheCreationEphemeral1hInputTokens", 0), u["costUSD"]))
    out = {}
    for m, rs in rows.items():
        cur = PRICING["models"].get(m)
        e = {"amostras": len(rs)}
        if cur:
            e["erroMediano"], e["erroP90"] = _erros(rs, [cur[k] for k in FIELDS])
        if len(rs) >= 5 and sum(r[5] for r in rs) >= 0.1:
            best = None
            for o, c, w5, w1 in CAL_RATIOS:
                base = sum(r[5] for r in rs) / sum(r[0] + o * r[1] + c * r[2] + w5 * r[3] + w1 * r[4] for r in rs) * 1e6
                pr = [round(base, 4), round(base * o, 4), round(base * c, 4), round(base * w5, 4), round(base * w1, 4)]
                med, p90 = _erros(rs, pr)
                if best is None or p90 < best[0]:
                    best = (p90, med, pr)
            e["sugerido"] = dict(zip(FIELDS, best[2]))
            e["sugeridoMediano"], e["sugeridoP90"] = best[1], best[0]
        if not cur:
            e["situacao"] = "sem preço"
        elif "erroMediano" not in e:
            e["situacao"] = "sem dados"
        elif e["erroMediano"] <= CAL_TOLERANCIA:
            e["situacao"] = "ok"
        else:
            e["situacao"] = "divergente"
        out[m] = e
    return out


def aggregate(frm=0, to=None):
    recs, res, titles, costs, cwds, nfiles = STORE.snapshot()
    inj, comp = STORE._extras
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
    active = None
    if blocks:
        b = blocks[-1]
        if now < b["end"] and now - b["last"] < BLOCK_MS:
            el = max(now - b["first"], 60000) / 60000
            recent = [r for r in all_sorted if r["ts"] >= now - 3600000 and r["ts"] >= b["start"]]
            rc = sum(cost_of[r["id"]][0] for r in recent)
            rt = sum(r["i"] + r["o"] + r["cr"] + r["w5"] + r["w1"] for r in recent)
            rem = max(b["end"] - now, 0) / 60000
            active = dict(b, elapsedMin=el, remainingMin=rem, burnCostPerMin=b["cost"] / el, burnTokPerMin=b["tok"] / el,
                          recentCostPerMin=rc / 60, recentTokPerMin=rt / 60,
                          projCost=b["cost"] + (rc / 60) * rem, projTok=b["tok"] + (rt / 60) * rem)
    peak = max(blocks, key=lambda b: b["cost"], default=None)
    blocks_out = [dict(b) for b in blocks[-40:]]

    # séries horárias (UTC; o cliente agrupa no fuso local) -------------------------------
    hourly = {}
    for r in all_sorted:
        h = r["ts"] // 3600000
        e = hourly.setdefault(h, [0.0, 0, 0])
        e[0] += cost_of[r["id"]][0]
        e[1] += r["i"] + r["o"] + r["cr"] + r["w5"] + r["w1"]
        e[2] += 1

    # recorte por intervalo ---------------------------------------------------------------
    sel = [r for r in all_sorted if frm <= r["ts"] < to]
    faixas = {n: {"faixa": n, "msgs": 0, "cost": 0.0} for _, _, n in FAIXAS_CTX}
    tot = collections.Counter()
    kind_cost = collections.Counter()
    by_model, by_proj, by_sess, by_skill, by_agent, by_entry, by_eff = (collections.defaultdict(lambda: collections.Counter()) for _ in range(7))
    sess_meta = {}
    expensive = []
    for r in sel:
        c, parts = cost_of[r["id"]]
        ctx = r["i"] + r["cr"] + r["w5"] + r["w1"]
        for k in ("i", "o", "th", "cr", "w5", "w1"):
            tot[k] += r[k]
        for k, v in parts.items():
            kind_cost[k] += v
        tot["cost"] += c
        tot["msgs"] += 1
        f = faixas[faixa_ctx(ctx)]
        f["msgs"] += 1; f["cost"] += c
        proj = project_label(r["cwd"] or cwds.get(r["sid"]))
        for d, key in ((by_model, r["model"]), (by_proj, proj), (by_sess, r["sid"]), (by_entry, r["en"] or "?"), (by_eff, r["ef"] or "?")):
            e = d[key]
            e["cost"] += c; e["msgs"] += 1; e["out"] += r["o"]; e["cr"] += r["cr"]; e["inp"] += r["i"] + r["w5"] + r["w1"]
        sm = sess_meta.setdefault(r["sid"], {"first": r["ts"], "last": r["ts"], "proj": proj, "maxctx": 0, "sub": 0.0})
        sm["first"] = min(sm["first"], r["ts"]); sm["last"] = max(sm["last"], r["ts"]); sm["maxctx"] = max(sm["maxctx"], ctx)
        if r["ag"]:
            sm["sub"] += c
        if r["sk"]:
            e = by_skill[r["sk"]]
            e["cost"] += c; e["msgs"] += 1; e["out"] += r["o"]; e["tok"] += ctx + r["o"]
        if r["ag"]:
            e = by_agent[(r["agt"] or "?")]
            e["cost"] += c; e["msgs"] += 1; e["out"] += r["o"]; e["tok"] += ctx + r["o"]
            e.setdefault("ids", set()) if False else None
        expensive.append((c, r, ctx))
    agent_runs = collections.defaultdict(set)
    for r in sel:
        if r["ag"]:
            agent_runs[r["agt"] or "?"].add(r["ag"])

    # ferramentas / MCP: peso no contexto -------------------------------------------------
    tools = collections.defaultdict(lambda: {"calls": 0, "chars": 0, "errors": 0, "carry": 0.0, "write": 0.0, "turns": 0, "imgs": 0})
    imgs = collections.defaultdict(lambda: {"n": 0, "tok": 0, "cost": 0.0})
    relidos = collections.defaultdict(lambda: {"n": 0, "tok": 0.0, "cost": 0.0, "label": ""})
    skill_calls, agent_calls = collections.Counter(), collections.Counter()
    threads = build_threads(recs)
    for (sid, ag), msgs in threads.items():
        for s0, s1 in segments(msgs):
            seg = msgs[s0:s1]
            use1h = sum(x["w1"] for x in seg) > sum(x["w5"] for x in seg)
            vistos = {}
            for j, r in enumerate(seg):
                dentro = frm <= r["ts"] < to
                p, _ = price_for(r["model"])
                after = len(seg) - 1 - j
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
                        skill_calls[extra] += 1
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
                        if len(rr) > 2 and rr[2]:
                            t["imgs"] += rr[2]
                            im = imgs[(fam, tname)]
                            im["n"] += rr[2]; im["tok"] += rr[3]; im["cost"] += (cw + cc) * rr[3] * CHARS_PER_TOKEN / rr[0]
                        if relido and rr[0] >= 1000:
                            e = relidos[relido]
                            e["n"] += 1; e["tok"] += tok; e["cost"] += cw + cc; e["label"] = tt[4]
    tool_rows = []
    for (fam, tname), t in tools.items():
        tok = t["chars"] / CHARS_PER_TOKEN
        tool_rows.append({"family": fam, "tool": tname, "calls": t["calls"], "resultTok": tok,
                          "avgTok": tok / t["calls"] if t["calls"] else 0, "errors": t["errors"],
                          "avgTurns": t["turns"] / t["calls"] if t["calls"] else 0, "imgs": t["imgs"],
                          "ctxCost": t["carry"] + t["write"]})
    fam_rows = {}
    for t in tool_rows:
        f = fam_rows.setdefault(t["family"], {"family": t["family"], "calls": 0, "resultTok": 0.0, "ctxCost": 0.0, "tools": 0})
        f["calls"] += t["calls"]; f["resultTok"] += t["resultTok"]; f["ctxCost"] += t["ctxCost"]; f["tools"] += 1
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
    rw_sess = collections.defaultdict(lambda: {"n": 0, "cost": 0.0, "maxCtx": 0})
    rw_eventos = []
    paradas = []
    for (sid, ag), msgs in threads.items():
        inicios = {s0 for s0, _ in segments(msgs)[1:]}
        for j in range(1, len(msgs)):
            r = msgs[j]
            if not (frm <= r["ts"] < to) or not regravou(r):
                continue
            p, _ = price_for(r["model"])
            custo = (r["w1"] * p["w1"] + r["w5"] * p["w5"]) / 1e6
            gap = (r["ts"] - msgs[j - 1]["ts"]) / 60000
            causa = causa_regravacao(gap, j in inicios)
            ctx = r["i"] + r["cr"] + r["w5"] + r["w1"]
            e = rw_causa[causa]; e["n"] += 1; e["cost"] += custo; e["tok"] += r["w5"] + r["w1"]
            if not causa.startswith("sem pausa") and causa != "compactação":
                s = rw_sess[sid]; s["n"] += 1; s["cost"] += custo; s["maxCtx"] = max(s["maxCtx"], ctx)
            rw_eventos.append((custo, r["ts"], sid, ctx, gap, causa))
        # sessão parada: só a conversa principal, contexto grande, não limpa, até 7 dias parada
        if ag or not msgs:
            continue
        ult = msgs[-1]
        ctx_volta = ult["i"] + ult["cr"] + ult["w5"] + ult["w1"] + ult["o"]
        parada_min = (now - ult["ts"]) / 60000
        limpa = any(t[1] and t[1].endswith("clear_session") for x in msgs[-3:] for t in x["tools"])
        if ctx_volta < 100000 or parada_min > 7 * 24 * 60 or limpa:
            continue
        ttl = 60 if any(x["w1"] for x in msgs[-20:]) else 5
        p, _ = price_for(ult["model"])
        paradas.append({"id": sid, "title": titles.get(sid) or sid[:8], "project": project_label(cwds.get(sid)),
                        "last": ult["ts"], "paradaMin": parada_min, "ctx": ctx_volta, "ttl": ttl,
                        "quente": parada_min < ttl, "minRestantes": max(ttl - parada_min, 0),
                        "custoVolta": ctx_volta * (p["w1"] if ttl == 60 else p["w5"]) / 1e6})
    paradas.sort(key=lambda x: (not x["quente"], -x["custoVolta"]))
    rw_total = {"n": sum(e["n"] for e in rw_causa.values()), "cost": sum(e["cost"] for e in rw_causa.values())}
    rw_eventos.sort(reverse=True)
    regravacoes = {
        "total": rw_total,
        "porCausa": [e for e in rw_causa.values() if e["n"]],
        "porSessao": sorted(({"id": s, "title": titles.get(s) or s[:8], "project": project_label(cwds.get(s)), **v}
                             for s, v in rw_sess.items()), key=lambda x: -x["cost"])[:15],
        "maiores": [{"cost": c, "ts": ts, "id": s, "title": titles.get(s) or s[:8], "ctx": ctx, "gapMin": g, "causa": ca}
                    for c, ts, s, ctx, g, ca in rw_eventos[:15]],
    }

    # releituras (item 6) ---------------------------------------------------------------------
    rel_tool = collections.defaultdict(lambda: {"n": 0, "tok": 0.0, "cost": 0.0})
    rel_rows = []
    for (s, n, _), v in relidos.items():
        fam, tname = tool_group(n)
        e = rel_tool[(fam, tname)]; e["n"] += v["n"]; e["tok"] += v["tok"]; e["cost"] += v["cost"]
        rel_rows.append({"id": s, "title": titles.get(s) or s[:8], "family": fam, "tool": tname, **v})
    rel_rows.sort(key=lambda x: -x["cost"])
    releituras = {"total": {k: sum(v[k] for v in rel_tool.values()) for k in ("n", "tok", "cost")},
                  "porFerramenta": sorted(({"family": f, "tool": t, **v} for (f, t), v in rel_tool.items()), key=lambda x: -x["cost"])[:20],
                  "maiores": rel_rows[:25]}

    # o que entra no contexto fora das ferramentas (item 7) e imagens coladas (item 5) -------
    pos_thread = {}
    for kt, msgs in threads.items():
        ends, u1s = [0] * len(msgs), [False] * len(msgs)
        for s0, s1 in segments(msgs):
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
        p, _ = price_for(threads[(sid, ag or "")][j]["model"])
        return tok * (p["w1"] if u1s[j] else p["w5"]) / 1e6 + tok * (ends[j] - j - 1) * p["cr"] / 1e6

    inj_cat = collections.defaultdict(lambda: {"n": 0, "tok": 0.0, "cost": 0.0})
    inj_nome = collections.defaultdict(lambda: {"n": 0, "tok": 0.0, "cost": 0.0})
    coladas = {"n": 0, "tok": 0, "cost": 0.0}
    for ts, sid, ag, cat, nome, chars, ni, it in inj:
        tok = chars / CHARS_PER_TOKEN
        c = custo_contexto(sid, ag, ts, tok)
        if c is None:
            continue
        e = inj_cat[cat]; e["n"] += 1; e["tok"] += tok; e["cost"] += c
        if nome:
            e = inj_nome[(cat, nome)]; e["n"] += 1; e["tok"] += tok; e["cost"] += c
        if ni:
            coladas["n"] += ni; coladas["tok"] += it; coladas["cost"] += c * it * CHARS_PER_TOKEN / chars
    injetado = {"total": {k: sum(v[k] for v in inj_cat.values()) for k in ("n", "tok", "cost")},
                "porCategoria": sorted(({"cat": k, **v} for k, v in inj_cat.items()), key=lambda x: -x["cost"]),
                "porNome": sorted(({"cat": c, "nome": n, **v} for (c, n), v in inj_nome.items()), key=lambda x: -x["cost"])[:30]}
    img_rows = sorted(({"origem": (f + " · " if f != "(nativas)" else "") + t, **v} for (f, t), v in imgs.items()), key=lambda x: -x["cost"])
    if coladas["n"]:
        img_rows.append({"origem": "coladas na conversa", **coladas})
        img_rows.sort(key=lambda x: -x["cost"])
    imagens = {"total": {k: sum(v[k] for v in img_rows) for k in ("n", "tok", "cost")}, "porOrigem": img_rows[:20]}

    # piso fixo: contexto da 1ª resposta de cada conversa (item 8) -----------------------------
    piso_dia, piso_origem, piso_sub = (collections.defaultdict(list) for _ in range(3))
    for (sid, ag), msgs in threads.items():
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
    for e in comp_tot.values():
        e["preMedio"], e["postMedio"] = e.pop("pre") / e["n"], e.pop("post") / e["n"]
    compactacoes = {"porGatilho": sorted(comp_tot.values(), key=lambda x: -x["n"]), "lista": comp_rows[:40]}

    # sessões -------------------------------------------------------------------------------
    def sess_row(sid, e):
        m = sess_meta[sid]
        return {"id": sid, "title": titles.get(sid) or sid[:8], "project": m["proj"], "first": m["first"], "last": m["last"],
                "cost": e["cost"], "msgs": e["msgs"], "out": e["out"], "maxCtx": m["maxctx"], "subCost": m["sub"],
                "cacheShare": e["cr"] / (e["cr"] + e["inp"]) if (e["cr"] + e["inp"]) else 0}
    sess_rows = sorted((sess_row(s, e) for s, e in by_sess.items()), key=lambda x: -x["cost"])

    def plain(d, extra=None):
        out = []
        for k, e in d.items():
            row = {"key": k, **{kk: vv for kk, vv in e.items() if isinstance(vv, (int, float))}}
            if extra:
                row.update(extra(k))
            out.append(row)
        return sorted(out, key=lambda x: -x.get("cost", 0))

    skills = plain(by_skill, lambda k: {"invocations": skill_calls.get(k, 0)})
    for k, n in skill_calls.items():
        if k not in by_skill:
            skills.append({"key": k, "cost": 0, "msgs": 0, "out": 0, "tok": 0, "invocations": n})
    agents = plain(by_agent, lambda k: {"runs": len(agent_runs.get(k, ())), "calls": agent_calls.get(k, 0)})

    expensive.sort(key=lambda x: -x[0])
    exp_rows = [{"ts": r["ts"], "cost": c, "ctx": ctx, "out": r["o"], "model": r["model"], "sid": r["sid"], "rw": regravou(r),
                 "title": titles.get(r["sid"]) or r["sid"][:8], "tools": [t[1] for t in r["tools"]][:4], "sub": bool(r["ag"])}
                for c, r, ctx in expensive[:15]]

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
    for m, e in calibracao_sessoes(costs).items():
        calib[m].update(e)

    cache_den = tot["cr"] + tot["i"] + tot["w5"] + tot["w1"]
    return {
        "generatedAt": now, "range": [frm, to], "files": nfiles, "messages": len(recs), "scanSeconds": STORE.scan_seconds,
        "unknownModels": unknown_models, "charsPerToken": CHARS_PER_TOKEN,
        "totals": dict(tot), "costByKind": dict(kind_cost), "cacheHit": tot["cr"] / cache_den if cache_den else 0,
        "byModel": plain(by_model), "byProject": plain(by_proj), "byEntry": plain(by_entry), "byEffort": plain(by_eff),
        "sessions": sess_rows[:200], "sessionCount": len(sess_rows), "skills": skills, "agents": agents,
        "tools": sorted(tool_rows, key=lambda x: -x["ctxCost"])[:120], "families": sorted(fam_rows.values(), key=lambda x: -x["ctxCost"]),
        "blocks": blocks_out, "activeBlock": active, "peakBlock": peak, "hourly": {str(k): v for k, v in hourly.items()},
        "expensive": exp_rows, "calibration": [dict(model=m, **v) for m, v in calib.items()],
        "faixasContexto": [faixas[n] for _, _, n in FAIXAS_CTX], "regravacoes": regravacoes, "sessoesParadas": paradas,
        "releituras": releituras, "injetado": injetado, "imagens": imagens, "piso": piso, "compactacoes": compactacoes,
        "pricing": PRICING["models"], "pricingNotes": PRICING.get("notes", {}), "env": env_info(recs), "fx": get_fx(),
    }


def session_detail(sid):
    recs, res, titles, costs, cwds, _ = STORE.snapshot()
    msgs = sorted((r for r in recs if r["sid"] == sid), key=lambda r: r["ts"])
    main = [r for r in msgs if not r["ag"]]
    turns, cum = [], 0.0
    prev = 0
    for r in msgs:
        c, _ = msg_cost(r)
        cum += c
        ctx = r["i"] + r["cr"] + r["w5"] + r["w1"]
        comp = bool(not r["ag"] and prev > 20000 and ctx < 0.6 * prev)
        if not r["ag"]:
            prev = ctx
        big = sorted(((res.get(t[0], [0, 0])[0] / CHARS_PER_TOKEN, t[1]) for t in r["tools"]), reverse=True)[:2]
        turns.append({"ts": r["ts"], "ctx": ctx, "out": r["o"], "cost": c, "cum": cum, "sub": bool(r["ag"]), "compact": comp,
                      "rw": bool(turns) and regravou(r),
                      "tools": [t[1] for t in r["tools"]][:3], "bigResult": [[round(a), b] for a, b in big if a > 0]})
    return {"id": sid, "title": titles.get(sid) or sid[:8], "project": project_label(cwds.get(sid)), "turns": turns, "mainTurns": len(main)}


def export_summary(days=30):
    """Resumo para compartilhar: só números agregados. Sem títulos de sessão, nomes de projeto,
    caminhos, ids de sessão ou conteúdo de mensagens."""
    now = int(time.time() * 1000)
    d = aggregate(now - days * 864e5 if days else 0)
    keep = ("totals", "costByKind", "cacheHit", "byModel", "byEntry", "byEffort", "skills", "agents", "tools", "families",
            "blocks", "activeBlock", "peakBlock", "calibration", "pricing", "pricingNotes", "unknownModels",
            "charsPerToken", "messages", "range", "sessionCount")
    out = {k: d[k] for k in keep}
    out["schema"] = 1
    out["generatedAt"] = now
    out["periodDays"] = days
    cut = (now - 120 * 864e5) // 3600000
    out["hourly"] = {k: v for k, v in d["hourly"].items() if int(k) >= cut}
    out["sessions"] = [{"n": i + 1, "first": s["first"], "last": s["last"], "cost": s["cost"], "msgs": s["msgs"],
                        "out": s["out"], "maxCtx": s["maxCtx"], "cacheShare": s["cacheShare"], "subCost": s["subCost"]}
                       for i, s in enumerate(d["sessions"][:100])]
    out["byProject"] = [{"cost": p["cost"], "msgs": p["msgs"]} for p in d["byProject"][:20]]
    out["expensive"] = [{k: e[k] for k in ("ts", "cost", "ctx", "out", "model", "tools", "sub", "rw")} for e in d["expensive"][:10]]
    # desperdício: só números (sem título, projeto ou id de sessão)
    rg = d["regravacoes"]
    out["faixasContexto"] = d["faixasContexto"]
    out["regravacoes"] = {"total": rg["total"], "porCausa": rg["porCausa"],
                          "porSessao": [{k: s[k] for k in ("n", "cost", "maxCtx")} for s in rg["porSessao"]],
                          "maiores": [{k: e[k] for k in ("cost", "ts", "ctx", "gapMin", "causa")} for e in rg["maiores"]]}
    out["sessoesParadas"] = [{k: s[k] for k in ("paradaMin", "ctx", "ttl", "quente", "custoVolta")} for s in d["sessoesParadas"]]
    rl = d["releituras"]
    out["releituras"] = {"total": rl["total"], "porFerramenta": rl["porFerramenta"]}
    ij = d["injetado"]
    out["injetado"] = {"total": ij["total"], "porCategoria": ij["porCategoria"],
                       "porNome": [x for x in ij["porNome"] if x["cat"] in ("Texto de skill carregada", "Saída de hooks")]}
    out["imagens"] = d["imagens"]
    out["piso"] = d["piso"]
    out["compactacoes"] = {"porGatilho": d["compactacoes"]["porGatilho"],
                           "lista": [{k: c[k] for k in ("ts", "sub", "trigger", "pre", "post")} for c in d["compactacoes"]["lista"]]}
    for a in out["activeBlock"], out["peakBlock"]:
        if a:
            a.pop("models", None)
    for b in out["blocks"]:
        b.pop("models", None)
    return out


# ----------------------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path in ("/", "/index.html"):
                with open(os.path.join(HERE, "index.html"), "rb") as fh:
                    return self._send(200, fh.read(), "text/html; charset=utf-8")
            if u.path in ("/api/data", "/api/session", "/api/export") and not READY.is_set():
                feitos, total = STORE.prog
                return self._send(200, json.dumps({"loading": True, "done": feitos, "total": total}).encode(), "application/json")
            if u.path == "/api/data":
                STORE.scan()
                frm = int(q.get("from", ["0"])[0])
                return self._send(200, json.dumps(aggregate(frm)).encode(), "application/json")
            if u.path == "/api/session":
                STORE.scan()
                return self._send(200, json.dumps(session_detail(q.get("id", [""])[0])).encode(), "application/json")
            if u.path == "/api/pricing":
                return self._send(200, json.dumps(PRICING).encode(), "application/json")
            if u.path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            if u.path == "/api/export":
                STORE.scan()
                dias = int(q.get("dias", ["30"])[0])
                corpo = json.dumps(export_summary(dias), ensure_ascii=False, indent=1).encode("utf-8")
                nome = f"monitor-tokens-resumo-{datetime.now():%Y-%m-%d}-{dias or 'tudo'}d.json"
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{nome}"')
                self.send_header("Content-Length", str(len(corpo)))
                self.end_headers()
                self.wfile.write(corpo)
                return
        except Exception as e:  # noqa
            import traceback
            return self._send(500, traceback.format_exc().encode(), "text/plain; charset=utf-8")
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
    print(f"Lendo {PROJECTS} ... a primeira leitura pode levar ~1 min; o painel mostra o progresso.", flush=True)

    def primeira_leitura():
        t0 = time.time()
        try:
            STORE.scan(force=True)
        finally:
            READY.set()
        print(f"{len(STORE.files)} arquivos em {time.time()-t0:.1f}s", flush=True)
        for e in env_info(STORE.snapshot()[0])["interfaces"]:
            if e["antiga"]:
                print(f"ATENÇÃO: {e['interface']} na versão {e['versao']} (mínima recomendada {env_info([])['minima']}).", flush=True)

    threading.Thread(target=primeira_leitura, daemon=True).start()
    if not a.no_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
