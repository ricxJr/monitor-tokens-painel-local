"""Atualização do executável pelas releases do GitHub. Só biblioteca padrão.

A verificação roda quando o app abre (uma vez) e quando a pessoa clica em "Verificar atualização"; nunca no
intervalo do painel. Há atualização quando a última release publicada tem uma versão DIFERENTE da que está rodando
e já tem o monitor-tokens.exe anexado (o CI leva alguns minutos para anexar depois que a release é publicada).

A troca, no Windows: um .exe em execução não pode ser sobrescrito, mas pode ser renomeado. O novo é baixado ao lado
(<exe>.novo), o atual vira <exe>.antigo, o novo assume o nome original e é aberto; este processo fecha e o novo
apaga o .antigo ao iniciar. Se o statusline-captura.exe estiver na mesma pasta, vem junto.

Única chamada de rede: a API pública de releases do GitHub e o download do arquivo. Não envia dado do usuário.
"""
import glob, hashlib, json, os, subprocess, sys, threading, time, urllib.error, urllib.request

REPO = "ricxJr/monitor-tokens-painel-local"
# MONITOR_TOKENS_RELEASE_URL: só para teste (aponta para um JSON no formato da API de releases)
URL_ULTIMA = os.environ.get("MONITOR_TOKENS_RELEASE_URL") or f"https://api.github.com/repos/{REPO}/releases/latest"
ASSET_APP = "monitor-tokens.exe"
ASSET_STATUS = "statusline-captura.exe"

FROZEN = bool(getattr(sys, "frozen", False))
PASTA = os.path.dirname(sys.executable) if FROZEN else os.path.dirname(os.path.abspath(__file__))
RES = getattr(sys, "_MEIPASS", PASTA)
EXE = sys.executable if FROZEN else None


def _ler_versao():
    """A versão vem do build (build.py grava versao.txt a partir da tag da release); fora dele é 'dev'.
    MONITOR_TOKENS_VERSAO simula uma versão (teste da tela no modo Python)."""
    v = os.environ.get("MONITOR_TOKENS_VERSAO")
    if not v:
        try:
            with open(os.path.join(RES, "versao.txt"), encoding="utf-8") as fh:
                v = fh.read()
        except OSError:
            v = ""
    return norm(v) or "dev"


def norm(v):
    return str(v or "").strip().lstrip("vV")


VERSAO = _ler_versao()
# só o executável de uma release se troca sozinho: rodando pelo Python (ou num build local 'dev') não há o que trocar
TROCAVEL = FROZEN and os.name == "nt" and VERSAO != "dev"
VERIFICAVEL = VERSAO != "dev"
UA = f"monitor-tokens/{VERSAO}"
FASES_OCUPADAS = ("baixando", "instalando", "reiniciando")


class ErroAtualizacao(Exception):
    pass


def _msg_erro(e):
    if isinstance(e, ErroAtualizacao):
        return str(e)
    if isinstance(e, urllib.error.HTTPError):
        if e.code == 404:
            return "release não encontrada no GitHub (o repositório precisa ser público)"
        if e.code in (403, 429):
            return "o GitHub limitou as consultas deste computador; tente de novo em alguns minutos"
        return f"o GitHub respondeu {e.code}"
    if isinstance(e, PermissionError):
        return "sem permissão para gravar na pasta do programa; mova o monitor-tokens.exe para uma pasta sua"
    if isinstance(e, (TimeoutError, OSError)) and "timed out" in str(e):
        return "o GitHub demorou a responder"
    if isinstance(e, urllib.error.URLError):
        return "sem conexão com o GitHub"
    return f"{e.__class__.__name__}: {e}"


def _get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def _asset(a):
    return {"url": a.get("browser_download_url"), "size": int(a.get("size") or 0), "digest": a.get("digest") or ""}


def _apagar(p):
    try:
        os.remove(p)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def limpar_restos():
    """Apaga o .antigo e o .novo deixados pela última atualização. O processo antigo pode ainda estar terminando:
    tenta por alguns segundos e desiste em silêncio (a próxima abertura tenta de novo)."""
    if not FROZEN:
        return
    nomes = {os.path.basename(EXE), ASSET_STATUS}
    restos = [p for n in nomes for suf in (".antigo*", ".novo") for p in glob.glob(os.path.join(PASTA, glob.escape(n) + suf))]
    for _ in range(20):
        restos = [p for p in restos if not _apagar(p)]
        if not restos:
            return
        time.sleep(0.5)


