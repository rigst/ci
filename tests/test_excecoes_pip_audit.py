"""Testes da exceção pontual de CVE no pip-audit (`scripts/excecoes_pip_audit.py`).

Sem rede: os JSON do pip-audit e os arquivos de exceção são montados aqui. A
data de referência é fixa (22/12/2026, o dia da CVE do Pillow).
"""

import datetime
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
SCRIPT = RAIZ / "scripts" / "excecoes_pip_audit.py"
sys.path.insert(0, str(RAIZ / "scripts"))

import excecoes_pip_audit as ex  # noqa: E402

HOJE = datetime.date(2026, 12, 22)


def saida(*deps):
    return {"dependencies": list(deps), "fixes": []}


def dep(nome, versao, *vulns):
    return {"name": nome, "version": versao, "vulns": list(vulns)}


def vuln(id_, aliases=(), fix=()):
    return {"id": id_, "aliases": list(aliases), "fix_versions": list(fix), "description": ""}


# Como o pip-audit reporta o Pillow: id PYSEC, com o CVE e o GHSA nos aliases.
PILLOW = dep("pillow", "13.0.0", vuln("PYSEC-2026-977", ["CVE-2026-137940", "GHSA-4r8f-9x2q-m7cv"]))
DJANGO_LIMPO = dep("django", "6.1.4")

TOML_PILLOW = '''
[[excecao]]
id = "CVE-2026-137940"
pacote = "Pillow"
motivo = "Falha no ImageMath, que o app não usa; sem versão corrigida publicada."
expira = {expira}
'''


class ValidarTests(unittest.TestCase):
    def _uma(self, **campos):
        base = {"id": "CVE-2026-137940", "pacote": "pillow", "motivo": "x", "expira": "2027-01-21"}
        base.update(campos)
        return ex.validar([{k: v for k, v in base.items() if v is not None}], HOJE)

    def test_excecao_valida_com_dias_restantes(self):
        vigentes, erros = self._uma()
        self.assertEqual(erros, [])
        self.assertEqual(vigentes[0]["dias"], 30)
        self.assertEqual(vigentes[0]["expira"], datetime.date(2027, 1, 21))

    def test_data_toml_nativa_tambem_vale(self):
        vigentes, erros = self._uma(expira=datetime.date(2027, 1, 1))
        self.assertEqual((len(vigentes), erros), (1, []))

    def test_vence_hoje_ainda_vale(self):
        vigentes, _ = self._uma(expira="2026-12-22")
        self.assertEqual(vigentes[0]["dias"], 0)

    def test_vencida_reprova_com_a_mensagem_combinada(self):
        vigentes, erros = self._uma(expira="2026-12-21")
        self.assertEqual(vigentes, [])
        self.assertEqual(erros, [
            "exceção de CVE-2026-137940 venceu em 2026-12-21; atualize o pacote ou renove com justificativa"
        ])

    def test_mais_de_30_dias_reprova(self):
        _, erros = self._uma(expira="2027-01-22")
        self.assertIn("passa do máximo de 30 dias (até 2027-01-21)", erros[0])
        _, erros = self._uma(expira="2099-12-31")
        self.assertTrue(erros)

    def test_sem_motivo_reprova(self):
        for motivo in (None, "", "   "):
            _, erros = self._uma(motivo=motivo)
            self.assertIn("sem `motivo`", erros[0], motivo)

    def test_sem_pacote_reprova(self):
        _, erros = self._uma(pacote=None)
        self.assertIn("sem `pacote`", erros[0])

    def test_ids_aceitos_e_recusados(self):
        for bom in ("CVE-2026-137940", "GHSA-4r8f-9x2q-m7cv", "PYSEC-2026-977"):
            self.assertEqual(self._uma(id=bom)[1], [], bom)
        for ruim in ("", "cve-2026-1", "CVE-26-1", "GHSA-aaaa-bbbb-cccc", "OSV-1", "*", "CVE-2026-*"):
            vigentes, erros = self._uma(id=ruim)
            self.assertEqual(vigentes, [], ruim)
            self.assertIn("inválido", erros[0], ruim)

    def test_chave_com_erro_de_digitacao_reprova(self):
        _, erros = self._uma(expire="2027-01-01")
        self.assertIn("chave desconhecida expire", erros[0])

    def test_data_invalida_reprova(self):
        _, erros = self._uma(expira="21/01/2027")
        self.assertIn("`expira` ausente ou inválida", erros[0])


