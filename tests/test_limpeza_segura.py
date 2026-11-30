import os
import tempfile
import unittest

import limpeza_segura as ls


class LimpezaSeguraTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = self.temp.name
        self.ftp_root_original = ls.FTP_ROOT
        self.rtmp_root_original = ls.RTMP_ROOT
        self.auto_original = ls.LIMITE_AUTOMATICO_BYTES
        self.condominio_original = ls.LIMITE_CONDOMINIO_BYTES
        ls.FTP_ROOT = os.path.join(self.base, "cameras")
        ls.RTMP_ROOT = os.path.join(self.base, "RTMP")
        os.makedirs(ls.FTP_ROOT)
        os.makedirs(ls.RTMP_ROOT)

    def tearDown(self):
        ls.FTP_ROOT = self.ftp_root_original
        ls.RTMP_ROOT = self.rtmp_root_original
        ls.LIMITE_AUTOMATICO_BYTES = self.auto_original
        ls.LIMITE_CONDOMINIO_BYTES = self.condominio_original
        self.temp.cleanup()

    def camera(self, nome="camera_1", **extras):
        dados = {
            "id": f"rtmp:{nome}",
            "tipo": "RTMP",
            "chave": nome,
            "nome": nome,
            "condominio": "Condominio Teste",
            "pasta": os.path.join(ls.RTMP_ROOT, nome),
            "limite_gb": 0,
        }
        dados.update(extras)
        return dados

    def criar_arquivo(self, caminho, tamanho):
        os.makedirs(os.path.dirname(caminho), exist_ok=True)
        with open(caminho, "wb") as arquivo:
            arquivo.truncate(tamanho)

    def test_bloqueia_pasta_raiz(self):
        camera = self.camera(pasta=ls.RTMP_ROOT)
        with self.assertRaises(ls.ErroSeguranca):
            ls.validar_pasta_camera(camera, exigir_existencia=False)

    def test_bloqueia_pasta_de_outra_camera(self):
        camera = self.camera(pasta=os.path.join(ls.RTMP_ROOT, "outra_camera"))
        with self.assertRaises(ls.ErroSeguranca):
            ls.validar_pasta_camera(camera, exigir_existencia=False)

    def test_plano_nunca_inclui_data_mais_recente(self):
        camera = self.camera()
        self.criar_arquivo(os.path.join(camera["pasta"], "2020-01-01", "video.mp4"), 200)
        self.criar_arquivo(os.path.join(camera["pasta"], "2020-01-02", "video.mp4"), 500)

        plano = ls.planejar_limpeza(camera)

        self.assertEqual(plano["status"], "planejada")
        self.assertEqual([item["data"] for item in plano["itens"]], ["2020-01-01"])
        self.assertFalse(plano["atinge_limite"])

    def test_alteracao_depois_da_solicitacao_bloqueia_execucao(self):
        camera = self.camera()
        antigo = os.path.join(camera["pasta"], "2020-01-01", "video.mp4")
        self.criar_arquivo(antigo, 200)
        self.criar_arquivo(os.path.join(camera["pasta"], "2020-01-02", "video.mp4"), 1)
        plano = ls.planejar_limpeza(camera)
        with open(antigo, "ab") as arquivo:
            arquivo.write(b"mudou")

        with self.assertRaises(ls.PlanoAlterado):
            ls.executar_plano(camera, plano)
        self.assertTrue(os.path.exists(antigo))

    def test_acima_do_limite_exige_condominio_exato(self):
        ls.LIMITE_AUTOMATICO_BYTES = 10
        ls.LIMITE_CONDOMINIO_BYTES = 100
        camera = self.camera()
        antigo = os.path.join(camera["pasta"], "2020-01-01", "video.mp4")
        recente = os.path.join(camera["pasta"], "2020-01-02", "video.mp4")
        self.criar_arquivo(antigo, 101)
        self.criar_arquivo(recente, 1)
        estado = os.path.join(self.base, "estado.json")
        plano = ls.planejar_limpeza(camera)
        solicitacao = ls.enfileirar_autorizacao(estado, plano)

        with self.assertRaises(ls.ConfirmacaoInvalida):
            ls.aprovar_autorizacao(estado, solicitacao["id"], camera, "condominio teste")
        self.assertTrue(os.path.exists(antigo))

        resultado = ls.aprovar_autorizacao(
            estado,
            solicitacao["id"],
            camera,
            "Condominio Teste",
        )
        self.assertEqual(resultado["bytes_removidos"], 101)
        self.assertFalse(os.path.exists(antigo))
        self.assertTrue(os.path.exists(recente))


if __name__ == "__main__":
    unittest.main()
