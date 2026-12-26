import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from podcast_automation.geradorResumoSessao import GeradorResumoSessao


class _DummyStorage:
    identity = {"adapter": "dummy"}

    def getObject(self, key: str) -> bytes:
        raise KeyError(key)

    def getObjectIfExists(self, key: str) -> bytes | None:
        return None

    def list_objects(self, prefix: str) -> list[dict]:
        return []

    def putObject(self, key: str, data: bytes | str, content_type: str) -> None:
        pass

    def public_url(self, key: str) -> str:
        return f"https://example.invalid/{key}"


class GeradorResumoSessaoTests(unittest.TestCase):
    def _build_gerador(self, roteiro_path: Path) -> GeradorResumoSessao:
        env = {"PIA_APP_CONTEXT": json.dumps({"url": "http://localhost:8000", "model": "free"})}
        with patch.dict(os.environ, env):
            return GeradorResumoSessao(
                campanha="Campanha Teste",
                narrador="Mestre",
                personagens=["Aria"],
                jogadores=["Ana"],
                ouvintes=["Bia"],
                roteiro_path=str(roteiro_path),
                obj_storage=_DummyStorage(),
            )

    def test_incluir_resumo_aceita_retorno_de_completar_dados(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            roteiro = Path(tmpdir) / "sessao.txt"
            roteiro.write_text("Fala inicial da sessao.", encoding="utf-8")
            gerador = self._build_gerador(roteiro)

            dados = gerador.completar_dados(
                {
                    "nome_sessao": "A Torre",
                    "resumo_rapido": "Resumo curto.",
                    "resumo_completo": "Resumo completo.",
                }
            )
            gerador.incluir_resumo_no_roteiro(dados)

            conteudo = roteiro.read_text(encoding="utf-8")
            self.assertIn("Campanha: Campanha Teste", conteudo)
            self.assertIn("Nome da Sessão: A Torre", conteudo)
            self.assertIn("Fala inicial da sessao.", conteudo)

    def test_incluir_resumo_preserva_campanha_minuscula(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            roteiro = Path(tmpdir) / "sessao.txt"
            roteiro.write_text("Texto.", encoding="utf-8")
            gerador = self._build_gerador(roteiro)

            gerador.incluir_resumo_no_roteiro(
                {
                    "campanha": "Campanha Override",
                    "nome_sessao": "Episodio 2",
                    "resumo_rapido": "Curto.",
                    "resumo_completo": "Longo.",
                }
            )

            conteudo = roteiro.read_text(encoding="utf-8")
            self.assertIn("Campanha: Campanha Override", conteudo)

    def test_incluir_resumo_usa_fallback_self_campanha(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            roteiro = Path(tmpdir) / "sessao.txt"
            roteiro.write_text("Texto.", encoding="utf-8")
            gerador = self._build_gerador(roteiro)

            gerador.incluir_resumo_no_roteiro(
                {
                    "nome_sessao": "Episodio 3",
                    "resumo_rapido": "Curto.",
                    "resumo_completo": "Longo.",
                }
            )

            conteudo = roteiro.read_text(encoding="utf-8")
            self.assertIn("Campanha: Campanha Teste", conteudo)


if __name__ == "__main__":
    unittest.main()
