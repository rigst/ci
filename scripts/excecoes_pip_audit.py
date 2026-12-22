#!/usr/bin/env python3
"""Exceção pontual, com prazo e motivo, para CVE sem correção no pip-audit.

    python excecoes_pip_audit.py aplicar --auditoria pip-audit.json --rotulo ambiente \\
        --codigo-pip-audit 1 --relatorio pip-audit-excecoes-ambiente.json
    python excecoes_pip_audit.py resumo pip-audit-excecoes-ambiente.json pip-audit-excecoes-lock.json

Por que existe: em 22/12/2026 o Pillow 13.0.0 ganhou a CVE-2026-137940 sem
versão corrigida publicada, numa parte (`ImageMath`) que nenhum app usa, e o
pip-audit reprovou todo PR de todo app com Pillow. A única saída era
`soft-fail: pip-audit`, que afrouxa a auditoria inteira. Este script deixa
ignorar UM advisory de UM pacote, por no máximo 30 dias, com motivo escrito.

O arquivo fica na raiz do app, versionado: `.pip-audit-excecoes.toml`.

    [[excecao]]
    id = "CVE-2026-137940"
    pacote = "pillow"
    motivo = "Falha no ImageMath, que o app não usa; sem versão corrigida."
    expira = 2027-01-21

Regras:

- `id` é CVE-, GHSA- ou PYSEC-; casa também com os aliases do achado (o
  pip-audit pode reportar o PYSEC ou o GHSA e não o CVE);
- `pacote` precisa casar com o pacote do achado (nome normalizado);
- `motivo` é obrigatório;
- `expira` (data TOML ou "AAAA-MM-DD") vale até o fim daquele dia, e não pode
  estar a mais de 30 dias de hoje;
- exceção vencida ou inválida reprova; achado coberto por exceção vigente vira
  aviso; exceção que não casou com nada vira aviso "pode remover".

Sem o arquivo, nada muda: o veredito é o código de saída do pip-audit.

`aplicar` audita um JSON do pip-audit e grava um relatório; `resumo` junta os
relatórios dos dois passos (ambiente e lock), imprime a seção Markdown das
ignoradas e avisa das exceções que não casaram em nenhum dos dois.
"""

import argparse
import datetime
import json
import pathlib
import re
import sys
import tomllib

ARQUIVO = ".pip-audit-excecoes.toml"
VALIDADE_MAXIMA = 30
ID_VALIDO = re.compile(
    r"^(CVE-\d{4}-\d{4,}|GHSA(-[23456789cfghjmpqrvwx]{4}){3}|PYSEC-\d{4}-\d+)$"
)
CHAVES = {"id", "pacote", "motivo", "expira"}


def nome_canonico(nome):
    return re.sub(r"[-_.]+", "-", nome).lower()


def _data(valor):
    if isinstance(valor, datetime.datetime):
        return None
    if isinstance(valor, datetime.date):
        return valor
    if isinstance(valor, str):
        try:
            return datetime.date.fromisoformat(valor.strip())
        except ValueError:
            return None
    return None


def _problemas(e, nome, hoje):
    """Mensagens de erro de uma entrada já reconhecida como tabela."""
    problemas = []
    sobrando = sorted(set(e) - CHAVES)
    if sobrando:
        problemas.append(f"{nome}: chave desconhecida {', '.join(sobrando)} (aceitas: {', '.join(sorted(CHAVES))})")
    if not ID_VALIDO.match(str(e.get("id", "")).strip()):
        problemas.append(f"{nome}: id {e.get('id')!r} inválido; use CVE-AAAA-NNNN, GHSA-xxxx-xxxx-xxxx ou PYSEC-AAAA-N")
    if not str(e.get("pacote", "")).strip():
        problemas.append(f"{nome}: sem `pacote`")
    if not str(e.get("motivo", "")).strip():
        problemas.append(f"{nome}: sem `motivo`; exceção precisa de justificativa escrita")
    problema_data = _problema_da_data(e.get("expira"), nome, hoje)
    if problema_data:
        problemas.append(problema_data)
    return problemas


