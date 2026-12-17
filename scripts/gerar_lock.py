#!/usr/bin/env python3
"""Gera um lock com hashes a partir de um requirements.txt de pins exatos.

    python scripts/gerar_lock.py
    python scripts/gerar_lock.py --python-version 3.14 --sdist-only ofxparse=beautifulsoup4,lxml,six

Escrito para rodar na máquina do desenvolvedor, não no CI: ele acessa o PyPI
para colher os hashes. O CI apenas confere o resultado (`conferir_lock.py`) e
instala com `--require-hashes`.

Por que o lock existe: sem ele as dependências transitivas ficam soltas e o
conteúdo instalado muda sozinho entre dois builds do mesmo commit. O
`requirements.txt` prende o que o projeto declara; o lock prende o que o pip
realmente resolve, com o hash de cada artefato.

Duas decisões que não são óbvias:

1. A resolução é feita para `--python-version`, e não para o interpretador que
   roda este script. Resolver no 3.12 e instalar no 3.14 pode produzir
   conjuntos diferentes, e sob `--require-hashes` a diferença vira falha de
   build em vez de aviso.

2. Os hashes colhidos cobrem **todos** os artefatos publicados de cada versão,
   não só o wheel escolhido nesta máquina. É o que mantém o lock válido em
   outra arquitetura — caso contrário o build no runner x86 e o build no
   servidor ARM discordariam.

Pacote publicado apenas como sdist precisa de `--sdist-only`: o pip exige
`--only-binary :all:` junto de `--python-version`, então esses ficam fora da
resolução e entram fixados na versão declarada, com as dependências deles
passadas ao resolvedor para que as transitivas não sumam.

Rede: o script roda também no `lock-dependabot.yml`, sem ninguém olhando. Erro
transitório (conexão, `SSL: UNEXPECTED_EOF_WHILE_READING`, timeout, HTTP 429 ou
5xx) é tentado de novo com espera crescente; erro definitivo (404, versão sem
artefato, conflito de resolução) falha na hora. Em 12/2026 um único EOF de SSL
no PyPI deixou o PR de CVE do Django no dracma vermelho para sempre.
"""

import argparse
import http.client
import json
import pathlib
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

TENTATIVAS = 5
ESPERAS = (2, 4, 8, 16)  # segundos entre as tentativas
TIMEOUT = 30  # segundos por requisição ao PyPI
# Saída do pip que indica falha de rede, e não de resolução. Sem rede o pip
# também termina com "Could not find a version", que sozinho seria definitivo.
SINAIS_DE_REDE = (
    "Retrying (Retry(",
    "SSLError",
    "UNEXPECTED_EOF",
    "ConnectionError",
    "ConnectTimeoutError",
    "ReadTimeoutError",
    "NewConnectionError",
    "Read timed out",
    "Connection reset",
    "Temporary failure in name resolution",
    "HTTP error 429",
    "HTTP error 5",
    "status code 5",
)


class ErroDefinitivo(Exception):
    """Falha que não melhora tentando de novo."""


def transitorio(erro):
    """O erro de rede vale outra tentativa?"""
    if isinstance(erro, urllib.error.HTTPError):  # antes de URLError: é subclasse
        return erro.code == 429 or erro.code >= 500
    # URLError (inclui o SSL embrulhado), TimeoutError, ConnectionError e
    # ssl.SSLError são todos OSError; IncompleteRead/RemoteDisconnected vêm do
    # http.client quando a conexão cai no meio da resposta.
    return isinstance(erro, (OSError, http.client.HTTPException))


def com_retentativa(fazer, descricao, eh_transitorio=transitorio, dormir=time.sleep):
    """Chama `fazer()` até TENTATIVAS vezes enquanto o erro for transitório."""
    for tentativa in range(1, TENTATIVAS + 1):
        try:
            return fazer()
        except Exception as erro:
            if not eh_transitorio(erro) or tentativa == TENTATIVAS:
                raise
            espera = ESPERAS[min(tentativa, len(ESPERAS)) - 1]
            print(
                f"  {descricao}: {erro!r}; tentativa {tentativa}/{TENTATIVAS}, de novo em {espera}s",
                file=sys.stderr,
            )
            dormir(espera)
    raise AssertionError("inalcançável")


def argumentos():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--requirements", default="requirements.txt", help="Arquivo de entrada.")
    p.add_argument("--lock", default="requirements.lock", help="Arquivo de saída.")
    p.add_argument(
        "--python-version",
        default="3.12",
        help="Versão do Python para a qual resolver — a de produção, não a desta máquina.",
    )
    p.add_argument(
        "--sdist-only",
        action="append",
        default=[],
        metavar="PACOTE=dep1,dep2",
        help="Pacote sem wheel publicado, com as dependências dele. Pode repetir.",
    )
    return p.parse_args()


def normalizar(nome):
    return nome.lower().replace("_", "-")


class FalhaDoPip(Exception):
    def __init__(self, codigo, saida):
        super().__init__(f"pip saiu com {codigo}")
        self.saida = saida


def _pip_transitorio(erro):
    return isinstance(erro, FalhaDoPip) and any(s in erro.saida for s in SINAIS_DE_REDE)


