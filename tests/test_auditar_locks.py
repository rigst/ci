"""Testes da auditoria agendada dos locks (`scripts/auditar_locks.py`).

Sem rede: a severidade e as respostas da API do GitHub (PRs, checks,
comentários) são injetadas, e as issues não são tocadas (sem --issues).
"""

import datetime
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
SCRIPT = RAIZ / "scripts" / "auditar_locks.py"
sys.path.insert(0, str(RAIZ / "scripts"))

import auditar_locks as al  # noqa: E402
import excecoes_pip_audit as ex  # noqa: E402


def saida(*deps):
    return {"dependencies": list(deps), "fixes": []}


def dep(nome, versao, *vulns):
    return {"name": nome, "version": versao, "vulns": list(vulns)}


def vuln(id_, aliases=(), fix=("9.9",)):
    return {"id": id_, "aliases": list(aliases), "fix_versions": list(fix), "description": ""}


# Formato real do pip-audit 2.10 sobre o lock do sistema_arq: o mesmo advisory
# do brotli vem duas vezes, uma por id, com os aliases cruzados.
BROTLI_DUPLICADO = saida(
    dep("brotli", "1.2.0",
        vuln("PYSEC-2026-4322", ["GHSA-9v8h-qqgm-4m35", "PYSEC-2026-4323", "CVE-2026-111497"], ["1.2.1"]),
        vuln("PYSEC-2026-4322", ["GHSA-9v8h-qqgm-4m35", "CVE-2026-111497", "PYSEC-2026-4323"], ["1.2.1"])),
    dep("django", "6.1.1"),
)


class AchadosTests(unittest.TestCase):
    def test_advisory_repetido_conta_uma_vez(self):
        lista = al.achados(BROTLI_DUPLICADO)
        self.assertEqual(len(lista), 1)
        self.assertEqual(lista[0]["ghsa"], ["GHSA-9v8h-qqgm-4m35"])
        self.assertEqual(lista[0]["cve"], ["CVE-2026-111497"])

    def test_advisories_diferentes_do_mesmo_pacote_contam_separado(self):
        dados = saida(dep("pypdf", "6.20.1", vuln("CVE-1", ["GHSA-a"]), vuln("CVE-2", ["GHSA-b"])))
        self.assertEqual(len(al.achados(dados)), 2)

    def test_lock_limpo(self):
        self.assertEqual(al.achados(saida(dep("django", "6.1.1"))), [])


class ClassificarTests(unittest.TestCase):
    def test_pega_a_pior_nota_entre_os_ghsa(self):
        lista = al.achados(saida(dep("x", "1", vuln("CVE-1", ["GHSA-a", "GHSA-b"]))))
        notas = {"GHSA-a": "medium", "GHSA-b": "critical"}
        al.classificar(lista, consultar=notas.get)
        self.assertEqual(lista[0]["severidade"], "critical")

    def test_sem_ghsa_conta_como_alta(self):
        lista = al.achados(saida(dep("x", "1", vuln("PYSEC-1"))))
        al.classificar(lista, consultar=lambda g: "")
        self.assertEqual(lista[0]["severidade"], "high")
        self.assertTrue(lista[0]["sem_nota"])


class CorpoTests(unittest.TestCase):
    def test_versao_minima_para_zerar_e_a_maior_correcao(self):
        dados = saida(dep("pypdf", "6.20.1",
                          vuln("CVE-1", ["GHSA-a"], ["6.21.0"]),
                          vuln("CVE-2", ["GHSA-b"], ["6.21.3"]),
                          vuln("CVE-3", ["GHSA-c"], ["6.9.0"])))
        lista = al.classificar(al.achados(dados), consultar=lambda g: "high")
        corpo = al.corpo_issue("divisor", lista)
        self.assertIn("`pypdf>=6.21.3`", corpo)
        self.assertEqual(al.titulo("divisor", lista), "[auditoria] divisor: 3 vulnerabilidade(s) no lock da main (pior: high)")


AGORA = datetime.datetime(2026, 12, 17, 12, 0, tzinfo=datetime.UTC)
COMENTARIO_JITER = (
    "<!-- automerge-cve -->\n**Auto-merge de CVE: não.** Fica para revisão humana, porque:\n\n"
    "- pacote do lock `jiter` muda de versão maior (0.18.0 → 0.19.0)"
)
PATCH_DJANGO = "@@ -1,3 +1,3 @@\n-django==6.1.2\n+django==6.1.4\n anthropic==2.3.0"


