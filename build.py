#!/usr/bin/env python3
"""Gera dist/monitor-tokens.exe (o app, com janela própria e sem console) e dist/statusline-captura.exe.

Uso:  python build.py [--versao 1.2.0]
Sem --versao, o app sai como "dev" e não se atualiza sozinho. O CI (.github/workflows/release.yml) passa a tag
da release. Precisa das dependências de requirements-build.txt (PyInstaller e pywebview).
"""
import argparse, os, shutil, subprocess, sys

AQUI = os.path.dirname(os.path.abspath(__file__))
BUILD = os.path.join(AQUI, "build")
DIST = os.path.join(AQUI, "dist")


def dado(origem, destino="."):
    # caminhos absolutos: com --specpath, o PyInstaller resolve os relativos a partir da pasta do .spec
    return ["--add-data", f"{os.path.join(AQUI, origem)}{os.pathsep}{destino}"]


def pyinstaller(*args):
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--onefile", "--workpath", BUILD,
           "--specpath", BUILD, "--distpath", DIST, *args]
    subprocess.run(cmd, check=True, cwd=AQUI)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--versao", default="dev", help="versão do executável (a tag da release, com ou sem 'v')")
    versao = ap.parse_args().versao.strip().lstrip("vV") or "dev"

    os.makedirs(BUILD, exist_ok=True)
    arq_versao = os.path.join(BUILD, "versao.txt")
    with open(arq_versao, "w", encoding="utf-8") as fh:
        fh.write(versao)

    icone = os.path.join(AQUI, "icone.ico")
    pyinstaller("--clean", "--windowed", "--name", "monitor-tokens", "--icon", icone,
                *dado("index.html"), *dado("pricing.json"), *dado("vendor", "vendor"),
                "--add-data", f"{arq_versao}{os.pathsep}.",
                os.path.join(AQUI, "app.py"))
    # a captura da status line é chamada pelo Claude Code e responde pela saída padrão: continua de console
    pyinstaller("--name", "statusline-captura", "--icon", icone, os.path.join(AQUI, "statusline-captura.py"))

    shutil.copyfile(os.path.join(AQUI, "README.md"), os.path.join(DIST, "README.md"))
    if not os.path.exists(os.path.join(DIST, "pastas.txt")):
        shutil.copyfile(os.path.join(AQUI, "pastas.txt"), os.path.join(DIST, "pastas.txt"))
    print(f"\nPronto (versão {versao}): {os.path.join(DIST, 'monitor-tokens.exe')} e statusline-captura.exe")


if __name__ == "__main__":
    main()
