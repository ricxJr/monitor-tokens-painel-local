"""Monitor de tokens como aplicativo: é o monitor-tokens.exe.

Abre uma janela própria com o painel (Edge WebView2, que já vem no Windows 10 e 11), sem console: o servidor do
painel roda dentro do programa, só em 127.0.0.1, e fecha junto com a janela.

- Uma instância por pasta: abrir de novo traz para a frente a janela que já está aberta.
- A porta fica a mesma entre aberturas (.cache/app.json), porque o tema, a aba e o período ficam guardados por
  endereço (localStorage). O perfil do WebView2 fica em %LOCALAPPDATA%\\monitor-tokens\\webview.
- Sem console, as mensagens vão para .cache/monitor-tokens.log.
- Sem o WebView2, abre no navegador padrão e encerra sozinho alguns minutos depois que a aba é fechada.
- Atualização: atualizador.py. Depois de trocar o executável, a versão nova é aberta com --apos-atualizar <pid> e
  espera o processo antigo terminar antes de pegar a porta.

Uso: monitor-tokens.exe   |   python app.py  (precisa do pywebview: pip install -r requirements-build.txt)
     monitor-tokens.exe --autoteste [versão]   confere o executável sem abrir janela (usado pelo CI)
"""
import ctypes, hashlib, json, os, sys, threading, time, traceback, urllib.request, webbrowser
from ctypes import wintypes
from datetime import datetime

import atualizador as atu

TITULO = "Monitor de tokens"
PASTA = atu.PASTA
CACHE = os.path.join(PASTA, ".cache")
LOG = os.path.join(CACHE, "monitor-tokens.log")
APP_JSON = os.path.join(CACHE, "app.json")
PORTA_PADRAO = 8765
SEM_PAINEL_S = 180  # modo navegador: encerra quando o painel fica esse tempo sem pedir nada (a aba foi fechada)
WIN = os.name == "nt"

if WIN:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    u32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    u32.IsWindowVisible.argtypes = [wintypes.HWND]
    u32.IsIconic.argtypes = [wintypes.HWND]
    u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    u32.SetForegroundWindow.argtypes = [wintypes.HWND]
    u32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]


def aviso(texto, erro=False):
    """Sem console, o único jeito de falar com a pessoa antes de a janela existir."""
    print(texto, flush=True)
    if WIN:
        u32.MessageBoxW(None, texto, TITULO, (0x10 if erro else 0x40) | 0x10000)  # ícone + traz para a frente