def _problema_da_data(valor, nome, hoje):
    expira = _data(valor)
    limite = hoje + datetime.timedelta(days=VALIDADE_MAXIMA)
    if expira is None:
        return f"{nome}: `expira` ausente ou inválida ({valor!r}); use AAAA-MM-DD"
    if expira < hoje:
        return f"{nome} venceu em {expira.isoformat()}; atualize o pacote ou renove com justificativa"
    if expira > limite:
        return (
            f"{nome}: `expira` {expira.isoformat()} passa do máximo de {VALIDADE_MAXIMA} dias "
            f"(até {limite.isoformat()}); renove perto do vencimento, com motivo atualizado"
        )
    return ""


def validar(entradas, hoje):
    """(vigentes, erros). Cada vigente: dict com id, pacote, motivo, expira (date), dias."""
    if not isinstance(entradas, list):
        return [], [f"`excecao` precisa ser uma lista de tabelas (`[[excecao]]`) em {ARQUIVO}"]
    vigentes, erros = [], []
    for n, e in enumerate(entradas, 1):
        if not isinstance(e, dict):
            erros.append(f"exceção nº {n} não é uma tabela")
            continue
        id_ = str(e.get("id", "")).strip()
        problemas = _problemas(e, f"exceção de {id_ or f'nº {n}'}", hoje)
        if problemas:
            erros += problemas
            continue
        expira = _data(e["expira"])
        vigentes.append({
            "id": id_, "pacote": str(e["pacote"]).strip(), "motivo": str(e["motivo"]).strip(),
            "expira": expira, "dias": (expira - hoje).days,
        })
    return vigentes, erros