def pr_api(n, ref, criado, titulo="deps: bump", autor="dependabot[bot]"):
    return {"number": n, "html_url": f"https://github.com/rigst/app/pull/{n}", "title": titulo,
            "created_at": criado, "user": {"login": autor}, "head": {"ref": ref, "sha": f"sha{n}"}}


def check(nome, conclusao="success", status="completed"):
    return {"name": nome, "status": status, "conclusion": conclusao,
            "html_url": f"https://github.com/rigst/app/actions/runs/1/job/{abs(hash(nome)) % 1000}"}


class ApiFalsa:
    """Responde caminhos da API do GitHub a partir de um dicionário; registra as chamadas."""

    def __init__(self, respostas):
        self.respostas = respostas
        self.chamadas = []

    def __call__(self, caminho):
        self.chamadas.append(caminho)
        for prefixo, valor in self.respostas.items():
            if caminho.startswith(prefixo):
                return valor
        raise AssertionError(f"caminho inesperado: {caminho}")


def api_dojo(comentarios=(COMENTARIO_JITER,), checks=None):
    """dojo #70 como estava em 17/12/2026: django 6.1.2 → 6.1.4, verde, parado pelo jiter."""
    return ApiFalsa({
        "repos/rigst/dojo/pulls?state=open": [
            pr_api(70, "dependabot/pip/django-6.1.4", "2026-12-13T06:14:05Z", "deps: bump django from 6.1.2 to 6.1.4"),
            pr_api(65, "dependabot/github_actions/actions-57a4b98239", "2026-11-15T15:22:48Z"),
            pr_api(9, "feature/x", "2026-12-01T00:00:00Z", autor="rod"),
        ],
        "repos/rigst/dojo/commits/sha70/check-runs": {"check_runs": checks if checks is not None else [
            check("ci / pytest + cobertura"), check("lock / regenerar lock"), check("ci / layout (Playwright)", "skipped"),
        ]},
        "repos/rigst/dojo/pulls/70/files": [
            {"filename": "requirements.txt", "patch": PATCH_DJANGO},
            {"filename": "requirements.lock", "patch": "-jiter==0.18.0 \\\n+jiter==0.19.0 \\\n+Django==6.1.4 \\"},
        ],
        "repos/rigst/dojo/issues/70/comments": [{"body": "Quality Gate passed"}, *({"body": c} for c in comentarios)],
    })


def achados_django(nota="critical", fix=("6.1.4",)):
    lista = al.achados(saida(dep("Django", "6.1.2", vuln("PYSEC-2026-9", ["GHSA-dj", "CVE-2026-9"], fix))))
    return al.classificar(lista, consultar=lambda g: nota)


class PrsDependabotTests(unittest.TestCase):
    def test_so_prs_de_pip_do_dependabot(self):
        prs = al.prs_dependabot("rigst/dojo", api=api_dojo(), agora=AGORA)
        self.assertEqual([p["numero"] for p in prs], [70])
        pr = prs[0]
        self.assertEqual(pr["dias"], 4)
        self.assertEqual(pr["ci"], "verde")
        self.assertEqual(pr["bumps"], {"django": "6.1.4", "jiter": "0.19.0"})
        self.assertEqual(pr["motivos"], ["pacote do lock `jiter` muda de versão maior (0.18.0 → 0.19.0)"])

    def test_ci_vermelho_lista_os_jobs_que_falharam(self):
        checks = [check("ci / pytest + cobertura", "failure"), check("ci / e2e (Playwright)", "failure"),
                  check("ci / ruff (lint)")]
        pr = al.prs_dependabot("rigst/dojo", api=api_dojo(comentarios=(), checks=checks), agora=AGORA)[0]
        self.assertEqual(pr["ci"], "vermelho")
        self.assertEqual([n for n, _ in pr["falhas"]], ["ci / e2e (Playwright)", "ci / pytest + cobertura"])
        self.assertIsNone(pr["motivos"])

    def test_ci_rodando_e_sem_ci(self):
        self.assertEqual(al.estado_ci([check("ci / CI", None, "in_progress")])[0], "rodando")
        self.assertEqual(al.estado_ci([])[0], "sem CI")

    def test_ultimo_comentario_de_automerge_e_o_que_vale(self):
        velho = "<!-- automerge-cve -->\n**Auto-merge de CVE: não.** ...\n\n- o lock do PR traz vulnerabilidade nova: x"
        motivos = al.motivos_automerge([{"body": velho}, {"body": COMENTARIO_JITER}])
        self.assertEqual(len(motivos), 1)
        self.assertIn("jiter", motivos[0])