def preparar_log():
    """Sem console (o .exe), stdout e stderr não existem: tudo vai para .cache/monitor-tokens.log, que recomeça
    quando passa de 1 MB. Rodando pelo terminal, continua no terminal."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    os.makedirs(CACHE, exist_ok=True)
    try:
        grande = os.path.getsize(LOG) > 1_000_000
    except OSError:
        grande = False
    fh = open(LOG, "w" if grande else "a", encoding="utf-8", errors="replace", buffering=1)
    sys.stdout = sys.stderr = fh


def sem_proxy():
    """Pedidos para 127.0.0.1 não passam pelo proxy da rede (que costuma estar configurado no Windows)."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def ler_cfg():
    try:
        with open(APP_JSON, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def gravar_cfg(d):
    try:
        os.makedirs(CACHE, exist_ok=True)
        with open(APP_JSON + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(d, fh)
        os.replace(APP_JSON + ".tmp", APP_JSON)
    except OSError as e:
        print(f"ATENÇÃO: não foi possível gravar {APP_JSON} ({e}).", flush=True)


# ----------------------------------------------------------------------------- instância única
def pegar_instancia(espera_s=0):
    """Trava desta pasta (mutex com nome; o Windows solta sozinho quando o processo termina, mesmo se cair).
    Devolve o handle, que precisa ficar vivo até o fim, ou None se outra instância já está aberta."""
    if not WIN:
        return True
    nome = "Local\\monitor-tokens-" + hashlib.sha1(os.path.normcase(PASTA).encode("utf-8")).hexdigest()[:16]
    fim = time.time() + espera_s
    while True:
        h = k32.CreateMutexW(None, False, nome)
        if not h:
            return True  # o sistema não deu o mutex: segue sem a trava
        if ctypes.get_last_error() != 183:  # ERROR_ALREADY_EXISTS
            return h
        k32.CloseHandle(h)
        if time.time() >= fim:
            return None
        time.sleep(0.25)


def esperar_processo(pid, ms=30000):
    h = k32.OpenProcess(0x00100000, False, pid) if WIN else None  # SYNCHRONIZE
    if h:
        k32.WaitForSingleObject(h, ms)
        k32.CloseHandle(h)


def chamar_primeira():
    """Pede à instância aberta que traga a janela para a frente. Esta, que acabou de receber o clique da pessoa,
    autoriza a outra a tomar o primeiro plano (o Windows só deixa quem tem o foco passar o foco)."""
    cfg = ler_cfg()
    porta, pid = cfg.get("porta"), cfg.get("pid")
    if not porta:
        return False
    try:
        if WIN and pid:
            u32.AllowSetForegroundWindow(int(pid))
        req = urllib.request.Request(f"http://127.0.0.1:{int(porta)}/api/mostrar", data=b"", method="POST",
                                     headers={"X-Monitor": "1"})
        with sem_proxy().open(req, timeout=3) as r:
            return r.status == 204
    except Exception:
        return False


def trazer_para_frente():
    """Restaura (se minimizada) e põe em primeiro plano a janela deste processo. Pelo Win32, e não pelo
    restore() do pywebview, que tiraria a janela do modo maximizado."""
    if not WIN:
        return
    achadas = []

    def cada(hwnd, _):
        pid = wintypes.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == os.getpid() and u32.IsWindowVisible(hwnd):
            buf = ctypes.create_unicode_buffer(u32.GetWindowTextLengthW(hwnd) + 1)
            u32.GetWindowTextW(hwnd, buf, len(buf))
            if buf.value.startswith(TITULO):
                achadas.append(hwnd)
        return True

    u32.EnumWindows(WNDENUMPROC(cada), 0)
    for hwnd in achadas:
        if u32.IsIconic(hwnd):
            u32.ShowWindow(hwnd, 9)  # SW_RESTORE
        u32.SetForegroundWindow(hwnd)


# ----------------------------------------------------------------------------- servidor
def abrir_servidor(server):
    """A porta da última vez (o localStorage do painel é por endereço); se estiver ocupada, a padrão; senão,
    qualquer livre. A escolhida é gravada para a próxima abertura."""
    portas = []
    for p in (ler_cfg().get("porta"), PORTA_PADRAO, 0):
        if isinstance(p, int) and 0 <= p < 65536 and p not in portas:
            portas.append(p)
    for p in portas:
        try:
            return server.ServidorExclusivo(("127.0.0.1", p), server.Handler)
        except OSError:
            continue
    raise OSError("nenhuma porta livre em 127.0.0.1")


# ----------------------------------------------------------------------------- janela
def cor_fundo():
    """Cor da janela antes de o painel desenhar: a do tema do Windows, que é o padrão do painel."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            claro = winreg.QueryValueEx(k, "AppsUseLightTheme")[0]
        return "#f3f4f6" if claro else "#0b0b0b"
    except OSError:
        return "#f3f4f6"


def tamanho_inicial(webview):
    """90% da tela principal, até 1480×960 (em pixels lógicos, que é como o pywebview recebe)."""
    try:
        telas = webview.screens
        t = next((s for s in telas if s.x == 0 and s.y == 0), telas[0])
        escala = (u32.GetDpiForSystem() / 96) if WIN else 1
        w, h = t.width / escala, t.height / escala
        return int(min(1480, w * .9)), int(min(960, h * .88))
    except Exception:
        return 1280, 820


def motor_da_janela(webview):
    """Inicializa a GUI e diz qual motor o pywebview escolheu. Sem o WebView2 ele cai para o do Internet Explorer,
    que não roda o painel."""
    len(webview.screens)  # screens é um proxy preguiçoso: só usá-lo inicializa a GUI
    mod = sys.modules.get("webview.platforms.winforms")
    return getattr(mod, "renderer", None)


def modo_navegador(server, url, fim):
    print("Abrindo no navegador padrão; encerra quando o painel ficar fechado por alguns minutos.", flush=True)
    server.AO_MOSTRAR = lambda: webbrowser.open(url)
    atu.ATUALIZADOR.ao_reiniciar = fim.set
    webbrowser.open(url)
    while not fim.wait(15):
        if time.time() - server.ULTIMO_PEDIDO > SEM_PAINEL_S:
            print("O painel ficou fechado; encerrando.", flush=True)
            return


def abrir_janela(server, url, fim):
    try:
        import webview
        webview.settings["ALLOW_DOWNLOADS"] = True  # o botão Exportar baixa um .json
        motor = motor_da_janela(webview)
        if motor != "edgechromium":
            raise RuntimeError(f"motor '{motor}': o Microsoft Edge WebView2 não está instalado")
    except Exception as e:
        print(f"ATENÇÃO: sem janela própria ({e}).", flush=True)
        return modo_navegador(server, url, fim)
    w, h = tamanho_inicial(webview)
    janela = webview.create_window(TITULO, url, width=w, height=h, min_size=(900, 620), text_select=True,
                                   zoomable=True, background_color=cor_fundo())
    server.AO_MOSTRAR = trazer_para_frente
    atu.ATUALIZADOR.ao_reiniciar = janela.destroy
    perfil = os.path.join(os.environ.get("LOCALAPPDATA") or CACHE, "monitor-tokens", "webview")
    webview.start(private_mode=False, storage_path=perfil)  # volta quando a janela fecha


# ----------------------------------------------------------------------------- principal
def autoteste(esperada):
    """Para o CI: o executável sobe o servidor, serve o painel e as rotas, traz a versão certa e carrega a parte
    da janela (pythonnet/.NET e o WebView2 embutido), sem abrir nada. Código de saída 0 = ok."""
    preparar_log()
    print(f"--- autoteste {datetime.now():%Y-%m-%d %H:%M:%S} · versão {atu.VERSAO}", flush=True)
    try:
        import server
        srv = server.ServidorExclusivo(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base, op = f"http://127.0.0.1:{srv.server_address[1]}", sem_proxy()

        def get(p):
            with op.open(base + p, timeout=15) as r:
                return r.status, r.read()

        st, corpo = get("/")
        assert st == 200 and b"Monitor de tokens" in corpo, "o painel (index.html) não veio"
        assert get("/vendor/echarts.min.js")[0] == 200, "a biblioteca de gráficos não veio"
        assert json.loads(get("/api/pricing")[1]), "pricing.json vazio"
        est = json.loads(get("/api/atualizacao")[1])
        if esperada:
            assert est["atual"] == atu.norm(esperada), f"versão embutida {est['atual']!r}, esperada {atu.norm(esperada)!r}"
        import webview  # noqa: F401
        from webview.platforms import winforms, edgechromium  # noqa: F401
        print(f"autoteste ok: versão {est['atual']}, motor disponível {winforms.renderer}", flush=True)
        return 0
    except BaseException:
        traceback.print_exc()
        return 1


def main():
    args = sys.argv[1:]
    if args[:1] == ["--autoteste"]:
        return autoteste(args[1] if len(args) > 1 else None)
    apos = args[:1] == ["--apos-atualizar"]
    if apos and len(args) > 1 and args[1].isdigit():
        esperar_processo(int(args[1]))

    trava = pegar_instancia(espera_s=15 if apos else 0)
    if not trava:
        if not chamar_primeira():
            aviso("O Monitor de tokens já está aberto, mas não respondeu.\n\nSe a janela não aparecer, encerre "
                  "o monitor-tokens.exe no Gerenciador de Tarefas e abra de novo.")
        return 0

    preparar_log()
    print(f"--- {datetime.now():%Y-%m-%d %H:%M:%S} · versão {atu.VERSAO} · pid {os.getpid()} · {atu.EXE or __file__}", flush=True)
    threading.Thread(target=atu.limpar_restos, daemon=True, name="limpeza").start()
    try:
        import server
        srv = abrir_servidor(server)
    except Exception as e:
        traceback.print_exc()
        aviso(f"O Monitor de tokens não conseguiu iniciar:\n\n{e}\n\nDetalhes em {LOG}", erro=True)
        return 1

    porta = srv.server_address[1]
    gravar_cfg(dict(ler_cfg(), porta=porta, pid=os.getpid()))
    url = f"http://127.0.0.1:{porta}/"
    threading.Thread(target=srv.serve_forever, daemon=True, name="servidor").start()
    print("Painel em", url, flush=True)
    server.iniciar_leitura()
    try:
        abrir_janela(server, url, threading.Event())
    except Exception:
        traceback.print_exc()
        aviso(f"A janela do Monitor de tokens fechou por um erro.\n\nDetalhes em {LOG}", erro=True)
    finally:
        srv.shutdown()
        server.STORE.flush()  # o cache é gravado no máximo a cada minuto: grava o que faltou
        print("Encerrado.", flush=True)
    return 0


if __name__ == "__main__":
    codigo = main()
    try:
        sys.stdout.flush()
    except Exception:
        pass
    # os._exit: threads do pywebview/.NET não seguram o processo (a versão nova, depois de uma atualização,
    # espera este terminar)
    os._exit(codigo or 0)
