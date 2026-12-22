#!/usr/bin/env python3
"""Audita o lock da main de cada app e mantém uma issue por app no rigst/ci.

    python scripts/auditar_locks.py --app vetorial=relatorios/vetorial.json ...
    python scripts/auditar_locks.py --app vetorial=v.json --fail-on high --issues rigst/ci

Por que existe: o pip-audit do pipeline só roda em pull request. Uma CVE
publicada depois do merge fica invisível até alguém abrir um PR naquele app —
e o que está em produção é justamente o lock da main. Este script roda num
workflow agendado, sobre o `requirements.lock` da main de cada app (que é o
que o CD instala com `--require-hashes`), e:

1. junta os achados do pip-audit (um JSON por app, gerado pelo workflow);
2. descobre a severidade pelo advisory do GitHub (GHSA), que é a mesma régua
   do Dependabot — o pip-audit não informa severidade;
3. abre, atualiza ou fecha **uma** issue por app no repositório indicado, com
   rótulo fixo, para a pendência ter dono e histórico em vez de virar e-mail
   perdido;
4. sai com código 1 se algum app tiver achado na severidade de `--fail-on` ou
   acima — o workflow agendado fica vermelho e o GitHub avisa por e-mail.

O pip-audit às vezes devolve o mesmo advisory duas vezes para um pacote (uma
por id PYSEC, outra pelo alias). Os achados são agrupados pelo conjunto de
identificadores, então cada vulnerabilidade conta uma vez.

Com `--repo NOME=OWNER/REPO`, a issue também diz **qual PR resolve e por que
ele está parado**: para cada pacote vulnerável, os PRs abertos do Dependabot
no app que sobem aquele pacote, há quantos dias estão abertos, o estado do CI
(e quais jobs falharam) e os motivos do último comentário "Auto-merge de CVE:
não". PR de CVE high/critical parado só por transitiva de versão maior vai para
o topo da issue. Em 12/2026 a issue só dizia "suba o django", e o PR que fazia
isso ficou dias verde e parado em cinco apps sem ninguém ver.

Com `--excecoes NOME=arquivo.toml` (o `.pip-audit-excecoes.toml` da main do
app), achado coberto por exceção vigente não conta: aparece na issue como
"ignorada até D: motivo". Exceção vencida, longa demais ou sem motivo não vale,
e o achado volta a contar. As regras são as de `excecoes_pip_audit.py`, as
mesmas do pip-audit no CI de cada PR.

`--seco` imprime o corpo de cada issue em vez de mexer nelas (só lê a API).
"""

import argparse
import datetime
import json
import pathlib
import re
import subprocess
import sys

import excecoes_pip_audit as excecoes

ROTULO = "auditoria-dependencias"
ORDEM = {"low": 1, "medium": 2, "moderate": 2, "high": 3, "critical": 4}
# Sem GHSA não há severidade publicada. Conta como alta: melhor uma issue a
# mais do que uma CVE sem nota passar em silêncio.
SEM_NOTA = "high"
DEPENDABOT = "dependabot[bot]"
AUTOMERGE_NAO = "Auto-merge de CVE: não"
# Motivo do automerge_dependabot.py para transitiva que muda de versão maior.
MOTIVO_TRANSITIVA = re.compile(r"^pacote do lock (`[^`]+`) muda de versão maior \(([^)]*)\)")
# Separador de tabela Markdown de cinco colunas (achados, ignoradas, resumo).
SEPARADOR_5 = "|---|---|---|---|---|"
CHECK_FALHOU = {"failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"}