def carregar(caminho, hoje):
    """(vigentes, erros, existe). Arquivo ausente: ([], [], False)."""
    caminho = pathlib.Path(caminho)
    if not caminho.is_file():
        return [], [], False
    try:
        dados = tomllib.loads(caminho.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as erro:
        return [], [f"{caminho} não é TOML válido: {erro}"], True
    sobrando = sorted(set(dados) - {"excecao"})
    erros = [f"{caminho}: chave de topo desconhecida: {', '.join(sobrando)} (use `[[excecao]]`)"] if sobrando else []
    vigentes, erros_validacao = validar(dados.get("excecao", []), hoje)
    return vigentes, erros + erros_validacao, True


def cobre(excecao, pacote, ids):
    return nome_canonico(excecao["pacote"]) == nome_canonico(pacote) and excecao["id"] in ids


def separar(dados, vigentes):
    """(restantes, ignorados, ids usados) de uma saída JSON do pip-audit.

    Cada achado: pacote, versao, id, ids (id + aliases), correcao; ignorado
    também traz a exceção que o cobriu.
    """
    deps = dados.get("dependencies", dados if isinstance(dados, list) else [])
    restantes, ignorados, usados = [], [], set()
    for dep in deps:
        for v in dep.get("vulns") or []:
            ids = {v["id"], *(v.get("aliases") or [])}
            achado = {
                "pacote": dep.get("name", "?"),
                "versao": dep.get("version", "?"),
                "id": v["id"],
                "ids": sorted(ids),
                "correcao": v.get("fix_versions") or [],
            }
            exc = next((e for e in vigentes if cobre(e, achado["pacote"], ids)), None)
            if exc is None:
                restantes.append(achado)
            else:
                usados.add((exc["id"], nome_canonico(exc["pacote"])))
                ignorados.append({**achado, "excecao": exc})
    return restantes, ignorados, usados


def _chave(exc):
    return (exc["id"], nome_canonico(exc["pacote"]))


def _correcoes(a):
    return ", ".join(a["correcao"]) or "sem correção publicada"


def _imprimir_achados(restantes, ignorados, rotulo, saida):
    for a in restantes:
        saida(f"  {a['pacote']} {a['versao']}  {a['id']}  -> {_correcoes(a)}")
    for a in ignorados:
        exc = a["excecao"]
        saida(f"  {a['pacote']} {a['versao']}  {a['id']}  -> IGNORADA por exceção até {exc['expira'].isoformat()}")
        apelido = a["id"] if a["id"] == exc["id"] else f"{a['id']} ({exc['id']})"
        saida(
            f"::warning::{a['pacote']} {a['versao']} {apelido} ignorada por exceção "
            f"({rotulo}): {exc['motivo']} Vence em {exc['expira'].isoformat()} "
            f"(faltam {exc['dias']} dia(s))."
        )
    if restantes and rotulo == "lock":
        saida("Transitiva vulnerável: fixe a versão corrigida no requirements.txt e regenere o lock.")


def _veredito(existe, restantes, ignorados, erros, codigo_pip_audit):
    if not existe:
        return codigo_pip_audit
    if not restantes and not ignorados and codigo_pip_audit:
        # pip-audit falhou sem achado nenhum no JSON: não é vulnerabilidade, e
        # a exceção não tem o que perdoar.
        return codigo_pip_audit
    return 1 if restantes or erros else 0


def _relatorio(rotulo, existe, erros, ignorados, vigentes, usados):
    return {
        "rotulo": rotulo,
        "existe": existe,
        "erros": erros,
        "ignorados": [
            {**{k: a[k] for k in ("pacote", "versao", "id", "ids")},
             "motivo": a["excecao"]["motivo"], "expira": a["excecao"]["expira"].isoformat(),
             "dias": a["excecao"]["dias"]}
            for a in ignorados
        ],
        "excecoes": [
            {"id": e["id"], "pacote": e["pacote"], "expira": e["expira"].isoformat(),
             "usada": _chave(e) in usados}
            for e in vigentes
        ],
    }


def aplicar(caminho_auditoria, caminho_excecoes, rotulo, codigo_pip_audit, hoje, saida=print):
    """Veredito de um passo do pip-audit. Devolve (código de saída, relatório)."""
    vigentes, erros, existe = carregar(caminho_excecoes, hoje)
    auditoria = pathlib.Path(caminho_auditoria)
    if not auditoria.is_file():
        saida(f"pip-audit ({rotulo}) não gerou {auditoria}; veredito é o código de saída dele ({codigo_pip_audit}).")
        for e in erros:
            saida(f"::error::{e}")
        return (codigo_pip_audit or (1 if erros else 0)), None
    dados = json.loads(auditoria.read_text(encoding="utf-8"))
    deps = dados.get("dependencies", dados if isinstance(dados, list) else [])
    restantes, ignorados, usados = separar(dados, vigentes)
    vulneraveis = {d.get("name") for d in deps if d.get("vulns")}
    saida(f"{rotulo}: {len(deps)} pacote(s) auditado(s), {len(vulneraveis)} com vulnerabilidade conhecida.")
    _imprimir_achados(restantes, ignorados, rotulo, saida)
    for e in erros:
        saida(f"::error::{e}")
    codigo = _veredito(existe, restantes, ignorados, erros, codigo_pip_audit)
    if existe and codigo and not restantes and not ignorados:
        saida(f"pip-audit ({rotulo}) saiu com {codigo_pip_audit} sem achado no JSON; mantendo a falha.")
    if existe and not codigo and ignorados:
        saida(f"{rotulo}: todos os achados cobertos por exceção vigente; passo aprovado com aviso.")
    return codigo, _relatorio(rotulo, existe, erros, ignorados, vigentes, usados)


def _tabela_ignoradas(relatorios):
    ignorados = [(r["rotulo"], a) for r in relatorios for a in r["ignorados"]]
    if not ignorados:
        return []
    linhas = [
        "### pip-audit: ignoradas por exceção", "",
        "| passo | pacote | versão | advisory | vence em | faltam | motivo |",
        "|---|---|---|---|---|---|---|",
    ]
    for rotulo, a in ignorados:
        celulas = [rotulo, a["pacote"], a["versao"], a["id"], a["expira"], f"{a['dias']} dia(s)", a["motivo"]]
        linhas.append("| " + " | ".join(str(c).replace("|", "\\|") for c in celulas) + " |")
    return [*linhas, ""]


def _sem_uso(relatorios):
    """Exceções vigentes que não casaram com achado em NENHUM dos relatórios."""
    todas, usadas = {}, set()
    for e in (e for r in relatorios for e in r["excecoes"]):
        chave = (e["id"], nome_canonico(e["pacote"]))
        todas[chave] = e
        if e["usada"]:
            usadas.add(chave)
    return [todas[k] for k in sorted(set(todas) - usadas)]


def resumo(caminhos, saida=print, avisos=None):
    """Markdown das ignoradas nos dois passos; avisa (stderr) exceção que não casou com nada."""
    avisos = avisos or (lambda m: print(m, file=sys.stderr))
    relatorios = [
        json.loads(pathlib.Path(c).read_text(encoding="utf-8")) for c in caminhos if pathlib.Path(c).is_file()
    ]
    if not any(r["existe"] for r in relatorios):
        return
    linhas = _tabela_ignoradas(relatorios)
    sem_uso = _sem_uso(relatorios)
    for e in sem_uso:
        avisos(
            f"::warning::exceção de {e['id']} ({e['pacote']}) não casou com nenhum achado do pip-audit; "
            f"pode remover de {ARQUIVO}."
        )
    if sem_uso:
        linhas += ["Exceções sem achado (pode remover): " + ", ".join(f"`{e['id']}` ({e['pacote']})" for e in sem_uso), ""]
    erros = list(dict.fromkeys(e for r in relatorios for e in r["erros"]))
    if erros:
        linhas += [f"Exceções reprovadas em `{ARQUIVO}`:", "", *[f"- {e}" for e in erros], ""]
    if linhas:
        saida("\n".join(linhas))


def _dentro_da_pasta_atual(caminho):
    """Caminho resolvido se estiver dentro da pasta atual; None se não.

    O script só lê e grava arquivos do próprio job, na raiz do app (o mesmo
    cuidado do `auditar_locks.py`): argumento mal formado não faz ele ler, nem
    sobrescrever, um arquivo qualquer do runner.
    """
    base = pathlib.Path.cwd().resolve()
    alvo = (base / caminho).resolve()
    return alvo if alvo.is_relative_to(base) else None


def argumentos(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="comando", required=True)
    a = sub.add_parser("aplicar", help="Veredito de um passo do pip-audit com as exceções do app.")
    a.add_argument("--auditoria", required=True, help="JSON do pip-audit (--format json).")
    a.add_argument("--excecoes", default=ARQUIVO, help=f"Arquivo de exceções (padrão: {ARQUIVO}).")
    a.add_argument("--rotulo", default="ambiente", help="Nome do passo nas mensagens (ambiente, lock).")
    a.add_argument("--codigo-pip-audit", type=int, default=0, help="Código de saída do pip-audit.")
    a.add_argument("--relatorio", default="", help="Onde gravar o relatório JSON para o `resumo`.")
    a.add_argument("--hoje", type=datetime.date.fromisoformat, default=None, help="Data de referência (testes).")
    r = sub.add_parser("resumo", help="Seção Markdown das ignoradas e aviso de exceção sem uso.")
    r.add_argument("relatorios", nargs="*", help="Relatórios gravados pelo `aplicar`.")
    return p.parse_args(argv)


def main(argv=None):
    args = argumentos(argv)
    nomes = args.relatorios if args.comando == "resumo" else [args.auditoria, args.excecoes, args.relatorio or "."]
    caminhos = [_dentro_da_pasta_atual(c) for c in nomes]
    fora = [n for n, c in zip(nomes, caminhos, strict=True) if c is None]
    if fora:
        print(f"::error::caminho fora da pasta de trabalho: {', '.join(fora)}")
        return 2
    if args.comando == "resumo":
        resumo(caminhos)
        return 0
    auditoria, excecoes, relatorio_saida = caminhos
    hoje = args.hoje or datetime.datetime.now(datetime.UTC).date()
    codigo, relatorio = aplicar(auditoria, excecoes, args.rotulo, args.codigo_pip_audit, hoje)
    if args.relatorio and relatorio is not None:
        relatorio_saida.write_text(json.dumps(relatorio, ensure_ascii=False, indent=1), encoding="utf-8")
    return codigo


if __name__ == "__main__":
    sys.exit(main())
