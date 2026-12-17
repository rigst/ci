"""Testes da rede do gerador de lock (`scripts/gerar_lock.py`).

Sem rede: o `urlopen` e o `subprocess.run` são substituídos, e a espera entre
tentativas é registrada em vez de dormida.

O caso real que motivou: no dracma, o `lock-dependabot` do PR de CVE do Django
caiu com `URLError: [SSL: UNEXPECTED_EOF_WHILE_READING]` numa única consulta ao
PyPI e não tentou de novo; o PR ficou vermelho até alguém reparar.
"""

import http.client
import io
import json
import ssl
import subprocess
import sys
import unittest
import urllib.error
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ / "scripts"))

import gerar_lock as gl  # noqa: E402

RESPOSTA = {"urls": [{"digests": {"sha256": "bb"}}, {"digests": {"sha256": "aa"}}]}


def resposta(dados=RESPOSTA):
    return io.BytesIO(json.dumps(dados).encode())


def http_erro(codigo):
    return urllib.error.HTTPError("https://pypi.org/x", codigo, "erro", {}, None)


EOF_SSL = urllib.error.URLError(ssl.SSLError("[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol"))


class UrlopenFalso:
    """Levanta os erros da fila, na ordem, e depois responde."""

    def __init__(self, *erros, dados=RESPOSTA):
        self.erros = list(erros)
        self.dados = dados
        self.chamadas = []

    def __call__(self, url, timeout=None):
        self.chamadas.append((url, timeout))
        if self.erros:
            raise self.erros.pop(0)
        return resposta(self.dados)


class HashesDeTests(unittest.TestCase):
    def setUp(self):
        self.esperas = []
        self.stderr = sys.stderr
        sys.stderr = io.StringIO()

    def tearDown(self):
        sys.stderr = self.stderr

    def _hashes(self, abrir):
        return gl.hashes_de("django", "6.1.4", abrir=abrir, dormir=self.esperas.append)

    def test_sucesso_de_primeira_com_timeout_explicito(self):
        abrir = UrlopenFalso()
        self.assertEqual(self._hashes(abrir), ["aa", "bb"])
        self.assertEqual(abrir.chamadas, [("https://pypi.org/pypi/django/6.1.4/json", gl.TIMEOUT)])
        self.assertEqual(self.esperas, [])

    def test_eof_de_ssl_tenta_de_novo(self):
        abrir = UrlopenFalso(EOF_SSL, EOF_SSL)
        self.assertEqual(self._hashes(abrir), ["aa", "bb"])
        self.assertEqual(len(abrir.chamadas), 3)
        self.assertEqual(self.esperas, [2, 4])
        self.assertIn("UNEXPECTED_EOF_WHILE_READING", sys.stderr.getvalue())

    def test_transitorios_diversos_tentam_de_novo(self):
        for erro in (TimeoutError("timed out"), http_erro(429), http_erro(503), http_erro(502),
                     ConnectionResetError(), http.client.IncompleteRead(b"")):
            with self.subTest(erro=erro):
                self.esperas.clear()
                self.assertEqual(self._hashes(UrlopenFalso(erro)), ["aa", "bb"])
                self.assertEqual(self.esperas, [2])

    def test_desiste_depois_de_cinco_tentativas_com_backoff(self):
        abrir = UrlopenFalso(*[EOF_SSL] * 5)
        with self.assertRaises(SystemExit) as ctx:
            self._hashes(abrir)
        self.assertEqual(len(abrir.chamadas), 5)
        self.assertEqual(self.esperas, [2, 4, 8, 16])
        self.assertIn("depois de 5 tentativas", str(ctx.exception))

    def test_404_falha_na_hora(self):
        abrir = UrlopenFalso(http_erro(404))
        with self.assertRaises(SystemExit) as ctx:
            self._hashes(abrir)
        self.assertEqual(len(abrir.chamadas), 1)
        self.assertEqual(self.esperas, [])
        self.assertIn("404", str(ctx.exception))

    def test_outro_4xx_tambem_e_definitivo(self):
        abrir = UrlopenFalso(http_erro(403))
        with self.assertRaises(SystemExit):
            self._hashes(abrir)
        self.assertEqual(len(abrir.chamadas), 1)

    def test_versao_sem_artefato_falha_sem_retry(self):
        abrir = UrlopenFalso(dados={"urls": []})
        with self.assertRaises(SystemExit) as ctx:
            self._hashes(abrir)
        self.assertEqual(len(abrir.chamadas), 1)
        self.assertIn("sem artefatos", str(ctx.exception))


class ResolverTests(unittest.TestCase):
    """O pip roda como subprocesso; a saída dele decide se vale tentar de novo."""

    def setUp(self):
        self.esperas = []
        self.stderr = sys.stderr
        sys.stderr = io.StringIO()

    def tearDown(self):
        sys.stderr = self.stderr

    def _resolver(self, *saidas):
        """saidas: (código, stderr) de cada chamada ao pip, em ordem."""
        fila = list(saidas)
        chamadas = []

        def rodar(cmd, **kw):
            chamadas.append(cmd)
            codigo, err = fila.pop(0)
            return subprocess.CompletedProcess(cmd, codigo, "", err)

        gl.resolver(["django==6.1.4"], "3.12", "/tmp/relatorio.json", rodar=rodar, dormir=self.esperas.append)
        return chamadas

    def test_passa_retries_e_timeout_ao_pip(self):
        cmd = self._resolver((0, ""))[0]
        self.assertIn("--retries", cmd)
        self.assertEqual(cmd[cmd.index("--timeout") + 1], str(gl.TIMEOUT))

    def test_erro_de_rede_do_pip_tenta_de_novo(self):
        rede = (
            "WARNING: Retrying (Retry(total=4, connect=None, read=None)) after connection broken by "
            "'SSLError(SSLEOFError(8, '[SSL: UNEXPECTED_EOF_WHILE_READING]'))'\n"
            "ERROR: Could not find a version that satisfies the requirement django==6.1.4"
        )
        chamadas = self._resolver((1, rede), (0, ""))
        self.assertEqual(len(chamadas), 2)
        self.assertEqual(self.esperas, [2])

    def test_conflito_de_resolucao_falha_na_hora(self):
        conflito = "ERROR: ResolutionImpossible: for help visit https://pip.pypa.io/..."
        with self.assertRaises(SystemExit):
            self._resolver((1, conflito))
        self.assertEqual(self.esperas, [])

    def test_versao_inexistente_sem_sinal_de_rede_falha_na_hora(self):
        with self.assertRaises(SystemExit):
            self._resolver((1, "ERROR: No matching distribution found for django==99.0"))
        self.assertEqual(self.esperas, [])


class TransitorioTests(unittest.TestCase):
    def test_classificacao(self):
        self.assertTrue(gl.transitorio(EOF_SSL))
        self.assertTrue(gl.transitorio(http_erro(500)))
        self.assertFalse(gl.transitorio(http_erro(404)))
        self.assertFalse(gl.transitorio(ValueError("json quebrado")))


if __name__ == "__main__":
    unittest.main()