def argumentos(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument(
        "--app", action="append", default=[], metavar="NOME=arquivo.json",
        help="Saída JSON do pip-audit de um app. Pode repetir.",
    )
    p.add_argument(
        "--fail-on", default="high", choices=["low", "medium", "high", "critical", "nunca"],
        help="Severidade mínima que faz o script sair com 1 (padrão: high).",
    )
    p.add_argument("--issues", default="", metavar="OWNER/REPO", help="Repositório onde manter as issues. Vazio: só relatório.")
    p.add_argument(
        "--repo", action="append", default=[], metavar="NOME=OWNER/REPO",
        help="Repositório do app, para achar os PRs do Dependabot que resolvem. Pode repetir.",
    )
    p.add_argument(
        "--excecoes", action="append", default=[], metavar="NOME=arquivo.toml",
        help="Arquivo de exceções do app (.pip-audit-excecoes.toml da main). Pode repetir.",
    )
    p.add_argument("--hoje", type=datetime.date.fromisoformat, default=None, help="Data de referência (testes).")
    p.add_argument(
        "--seco", action="store_true",
        help="Imprime o corpo de cada issue em vez de abrir/editar/fechar (ignora --issues).",
    )
    p.add_argument(
        "--resumo", action="store_true",
        help="Imprime no fim o resumo em Markdown (o workflow redireciona para $GITHUB_STEP_SUMMARY).",
    )
    return p.parse_args(argv)


def achados(dados):
    """Lista de achados únicos de uma saída do pip-audit."""
    deps = dados.get("dependencies", dados if isinstance(dados, list) else [])
    vistos = {}
    for dep in deps:
        for v in dep.get("vulns") or []:
            ids = frozenset([v["id"], *(v.get("aliases") or [])])
            chave = (dep["name"].lower(), dep.get("version"))
            repetido = any(c == chave and ids & outros for (c, outros), _ in vistos.items())
            if repetido:
                continue
            vistos[(chave, ids)] = {
                "pacote": dep["name"],
                "versao": dep.get("version", "?"),
                "id": v["id"],
                "ids": sorted(ids),
                "ghsa": sorted(i for i in ids if i.startswith("GHSA-")),
                "cve": sorted(i for i in ids if i.startswith("CVE-")),
                "correcao": v.get("fix_versions") or [],
            }
    return list(vistos.values())


def severidade_github(ghsa):
    """Severidade do advisory global do GitHub; '' se não achar."""
    r = subprocess.run(["gh", "api", f"/advisories/{ghsa}", "--jq", ".severity"], capture_output=True, text=True, check=False)
    return r.stdout.strip() if r.returncode == 0 else ""


def separar_ignorados(lista, vigentes):
    """(que contam, ignorados). Ignorado leva a exceção vigente que o cobriu."""
    contam, ignorados = [], []
    for a in lista:
        exc = next((e for e in vigentes if excecoes.cobre(e, a["pacote"], set(a["ids"]))), None)
        if exc is None:
            contam.append(a)
        else:
            ignorados.append({**a, "excecao": exc})
    return contam, ignorados


def classificar(lista, consultar=severidade_github):
    for a in lista:
        notas = [consultar(g) for g in a["ghsa"]]
        notas = [n for n in notas if n in ORDEM]
        a["severidade"] = max(notas, key=ORDEM.get) if notas else SEM_NOTA
        a["sem_nota"] = not notas
    return lista


# ------------------------------------------------ PRs do Dependabot no app


def nome_canonico(nome):
    return re.sub(r"[-_.]+", "-", nome).lower()


def gh_api(caminho):
    return json.loads(_gh("api", caminho) or "null")


def bumps(arquivos):
    """{pacote: versão nova} pelas linhas `+pacote==versão` do diff de requirements.*."""
    novas = {}
    for f in arquivos:
        if not f["filename"].startswith("requirements"):
            continue
        for linha in (f.get("patch") or "").splitlines():
            m = re.match(r"^\+([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*==\s*([^\s;\\]+)", linha)
            if m:
                novas[nome_canonico(m.group(1))] = m.group(2)
    return novas


def estado_ci(checks):
    """('verde'|'vermelho'|'rodando'|'sem CI', [(job que falhou, url)])."""
    if not checks:
        return "sem CI", []
    falhas = [(c["name"], c.get("html_url") or "") for c in checks if c.get("conclusion") in CHECK_FALHOU]
    if falhas:
        return "vermelho", sorted(falhas)
    if any(c.get("status") != "completed" for c in checks):
        return "rodando", []
    return "verde", []


def motivos_automerge(comentarios):
    """Motivos (itens da lista) do último comentário 'Auto-merge de CVE: não'; None se não houver."""
    ultimo = None
    for c in comentarios:
        if AUTOMERGE_NAO in (c.get("body") or ""):
            ultimo = c["body"]
    if ultimo is None:
        return None
    return [linha[2:].strip() for linha in ultimo.splitlines() if linha.startswith("- ")]


def so_transitiva(motivos):
    """[(`pacote`, 'a → b')] se TODOS os motivos forem transitiva de versão maior; senão []."""
    casadas = [MOTIVO_TRANSITIVA.match(m) for m in motivos or []]
    if casadas and all(casadas):
        return [m.groups() for m in casadas]
    return []


def prs_dependabot(repo, api=gh_api, agora=None):
    """PRs de pip abertos pelo Dependabot no app, com o que sobem, CI e motivo de estar parado."""
    agora = agora or datetime.datetime.now(datetime.UTC)
    prs = []
    for pr in api(f"repos/{repo}/pulls?state=open&per_page=100") or []:
        if pr["user"]["login"] != DEPENDABOT or not pr["head"]["ref"].startswith("dependabot/pip/"):
            continue
        n, sha = pr["number"], pr["head"]["sha"]
        aberto = datetime.datetime.fromisoformat(pr["created_at"].replace("Z", "+00:00"))
        ci, falhas = estado_ci(api(f"repos/{repo}/commits/{sha}/check-runs?per_page=100")["check_runs"])
        prs.append({
            "numero": n,
            "url": pr["html_url"],
            "titulo": pr["title"],
            "dias": (agora - aberto).days,
            "bumps": bumps(api(f"repos/{repo}/pulls/{n}/files?per_page=100") or []),
            "ci": ci,
            "falhas": falhas,
            "motivos": motivos_automerge(api(f"repos/{repo}/issues/{n}/comments?per_page=100") or []),
        })
    return sorted(prs, key=lambda p: p["numero"])


def _alvo(achados_do_pacote):
    """Menor versão que corrige todos os achados do pacote; None se algum não tiver correção."""
    alvos = []
    for a in achados_do_pacote:
        atual = _chave_versao(a["versao"])
        acima = [f for f in a["correcao"] if _chave_versao(f) > atual]
        if not acima:
            return None
        alvos.append(min(acima, key=_chave_versao))
    return max(alvos, key=_chave_versao) if alvos else None


def casar_prs(lista, prs):
    """Por pacote vulnerável: (achados, pior nota, alvo, [(pr, versão nova, corrige?)])."""
    por_pacote = {}
    for a in lista:
        por_pacote.setdefault(nome_canonico(a["pacote"]), []).append(a)
    casos = []
    for pacote, achs in sorted(por_pacote.items()):
        alvo = _alvo(achs)
        nota = max((a["severidade"] for a in achs), key=ORDEM.get)
        quem = []
        for pr in prs:
            nova = pr["bumps"].get(pacote)
            if nova:
                corrige = alvo is not None and _chave_versao(nova) >= _chave_versao(alvo)
                quem.append((pr, nova, corrige))
        casos.append({"pacote": achs[0]["pacote"], "nota": nota, "alvo": alvo, "prs": quem})
    return casos


def _ci_texto(pr):
    if pr["ci"] != "vermelho":
        return pr["ci"]
    jobs = ", ".join(f"[{nome}]({url})" if url else nome for nome, url in pr["falhas"])
    return f"vermelho: {jobs}"


def _parado_texto(pr):
    if pr["ci"] == "vermelho":
        if any("regenerar lock" in nome for nome, _ in pr["falhas"]):
            # Os dois casos reais de 12/2026 no dracma: EOF de SSL no PyPI (#32)
            # e versão que exige Python mais novo que o de produção (#38).
            return (
                "o lock não foi regenerado: veja o log do job (erro de rede → re-rode o job; "
                "versão sem artefato para o Python de produção → o bump não serve)"
            )
        return "CI vermelho"
    if pr["ci"] == "rodando":
        return "CI ainda rodando"
    if pr["motivos"]:
        return "auto-merge recusou: " + "; ".join(pr["motivos"])
    if pr["motivos"] is not None:
        return "auto-merge recusou (sem motivo listado)"
    return "sem decisão do auto-merge (app sem o workflow, ou ainda não rodou)"


def parados_por_transitiva(casos):
    """(caso, pr, versão nova, transitivas) de cada PR que corrige CVE high/critical
    e só não foi mergeado por transitiva de versão maior."""
    achados_ = []
    for caso in casos:
        if ORDEM[caso["nota"]] < ORDEM["high"]:
            continue
        for pr, nova, corrige in caso["prs"]:
            transitivas = so_transitiva(pr["motivos"])
            if corrige and transitivas:
                nomes = ", ".join(f"{nome} ({versoes})" for nome, versoes in transitivas)
                achados_.append((caso, pr, nova, nomes))
    return achados_


def destaques(casos):
    return [
        f"> **CVE {caso['nota']} parada por causa de transitiva {nomes}:** "
        f"[#{pr['numero']}]({pr['url']}) sobe `{caso['pacote']}` para {nova}, "
        f"CI {pr['ci']}, aberto há {pr['dias']} dia(s). Revise e faça merge."
        for caso, pr, nova, nomes in parados_por_transitiva(casos)
    ]


def secao_prs(casos, erro=None):
    if erro:
        return ["", f"_Não consegui consultar os PRs do Dependabot do app: {erro}_"]
    linhas = [
        "", "### PRs do Dependabot que resolvem", "",
        "| pacote | PR | sobe para | corrige? | aberto há | CI | por que está parado |",
        "|---|---|---|---|---|---|---|",
    ]
    for caso in casos:
        if not caso["prs"]:
            linhas.append(
                f"| {caso['pacote']} | nenhum PR aberto do Dependabot sobe este pacote | — | — | — | — | "
                "corrigir à mão (fixar no `requirements.txt` e regenerar o lock) |"
            )
        for pr, nova, corrige in caso["prs"]:
            celulas = [
                caso["pacote"],
                f"[#{pr['numero']}]({pr['url']})",
                nova,
                "sim" if corrige else f"não (precisa >= {caso['alvo'] or '?'})",
                f"{pr['dias']} dia(s)",
                _ci_texto(pr),
                _parado_texto(pr),
            ]
            linhas.append("| " + " | ".join(c.replace("|", "\\|") for c in celulas) + " |")
    return linhas


def secao_excecoes(ignorados, erros_excecoes):
    linhas = []
    if ignorados:
        linhas += [
            "", f"### Ignoradas por exceção do app (`{excecoes.ARQUIVO}`)", "",
            "| severidade | pacote | versão | advisory | situação |",
            SEPARADOR_5,
        ]
        for a in sorted(ignorados, key=lambda x: (x["excecao"]["expira"], x["pacote"], x["id"])):
            exc = a["excecao"]
            celulas = [
                a["severidade"], a["pacote"], a["versao"], ", ".join(a["ghsa"] or a["cve"] or [a["id"]]),
                f"ignorada até {exc['expira'].isoformat()}: {exc['motivo']}",
            ]
            linhas.append("| " + " | ".join(c.replace("|", "\\|") for c in celulas) + " |")
    if erros_excecoes:
        linhas += ["", f"**Exceções que não valem** (o achado volta a contar; corrija `{excecoes.ARQUIVO}` no app):", ""]
        linhas += [f"- {e}" for e in erros_excecoes]
    return linhas


def tabela_achados(lista):
    if not lista:
        return ["", "Nenhum achado conta: todos estão cobertos por exceção vigente do app."]
    linhas = ["", "| severidade | pacote | versão | advisory | corrigido em |", SEPARADOR_5]
    for a in sorted(lista, key=lambda x: (-ORDEM[x["severidade"]], x["pacote"], x["id"])):
        ref = ", ".join(a["ghsa"] or a["cve"] or [a["id"]])
        nota = a["severidade"] + (" (sem nota publicada)" if a["sem_nota"] else "")
        linhas.append(f"| {nota} | {a['pacote']} | {a['versao']} | {ref} | {', '.join(a['correcao']) or 'sem correção'} |")
    return linhas


def para_zerar(lista):
    minimos = {}
    for a in lista:
        if a["correcao"]:
            alvo = max(a["correcao"], key=_chave_versao)
            atual = minimos.get(a["pacote"])
            minimos[a["pacote"]] = alvo if atual is None else max(atual, alvo, key=_chave_versao)
    if not minimos:
        return []
    return [
        "", "**Para zerar:** " + ", ".join(f"`{p}>={v}`" for p, v in sorted(minimos.items())),
        "", "Pacote transitivo também se fixa no `requirements.txt` e o lock é regenerado com `gerar_lock.py`.",
    ]


def corpo_issue(app, lista, casos=None, erro_prs=None, ignorados=(), erros_excecoes=()):
    linhas = []
    topo = destaques(casos or [])
    if topo:
        linhas += ["> [!CAUTION]", *[f"{t}\n>" for t in topo[:-1]], topo[-1], ""]
    linhas.append(f"Auditoria agendada do `requirements.lock` da main de **{app}** (o que o CD instala em produção).")
    linhas += tabela_achados(lista) + para_zerar(lista)
    if casos is not None or erro_prs:
        linhas += secao_prs(casos or [], erro_prs)
    linhas += secao_excecoes(ignorados, erros_excecoes)
    linhas += [
        "",
        (
            "_Atualizada sozinha pelo workflow `auditoria-dependencias` do rigst/ci; fecha quando o lock fica limpo "
            "(exceção vigente mantém a issue aberta até o pacote ser corrigido)._"
        ),
    ]
    return "\n".join(linhas)


def _chave_versao(v):
    partes = []
    for p in v.replace("-", ".").split("."):
        partes.append((0, int(p), "") if p.isdigit() else (1, 0, p))
    return partes


def pior(lista):
    return max((a["severidade"] for a in lista), key=ORDEM.get, default="")


def titulo(app, lista, ignorados=()):
    texto = f"[auditoria] {app}: {len(lista)} vulnerabilidade(s) no lock da main"
    if lista:
        texto += f" (pior: {pior(lista)})"
    if ignorados:
        vence = min(a["excecao"]["expira"] for a in ignorados).isoformat()
        texto += f" + {len(ignorados)} ignorada(s) por exceção até {vence}"
    return texto


def _gh(*args, entrada=None):
    return subprocess.run(["gh", *args], input=entrada, capture_output=True, text=True, check=True).stdout


def issue_aberta(repo, app):
    saida = _gh("issue", "list", "-R", repo, "--label", ROTULO, "--state", "open", "--json", "number,title", "--limit", "100")
    for i in json.loads(saida):
        if i["title"].startswith(f"[auditoria] {app}:"):
            return i["number"]
    return None


def sincronizar_issue(repo, app, lista, corpo, ignorados=()):
    numero = issue_aberta(repo, app)
    if lista or ignorados:
        nome = titulo(app, lista, ignorados)
        if numero:
            _gh("issue", "edit", str(numero), "-R", repo, "--title", nome, "--body-file", "-", entrada=corpo)
            return f"#{numero} atualizada"
        url = _gh("issue", "create", "-R", repo, "--label", ROTULO, "--title", nome, "--body-file", "-", entrada=corpo)
        return f"aberta {url.strip()}"
    if numero:
        _gh("issue", "close", str(numero), "-R", repo, "--comment", "Lock da main sem vulnerabilidade conhecida. Fechando.")
        return f"#{numero} fechada"
    return "nada a fazer"


def _dentro_da_pasta_atual(caminho):
    """Caminho resolvido se estiver dentro da pasta atual; None se não.

    O script só lê os JSON que o próprio workflow gravou em `auditoria/`.
    Recusar caminho fora da pasta de trabalho evita que um argumento mal
    formado faça ele ler (e publicar numa issue) um arquivo qualquer.
    """
    base = pathlib.Path.cwd().resolve()
    alvo = (base / caminho).resolve()
    return alvo if alvo.is_relative_to(base) else None


def main(argv=None):
    args = argumentos(argv)
    if not args.app:
        print("nenhum --app informado", file=sys.stderr)
        return 2
    limite = ORDEM.get(args.fail_on, 99)
    repos = dict(r.partition("=")[::2] for r in args.repo)
    arquivos_excecoes = {nome: arq for nome, _, arq in (r.partition("=") for r in args.excecoes)}
    hoje = args.hoje or datetime.datetime.now(datetime.UTC).date()
    resumo = ["## Auditoria do lock da main", "", "| app | achados | pior | issue | PR parado |", SEPARADOR_5]
    reprovados = []
    for item in args.app:
        app, _, caminho = item.partition("=")
        arquivo = _dentro_da_pasta_atual(caminho)
        if arquivo is None or not arquivo.is_file():
            # O workflow não conseguiu auditar (lock ausente, PyPI fora). Isso
            # é falha da auditoria, não "app limpo": não fecha issue nenhuma.
            resumo.append(f"| {app} | auditoria não rodou | ? | — | — |")
            reprovados.append(app)
            continue
        lista = classificar(achados(json.loads(arquivo.read_text(encoding="utf-8"))))
        vigentes, erros_excecoes = [], []
        if app in arquivos_excecoes:
            caminho_exc = _dentro_da_pasta_atual(arquivos_excecoes[app])
            if caminho_exc is not None:
                vigentes, erros_excecoes, _ = excecoes.carregar(caminho_exc, hoje)
        lista, ignorados = separar_ignorados(lista, vigentes)
        for e in erros_excecoes:
            print(f"::warning::{app}: {e}")
        casos, erro_prs = None, None
        if lista and app in repos:
            # Consultar os PRs é ajuda, não portão: erro aqui não derruba a auditoria.
            try:
                casos = casar_prs(lista, prs_dependabot(repos[app]))
            except (subprocess.CalledProcessError, KeyError, TypeError, ValueError) as erro:
                erro_prs = (getattr(erro, "stderr", "") or repr(erro)).strip()[-300:]
        tem_issue = bool(lista or ignorados)
        corpo = corpo_issue(app, lista, casos, erro_prs, ignorados, erros_excecoes) if tem_issue else ""
        if args.seco:
            estado = "seco"
            if tem_issue:
                print(f"\n===== issue de {app}: {titulo(app, lista, ignorados)}\n{corpo}\n=====\n")
        elif args.issues:
            estado = sincronizar_issue(args.issues, app, lista, corpo, ignorados)
        else:
            estado = "—"
        parados = "; ".join(
            f"#{pr['numero']} (CVE {caso['nota']}, transitiva {nomes})"
            for caso, pr, _, nomes in parados_por_transitiva(casos or [])
        ) or "—"
        contagem = f"{len(lista)}" + (f" (+{len(ignorados)} ignorada(s) por exceção)" if ignorados else "")
        resumo.append(f"| {app} | {contagem} | {pior(lista) or 'limpo'} | {estado} | {parados} |")
        print(f"{app}: {contagem} achado(s), pior {pior(lista) or 'nenhum'}; issue: {estado}")
        if lista and ORDEM[pior(lista)] >= limite:
            reprovados.append(app)
    if args.resumo:
        print("\n".join(["", *resumo, ""]))
    if reprovados:
        print(f"::error::severidade >= {args.fail_on} ou auditoria falha em: {', '.join(reprovados)}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