class Atualizador:
    def __init__(self):
        self.lock = threading.Lock()
        self._verificando = threading.Lock()
        self._verificado = False
        self._assets = {}
        self.ao_reiniciar = None   # o app registra como fechar a janela; sem ele, o processo sai direto
        self.estado = {"atual": VERSAO, "verificavel": VERIFICAVEL, "trocavel": TROCAVEL, "fase": "ocioso",
                       "verificadoEm": None, "ultima": None, "disponivel": False, "pendente": False,
                       "url": None, "publicada": None, "erro": None, "progresso": [0, 0]}

    def publico(self):
        with self.lock:
            return dict(self.estado, progresso=list(self.estado["progresso"]))

    def _set(self, **kw):
        with self.lock:
            self.estado.update(kw)

    def verificar(self, forcar=False):
        """Consulta a última release. Sem forcar, só a primeira chamada do processo vai ao GitHub (a abertura do app);
        as outras devolvem o resultado guardado. Duas chamadas juntas não consultam duas vezes."""
        if not VERIFICAVEL:
            return self.publico()
        with self._verificando:
            with self.lock:
                if self.estado["fase"] in FASES_OCUPADAS or (self._verificado and not forcar):
                    return dict(self.estado, progresso=list(self.estado["progresso"]))
                self.estado.update(fase="verificando", erro=None)
            try:
                rel = _get_json(URL_ULTIMA)
                ultima = norm(rel.get("tag_name"))
                assets = {a.get("name"): _asset(a) for a in rel.get("assets") or [] if a.get("state", "uploaded") == "uploaded"}
                diferente = bool(ultima) and ultima != VERSAO
                with self.lock:
                    self._assets = assets
                    self.estado.update(ultima=ultima or None, url=rel.get("html_url"), publicada=rel.get("published_at"),
                                       disponivel=diferente and ASSET_APP in assets, pendente=diferente and ASSET_APP not in assets)
            except Exception as e:
                self._set(erro=_msg_erro(e))
            with self.lock:
                self._verificado = True
                self.estado.update(fase="ocioso", verificadoEm=int(time.time() * 1000))
                return dict(self.estado, progresso=list(self.estado["progresso"]))

    def instalar(self):
        """Começa a atualização em segundo plano e devolve o estado; o painel acompanha pela fase e pelo progresso."""
        with self.lock:
            ok = TROCAVEL and self.estado["disponivel"] and self.estado["fase"] not in FASES_OCUPADAS + ("verificando",)
            if ok:
                self.estado.update(fase="baixando", erro=None, progresso=[0, 0])
            elif not TROCAVEL:
                self.estado["erro"] = "só o executável de uma release se atualiza sozinho"
        if ok:
            threading.Thread(target=self._instalar, daemon=True, name="atualizacao").start()
        return self.publico()

    def _instalar(self):
        novos = []
        try:
            with self.lock:
                assets = dict(self._assets)
            alvos = [(assets[ASSET_APP], EXE)]
            status = os.path.join(PASTA, ASSET_STATUS)
            if ASSET_STATUS in assets and os.path.isfile(status):
                alvos.append((assets[ASSET_STATUS], status))
            total = sum(a["size"] for a, _ in alvos)
            self._set(progresso=[0, total])
            feito = 0
            for asset, destino in alvos:
                novo = destino + ".novo"
                novos.append((novo, destino))
                feito = self._baixar(asset, novo, feito)
            self._set(fase="instalando")
            for i, (novo, destino) in enumerate(novos):
                try:
                    _trocar(novo, destino)
                except OSError as e:
                    if i == 0:
                        raise ErroAtualizacao(f"não foi possível substituir o programa ({e.strerror or e})")
                    print(f"ATENÇÃO: {os.path.basename(destino)} não foi atualizado ({e}).", flush=True)
            self._set(fase="reiniciando")
            print(f"Atualizado para {self.estado['ultima']}; reabrindo.", flush=True)
            _reabrir()
            time.sleep(1.2)  # o painel mostra "reabrindo" antes de a janela fechar
            cb = self.ao_reiniciar
            if cb:
                cb()
            else:
                os._exit(0)
        except Exception as e:
            for novo, _ in novos:
                _apagar(novo)
            print(f"ATENÇÃO: a atualização falhou: {e!r}", flush=True)
            self._set(fase="falhou", erro=_msg_erro(e))

    def _baixar(self, asset, destino, feito):
        req = urllib.request.Request(asset["url"], headers={"User-Agent": UA, "Accept": "application/octet-stream"})
        h, n = hashlib.sha256(), 0
        with urllib.request.urlopen(req, timeout=30) as r, open(destino, "wb") as fh:
            while True:
                bloco = r.read(256 * 1024)
                if not bloco:
                    break
                fh.write(bloco)
                h.update(bloco)
                n += len(bloco)
                with self.lock:
                    self.estado["progresso"][0] = feito + n
        if asset["size"] and n != asset["size"]:
            raise ErroAtualizacao("o download veio incompleto; tente de novo")
        if asset["digest"].startswith("sha256:") and h.hexdigest() != asset["digest"][7:].lower():
            raise ErroAtualizacao("o arquivo baixado não confere com o da release (sha256)")
        with open(destino, "rb") as fh:
            if fh.read(2) != b"MZ":
                raise ErroAtualizacao("o arquivo baixado não é um executável")
        return feito + n


def _trocar(novo, destino):
    """Renomeia o atual (permitido mesmo em execução) e põe o novo no lugar; se falhar no meio, desfaz."""
    antigo = destino + ".antigo"
    if not _apagar(antigo):  # um .antigo ainda em uso (statusline rodando agora): usa outro nome
        antigo = f"{destino}.antigo-{int(time.time())}"
    os.replace(destino, antigo)
    try:
        os.replace(novo, destino)
    except OSError:
        os.replace(antigo, destino)
        raise


def _reabrir():
    """Abre o executável novo, independente deste processo. PYINSTALLER_RESET_ENVIRONMENT faz o novo extrair os
    próprios arquivos em vez de reaproveitar a pasta temporária deste, que some quando este fecha."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("_PYI_") and k != "_MEIPASS2"}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    base = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    for flags in (base | subprocess.CREATE_BREAKAWAY_FROM_JOB, base):
        try:
            subprocess.Popen([EXE, "--apos-atualizar", str(os.getpid())], cwd=PASTA, env=env, close_fds=True,
                             creationflags=flags)
            return
        except OSError:
            continue  # um job que não deixa sair (raro): tenta sem o breakaway
    raise ErroAtualizacao("não foi possível abrir a versão nova; abra o monitor de novo")


ATUALIZADOR = Atualizador()