class CasarPrsTests(unittest.TestCase):
    def _casos(self, nota="critical", fix=("6.1.4",), **kw):
        prs = al.prs_dependabot("rigst/dojo", api=api_dojo(**kw), agora=AGORA)
        return al.casar_prs(achados_django(nota, fix), prs)

    def test_pr_que_sobe_o_pacote_vulneravel_e_casado(self):
        caso = self._casos()[0]
        self.assertEqual(caso["alvo"], "6.1.4")
        (pr, nova, corrige), = caso["prs"]
        self.assertEqual((pr["numero"], nova, corrige), (70, "6.1.4", True))

    def test_pr_que_nao_chega_na_correcao(self):
        (_, _, corrige), = self._casos(fix=("6.1.5",))[0]["prs"]
        self.assertFalse(corrige)

    def test_corpo_destaca_cve_critica_parada_por_transitiva_no_topo(self):
        corpo = al.corpo_issue("dojo", achados_django(), self._casos())
        primeira = corpo.splitlines()[0:2]
        self.assertEqual(primeira[0], "> [!CAUTION]")
        self.assertIn("CVE critical parada por causa de transitiva `jiter` (0.18.0 → 0.19.0)", primeira[1])
        self.assertIn("[#70](https://github.com/rigst/app/pull/70)", primeira[1])
        self.assertIn("aberto há 4 dia(s)", primeira[1])
        self.assertIn("Revise e faça merge", primeira[1])
        self.assertIn("### PRs do Dependabot que resolvem", corpo)
        self.assertIn("auto-merge recusou: pacote do lock `jiter`", corpo)

    def test_cve_media_nao_vai_para_o_topo(self):
        corpo = al.corpo_issue("dojo", achados_django("medium"), self._casos(nota="medium"))
        self.assertNotIn("[!CAUTION]", corpo)
        self.assertIn("[#70]", corpo)

    def test_outro_motivo_alem_da_transitiva_nao_vai_para_o_topo(self):
        outro = COMENTARIO_JITER + "\n- atualiza dependência direta sem CVE na main (não é só correção): anthropic"
        corpo = al.corpo_issue("dojo", achados_django(), self._casos(comentarios=(outro,)))
        self.assertNotIn("[!CAUTION]", corpo)

    def test_lock_que_nao_regenerou_aponta_o_job_e_o_que_fazer(self):
        # Caso do dracma: o lock-dependabot caiu com EOF de SSL no PyPI e o PR ficou vermelho.
        casos = self._casos(comentarios=(), checks=[check("lock / regenerar lock", "failure"),
                                                     check("ci / lock com hashes", "failure")])
        corpo = al.corpo_issue("dracma", achados_django(), casos)
        self.assertIn("vermelho: [ci / lock com hashes](", corpo)
        self.assertIn("[lock / regenerar lock](", corpo)
        self.assertIn("o lock não foi regenerado: veja o log do job", corpo)
        self.assertNotIn("[!CAUTION]", corpo)

    def test_pacote_sem_pr_pede_correcao_a_mao(self):
        lista = al.classificar(al.achados(saida(dep("brotli", "1.2.0", vuln("PYSEC-1", ["GHSA-b"], ["1.2.1"])))),
                               consultar=lambda g: "high")
        casos = al.casar_prs(lista, al.prs_dependabot("rigst/dojo", api=api_dojo(), agora=AGORA))
        corpo = al.corpo_issue("dojo", lista, casos)
        self.assertIn("| brotli | nenhum PR aberto do Dependabot sobe este pacote |", corpo)

    def test_erro_na_api_vira_aviso_no_corpo(self):
        corpo = al.corpo_issue("dojo", achados_django(), None, "HTTP 502")
        self.assertIn("Não consegui consultar os PRs do Dependabot do app: HTTP 502", corpo)
        self.assertIn("| critical | Django |", corpo)

    def test_sem_repo_o_corpo_fica_como_antes(self):
        self.assertNotIn("PRs do Dependabot", al.corpo_issue("dojo", achados_django()))


PILLOW = saida(dep("pillow", "13.0.0", vuln("PYSEC-2026-977", ["CVE-2026-137940", "GHSA-4r8f-9x2q-m7cv"], [])))
EXCECAO_PILLOW = (
    '[[excecao]]\nid = "CVE-2026-137940"\npacote = "pillow"\n'
    'motivo = "ImageMath, que o app não usa"\nexpira = {expira}\n'
)
HOJE = datetime.date(2026, 12, 22)


