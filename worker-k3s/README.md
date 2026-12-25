# Worker de áudio do K3s

O Argo CD renderiza este chart com deploymentSpec do GitOps privado. O ambiente de testes acompanha develop e produção acompanha main. O hash dos oito arquivos atualiza o pod quando muda o código. Mudanças de documentação não reiniciam o worker.

A imagem local fornece Python, FFmpeg, o modelo e as bibliotecas da PIA. Este chart entrega os arquivos em /opt/worker. Não altera a imagem base. O Whisper carrega na primeira transcrição e é liberado ao fim do trabalho. Credenciais e certificados são montados em tempo de execução.

Antes de promover, valide a fila e o endpoint HTTPS /health. A estratégia Recreate interrompe o worker durante a troca. Não promova com uma sessão ativa.
