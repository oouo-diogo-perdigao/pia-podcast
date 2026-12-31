# Worker de áudio do K3s

O Argo CD renderiza este chart com deploymentSpec do GitOps privado. O ambiente de testes acompanha develop e produção acompanha main. O hash dos doze arquivos (incluindo travelrpg.py) atualiza o pod quando muda o código. Mudanças de documentação não reiniciam o worker.

A imagem local fornece Python, FFmpeg, o modelo e as bibliotecas da PIA. Este chart entrega os arquivos em /opt/worker. Não altera a imagem base. O audioEditing.py é uma cópia idêntica do arquivo em podcast_automation e substitui o da imagem. O Whisper carrega na primeira transcrição e é liberado ao fim do trabalho. Credenciais e certificados são montados em tempo de execução.

Antes de promover, valide a fila e o endpoint HTTPS /health. A estratégia Recreate interrompe o worker durante a troca. Não promova com uma sessão ativa.

Quando o narrador tem mais de uma mesa ativa, prepare devolve needs_campaign com a lista de mesas, sem processar o áudio. A PIA pergunta no Discord e chama prepare de novo com recordingMetadata.campaignKey. Uma mesa sem nenhum áudio publicado começa em S01E01.