class ExcecoesTests(unittest.TestCase):
    def _vigentes(self, expira="2027-01-21"):
        return ex.validar([{"id": "CVE-2026-137940", "pacote": "pillow", "motivo": "ImageMath não usado",
                            "expira": expira}], HOJE)

    def test_vigente_tira_da_contagem_e_marca_na_issue(self):
        lista = al.classificar(al.achados(PILLOW), consultar=lambda g: "high")
        vigentes, erros = self._vigentes()
        contam, ignorados = al.separar_ignorados(lista, vigentes)
        self.assertEqual((contam, len(ignorados), erros), ([], 1, []))
        corpo = al.corpo_issue("trilhas", contam, ignorados=ignorados)
        self.assertIn("Nenhum achado conta", corpo)
        self.assertIn("| high | pillow | 13.0.0 | GHSA-4r8f-9x2q-m7cv | ignorada até 2027-01-21: ImageMath não usado |", corpo)
        self.assertEqual(
            al.titulo("trilhas", contam, ignorados),
            "[auditoria] trilhas: 0 vulnerabilidade(s) no lock da main + 1 ignorada(s) por exceção até 2027-01-21",
        )

    def test_vencida_volta_a_contar_e_a_issue_diz_por_que(self):
        lista = al.classificar(al.achados(PILLOW), consultar=lambda g: "high")
        vigentes, erros = self._vigentes("2026-12-01")
        contam, ignorados = al.separar_ignorados(lista, vigentes)
        self.assertEqual((len(contam), ignorados), (1, []))
        corpo = al.corpo_issue("trilhas", contam, ignorados=ignorados, erros_excecoes=erros)
        self.assertIn("| high | pillow | 13.0.0 |", corpo)
        self.assertIn("**Exceções que não valem**", corpo)
        self.assertIn("exceção de CVE-2026-137940 venceu em 2026-12-01", corpo)


class LinhaDeComandoTests(unittest.TestCase):
    def _rodar(self, *apps, fail_on="high", excecoes=None):
        pasta = Path(tempfile.mkdtemp())
        args = []
        for nome, dados in apps:
            arquivo = pasta / f"{nome}.json"
            if dados is not None:
                arquivo.write_text(json.dumps(dados), encoding="utf-8")
            args += ["--app", f"{nome}={arquivo.name}"]
        for nome, toml in (excecoes or {}).items():
            (pasta / f"{nome}.toml").write_text(toml, encoding="utf-8")
            args += ["--excecoes", f"{nome}={nome}.toml"]
        return subprocess.run([sys.executable, str(SCRIPT), *args, "--fail-on", fail_on, "--hoje", "2026-12-22",
                               "--resumo"], capture_output=True, text=True, check=False, cwd=pasta)

    def test_excecao_vigente_nao_reprova_e_vencida_reprova(self):
        # Sem GHSA não há consulta de rede: a nota cai em "high" sozinha.
        dados = saida(dep("pillow", "13.0.0", vuln("PYSEC-2026-977", ["CVE-2026-137940"], [])))
        r = self._rodar(("trilhas", dados), excecoes={"trilhas": EXCECAO_PILLOW.format(expira='"2027-01-21"')})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("| trilhas | 0 (+1 ignorada(s) por exceção) | limpo |", r.stdout)
        r = self._rodar(("trilhas", dados), excecoes={"trilhas": EXCECAO_PILLOW.format(expira='"2026-12-21"')})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("::warning::trilhas: exceção de CVE-2026-137940 venceu em 2026-12-21", r.stdout)

    def test_tudo_limpo_sai_zero(self):
        r = self._rodar(("a", saida(dep("django", "6.1.1"))), ("b", saida()))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_auditoria_que_nao_rodou_reprova_em_vez_de_passar_como_limpa(self):
        r = self._rodar(("a", saida()), ("b", None))
        self.assertEqual(r.returncode, 1)
        self.assertIn("b", r.stdout)

    def test_fail_on_nunca_so_relata(self):
        # Sem GHSA não há consulta de rede: a nota cai em "high" sozinha.
        r = self._rodar(("a", saida(dep("x", "1", vuln("PYSEC-1")))), fail_on="nunca")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_caminho_fora_da_pasta_de_trabalho_nao_e_lido(self):
        pasta = Path(tempfile.mkdtemp())
        fora = Path(tempfile.mkdtemp()) / "limpo.json"
        fora.write_text(json.dumps(saida()), encoding="utf-8")
        r = subprocess.run([sys.executable, str(SCRIPT), "--app", f"a={fora}"],
                           capture_output=True, text=True, check=False, cwd=pasta)
        self.assertEqual(r.returncode, 1)
        self.assertIn("::error::", r.stdout)

    def test_achado_alto_reprova(self):
        r = self._rodar(("a", saida(dep("x", "1", vuln("PYSEC-1")))))
        self.assertEqual(r.returncode, 1)
        self.assertIn("::error::", r.stdout)


if __name__ == "__main__":
    unittest.main()