class SepararTests(unittest.TestCase):
    def _vigentes(self, id_="CVE-2026-137940", pacote="pillow"):
        return ex.validar([{"id": id_, "pacote": pacote, "motivo": "m", "expira": "2027-01-01"}], HOJE)[0]

    def test_casa_pelo_alias(self):
        for id_ in ("CVE-2026-137940", "GHSA-4r8f-9x2q-m7cv", "PYSEC-2026-977"):
            restantes, ignorados, usados = ex.separar(saida(PILLOW, DJANGO_LIMPO), self._vigentes(id_))
            self.assertEqual((len(restantes), len(ignorados)), (0, 1), id_)
            self.assertEqual(usados, {(id_, "pillow")})

    def test_mesmo_id_em_outro_pacote_nao_casa(self):
        outro = dep("pillow-heif", "1.0", vuln("PYSEC-1", ["CVE-2026-137940"]))
        restantes, ignorados, _ = ex.separar(saida(outro), self._vigentes())
        self.assertEqual((len(restantes), len(ignorados)), (1, 0))

    def test_nome_do_pacote_normalizado(self):
        _, ignorados, _ = ex.separar(saida(PILLOW), self._vigentes(pacote="PILLOW"))
        self.assertEqual(len(ignorados), 1)

    def test_outra_cve_do_mesmo_pacote_continua_contando(self):
        duas = dep("pillow", "13.0.0", PILLOW["vulns"][0], vuln("CVE-2026-99999", fix=["13.0.1"]))
        restantes, ignorados, _ = ex.separar(saida(duas), self._vigentes())
        self.assertEqual([a["id"] for a in restantes], ["CVE-2026-99999"])
        self.assertEqual(len(ignorados), 1)


class AplicarTests(unittest.TestCase):
    def setUp(self):
        self.pasta = Path(tempfile.mkdtemp())
        self.mensagens = []

    def _aplicar(self, dados, toml=None, codigo=1, rotulo="lock"):
        auditoria = self.pasta / "pip-audit.json"
        if dados is not None:
            auditoria.write_text(json.dumps(dados), encoding="utf-8")
        excecoes = self.pasta / ex.ARQUIVO
        if toml is not None:
            excecoes.write_text(toml, encoding="utf-8")
        return ex.aplicar(auditoria, excecoes, rotulo, codigo, HOJE, saida=self.mensagens.append)

    def _texto(self):
        return "\n".join(self.mensagens)

    def test_sem_arquivo_nada_muda(self):
        codigo, relatorio = self._aplicar(saida(PILLOW), codigo=1)
        self.assertEqual(codigo, 1)
        self.assertFalse(relatorio["existe"])
        self.assertIn("pillow 13.0.0  PYSEC-2026-977  -> sem correção publicada", self._texto())
        self.assertNotIn("::warning::", self._texto())
        codigo, _ = self._aplicar(saida(DJANGO_LIMPO), codigo=0)
        self.assertEqual(codigo, 0)

    def test_excecao_vigente_vira_aviso_e_aprova(self):
        codigo, relatorio = self._aplicar(saida(PILLOW, DJANGO_LIMPO), TOML_PILLOW.format(expira="2027-01-21"))
        self.assertEqual(codigo, 0, self._texto())
        aviso = [m for m in self.mensagens if m.startswith("::warning::")]
        self.assertEqual(len(aviso), 1)
        self.assertIn("PYSEC-2026-977", aviso[0])  # o id que o pip-audit reportou
        self.assertIn("ImageMath", aviso[0])
        self.assertIn("faltam 30 dia(s)", aviso[0])
        self.assertEqual(relatorio["ignorados"][0]["expira"], "2027-01-21")
        self.assertTrue(relatorio["excecoes"][0]["usada"])

    def test_excecao_vencida_reprova(self):
        codigo, _ = self._aplicar(saida(PILLOW), TOML_PILLOW.format(expira="2026-12-01"))
        self.assertEqual(codigo, 1)
        self.assertIn("::error::exceção de CVE-2026-137940 venceu em 2026-12-01", self._texto())
        self.assertIn("pillow 13.0.0  PYSEC-2026-977  -> sem correção publicada", self._texto())

    def test_excecao_vencida_reprova_mesmo_sem_achado(self):
        codigo, _ = self._aplicar(saida(DJANGO_LIMPO), TOML_PILLOW.format(expira="2026-12-01"), codigo=0)
        self.assertEqual(codigo, 1)

    def test_excecao_longa_reprova(self):
        codigo, _ = self._aplicar(saida(PILLOW), TOML_PILLOW.format(expira="2099-01-01"))
        self.assertEqual(codigo, 1)
        self.assertIn("máximo de 30 dias", self._texto())

    def test_achado_nao_coberto_continua_reprovando(self):
        outra = dep("brotli", "1.2.0", vuln("PYSEC-1", ["CVE-2026-111497"], ["1.2.1"]))
        codigo, _ = self._aplicar(saida(PILLOW, outra), TOML_PILLOW.format(expira="2027-01-21"))
        self.assertEqual(codigo, 1)
        self.assertIn("brotli 1.2.0  PYSEC-1  -> 1.2.1", self._texto())
        self.assertIn("Transitiva vulnerável", self._texto())

    def test_toml_quebrado_reprova(self):
        codigo, _ = self._aplicar(saida(DJANGO_LIMPO), "[[excecao]\nid=", codigo=0)
        self.assertEqual(codigo, 1)
        self.assertIn("não é TOML válido", self._texto())

    def test_tabela_de_topo_errada_reprova(self):
        codigo, _ = self._aplicar(saida(DJANGO_LIMPO), TOML_PILLOW.format(expira="2027-01-01").replace("excecao", "excecoes"), codigo=0)
        self.assertEqual(codigo, 1)
        self.assertIn("chave de topo desconhecida: excecoes", self._texto())

    def test_pip_audit_falhou_sem_json(self):
        codigo, relatorio = self._aplicar(None, TOML_PILLOW.format(expira="2027-01-21"), codigo=2)
        self.assertEqual((codigo, relatorio), (2, None))

    def test_pip_audit_falhou_sem_achado_mantem_a_falha(self):
        codigo, _ = self._aplicar(saida(DJANGO_LIMPO), TOML_PILLOW.format(expira="2027-01-21"), codigo=1)
        self.assertEqual(codigo, 1)

    def test_inline_table_tambem_vale(self):
        toml = ('excecao = [{id = "GHSA-4r8f-9x2q-m7cv", pacote = "pillow", '
                'motivo = "ImageMath não usado", expira = "2027-01-05"}]\n')
        codigo, _ = self._aplicar(saida(PILLOW), toml)
        self.assertEqual(codigo, 0, self._texto())