def resolver(requisitos, python_version, destino_relatorio, rodar=subprocess.run, dormir=time.sleep):
    """Roda o resolvedor do pip sem instalar nada e grava o relatório JSON.

    O pip já tenta de novo por conta própria (`--retries`), mas não em todo
    erro de TLS; a resolução inteira é refeita se a saída dele for de rede.
    """
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
        f.write("\n".join(requisitos) + "\n")
        caminho = f.name

    def uma_vez():
        with tempfile.TemporaryDirectory() as alvo:
            r = rodar(
                [
                    sys.executable, "-m", "pip", "install",
                    "--dry-run", "--quiet", "--ignore-installed",
                    "--retries", "5", "--timeout", str(TIMEOUT),
                    "--python-version", python_version,
                    "--only-binary", ":all:",
                    "--target", alvo,
                    "--report", str(destino_relatorio),
                    "-r", caminho,
                ],
                capture_output=True, text=True, check=False,
            )
        sys.stderr.write(r.stdout + r.stderr)
        if r.returncode:
            raise FalhaDoPip(r.returncode, r.stdout + r.stderr)

    try:
        com_retentativa(uma_vez, "pip install --dry-run", eh_transitorio=_pip_transitorio, dormir=dormir)
    except FalhaDoPip as erro:
        raise SystemExit(f"o pip não resolveu as dependências ({erro}); saída acima") from erro


def hashes_de(nome, versao, abrir=urllib.request.urlopen, dormir=time.sleep):
    """Colhe do PyPI o sha256 de todos os artefatos publicados de uma versão."""
    url = f"https://pypi.org/pypi/{nome}/{versao}/json"

    def consultar():
        try:
            with abrir(url, timeout=TIMEOUT) as r:  # host fixo, https
                return json.load(r)
        except urllib.error.HTTPError as erro:
            if not transitorio(erro):
                raise ErroDefinitivo(f"PyPI respondeu {erro.code} para {nome}=={versao}") from erro
            raise

    try:
        info = com_retentativa(consultar, f"{nome}=={versao}", dormir=dormir)
    except ErroDefinitivo as erro:
        raise SystemExit(str(erro)) from erro
    except (OSError, http.client.HTTPException) as erro:
        raise SystemExit(
            f"PyPI inacessível para {nome}=={versao} depois de {TENTATIVAS} tentativas: {erro!r}"
        ) from erro
    digests = sorted({a["digests"]["sha256"] for a in info.get("urls") or []})
    if not digests:
        raise SystemExit(f"sem artefatos publicados para {nome}=={versao}")
    return digests


def main():
    args = argumentos()
    entrada_path = pathlib.Path(args.requirements)
    saida_path = pathlib.Path(args.lock)

    sdist_only = {}
    for item in args.sdist_only:
        nome, _, deps = item.partition("=")
        sdist_only[normalizar(nome)] = [d for d in deps.split(",") if d]

    declarados = [
        linha.strip()
        for linha in entrada_path.read_text(encoding="utf-8").splitlines()
        if linha.strip() and not linha.lstrip().startswith("#")
    ]

    soltos = [r for r in declarados if "==" not in r]
    if soltos:
        # Faixa e lock não convivem: o lock congelaria uma resolução de hoje
        # enquanto o requirements.txt continuaria dizendo que qualquer versão
        # da faixa serve. Os dois passariam a discordar em silêncio.
        print("Estas linhas não têm pin exato (==):", file=sys.stderr)
        for r in soltos:
            print(f"  {r}", file=sys.stderr)
        print(
            "\nConverta para == antes de gerar o lock. O procedimento está no "
            "RUNBOOK do rigst/ci, seção 'Converter faixa em pin exato'.",
            file=sys.stderr,
        )
        return 1

    fixados_a_mao = {}
    entrada = []
    for req in declarados:
        nome = normalizar(req.split("==")[0].split("[")[0].strip())
        if nome in sdist_only:
            fixados_a_mao[nome] = req.split("==", 1)[1].split(";")[0].strip()
            entrada.extend(sdist_only[nome])
        else:
            entrada.append(req)

    with tempfile.NamedTemporaryFile("r", suffix=".json", delete=False) as f:
        relatorio = pathlib.Path(f.name)
    resolver(entrada, args.python_version, relatorio)

    pacotes = {
        normalizar(item["metadata"]["name"]): item["metadata"]["version"]
        for item in json.loads(relatorio.read_text())["install"]
    }
    pacotes.update(fixados_a_mao)

    # A invocação vai no cabeçalho porque este script não é versionado nos
    # projetos que consomem o lock — ele mora no rigst/ci. Um ponteiro para
    # "scripts/gerar_lock.py" manda o leitor procurar um arquivo que não
    # existe no repo em que ele está.
    flags = ["--python-version", args.python_version]
    for nome, deps in sorted(sdist_only.items()):
        flags += ["--sdist-only", f"{nome}={','.join(deps)}"]
    if entrada_path.name != "requirements.txt":
        flags += ["--requirements", str(entrada_path)]
    if saida_path.name != "requirements.lock":
        flags += ["--lock", str(saida_path)]

    linhas = [
        f"# Gerado por gerar_lock.py, do repo rigst/ci, a partir de {entrada_path.name}",
        "# — não edite à mão.",
        "#",
        f"# Resolvido para Python {args.python_version}, incluindo as transitivas.",
        "# Os hashes cobrem todos os artefatos de cada versão, então o arquivo",
        "# vale em qualquer arquitetura.",
        "#",
        f"# Depois de mexer em {entrada_path.name}, na raiz deste projeto, com um",
        "# clone do rigst/ci à mão:",
        "#",
        f"#   python CLONE_DO_CI/scripts/gerar_lock.py {' '.join(flags)}",
        "",
    ]
    for nome in sorted(pacotes):
        versao = pacotes[nome]
        digests = hashes_de(nome, versao)
        print(f"  {nome}=={versao} ({len(digests)} artefatos)", file=sys.stderr)
        corpo = f"{nome}=={versao}"
        for d in digests:
            corpo += f" \\\n    --hash=sha256:{d}"
        linhas.append(corpo)

    saida_path.write_text("\n".join(linhas) + "\n", encoding="utf-8")
    print(f"\n{len(pacotes)} pacotes em {saida_path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