class ResumoTests(unittest.TestCase):
    def _relatorio(self, pasta, nome, dados, toml):
        (pasta / "a.json").write_text(json.dumps(dados), encoding="utf-8")
        (pasta / "e.toml").write_text(toml, encoding="utf-8")
        _, rel = ex.aplicar(pasta / "a.json", pasta / "e.toml", nome, 1, HOJE, saida=lambda m: None)
        destino = pasta / f"{nome}.json"
        destino.write_text(json.dumps(rel), encoding="utf-8")
        return destino

    def test_secao_das_ignoradas_e_aviso_so_se_nao_casou_em_nenhum_passo(self):
        pasta = Path(tempfile.mkdtemp())
        toml = TOML_PILLOW.format(expira="2027-01-21") + TOML_PILLOW.format(expira="2027-01-21").replace(
            "CVE-2026-137940", "CVE-2026-55555")
        # O Pillow vulnerável só está no lock; o ambiente já resolve outra coisa.
        amb = self._relatorio(pasta, "ambiente", saida(DJANGO_LIMPO), toml)
        lock = self._relatorio(pasta, "lock", saida(PILLOW), toml)
        md, avisos = [], []
        ex.resumo([amb, lock, pasta / "nao-existe.json"], saida=md.append, avisos=avisos.append)
        texto = "\n".join(md)
        self.assertIn("### pip-audit: ignoradas por exceção", texto)
        self.assertIn("| lock | pillow | 13.0.0 | PYSEC-2026-977 | 2027-01-21 | 30 dia(s) |", texto)
        self.assertEqual(len(avisos), 1)
        self.assertIn("CVE-2026-55555", avisos[0])
        self.assertIn("pode remover", avisos[0])

    def test_sem_arquivo_resumo_vazio(self):
        pasta = Path(tempfile.mkdtemp())
        (pasta / "a.json").write_text(json.dumps(saida(PILLOW)), encoding="utf-8")
        _, rel = ex.aplicar(pasta / "a.json", pasta / "nao.toml", "lock", 1, HOJE, saida=lambda m: None)
        (pasta / "r.json").write_text(json.dumps(rel), encoding="utf-8")
        md = []
        ex.resumo([pasta / "r.json"], saida=md.append, avisos=md.append)
        self.assertEqual(md, [])


class LinhaDeComandoTests(unittest.TestCase):
    def test_aplicar_grava_relatorio_e_devolve_o_veredito(self):
        pasta = Path(tempfile.mkdtemp())
        (pasta / "pip-audit.json").write_text(json.dumps(saida(PILLOW)), encoding="utf-8")
        (pasta / ex.ARQUIVO).write_text(TOML_PILLOW.format(expira="2027-01-21"), encoding="utf-8")
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "aplicar", "--auditoria", "pip-audit.json", "--codigo-pip-audit", "1",
             "--relatorio", "rel.json", "--hoje", "2026-12-22"],
            capture_output=True, text=True, check=False, cwd=pasta,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("::warning::", r.stdout)
        self.assertEqual(json.loads((pasta / "rel.json").read_text())["ignorados"][0]["id"], "PYSEC-2026-977")
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "aplicar", "--auditoria", "pip-audit.json", "--codigo-pip-audit", "1",
             "--hoje", "2027-01-22"],
            capture_output=True, text=True, check=False, cwd=pasta,
        )
        self.assertEqual(r.returncode, 1)
        self.assertIn("venceu em 2027-01-21", r.stdout)

    def test_caminho_fora_da_pasta_de_trabalho_e_recusado(self):
        pasta = Path(tempfile.mkdtemp())
        fora = Path(tempfile.mkdtemp()) / "pip-audit.json"
        fora.write_text(json.dumps(saida()), encoding="utf-8")
        for args in (["aplicar", "--auditoria", str(fora)],
                     ["aplicar", "--auditoria", "a.json", "--relatorio", "../r.json"],
                     ["resumo", str(fora)]):
            r = subprocess.run([sys.executable, str(SCRIPT), *args],
                               capture_output=True, text=True, check=False, cwd=pasta)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn("::error::caminho fora da pasta de trabalho", r.stdout)


if __name__ == "__main__":
    unittest.main()
