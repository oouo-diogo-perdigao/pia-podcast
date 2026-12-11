# pia-podcast

Serviço Docker com ciclo de vida próprio. O PIA Server grava no Discord e arquiva o ZIP original no Drive. O pia-podcast busca gravações arquivadas das contas habilitadas e executa mixagem, edição, transcrição, resumo, publicação e atualização do RSS. Este repositório contém o worker e todo o seu pipeline de processamento. Basta levar este repositório ao servidor Docker e configurar o acesso ao PIA Server, ao armazenamento e a um endpoint de inferência compatível com OpenAI.

## Implantação

1. Construa e execute o clone atualizado do PIA Server. Configure um token aleatório forte em `PIA_PODCAST_TOKEN` e os IDs das contas permitidas em `PIA_PODCAST_ACCOUNTS` (separados por vírgula). Para identificar a conta, consulte `SELECT id, email FROM pia_server.accounts` no PostgreSQL do servidor.
2. Crie, fora do repositório, um arquivo com o mesmo token e outro com a configuração JSON do worker. Os arquivos precisam ser legíveis pelo UID 10001 no contêiner. Use permissões restritas.
3. Defina `PIA_SERVER_URL` (HTTPS se estiver fora da rede Docker privada), `PIA_PODCAST_TOKEN_FILE` e `PIA_PODCAST_CONFIG_FILE` (caminhos absolutos) e execute:

   ```sh
   docker compose pull
   docker compose up -d --no-build
   ```

Formato do JSON de configuração do worker, com valores ilustrativos:

```json
{
  "inference": {
    "url": "https://inferencia.exemplo",
    "apiKey": "chave-do-provedor",
    "model": "modelo-de-chat",
    "stt_model": "modelo-de-transcricao",
    "max_upload_bytes": 25000000,
    "stt_timeout": 900
  },
  "accounts": {
    "1": {
      "config": {
        "nomes_reais": {},
        "campaign_details": {
          "Narrador": {
            "Campanha": "Nome da campanha",
            "rss_key": "campanha/rss.xml"
          }
        },
        "processing": { "minimum_session_seconds": 1800 }
      },
      "storage": {
        "bucket": "podcasts",
        "endpoint": "https://storage.exemplo",
        "region": "auto",
        "publicUrl": "https://podcasts.exemplo",
        "accessKeyId": "chave-de-acesso",
        "secretAccessKey": "segredo-de-acesso"
      }
    }
  }
}
```

Use a configuração real de campanhas e nomes de participantes do Podcast Automation. O endpoint precisa implementar `/v1/chat/completions` e `/v1/audio/transcriptions`, com segmentos temporais em `verbose_json`. A inferência deve estar disponível independentemente da PIA desktop e do PIA Server.

## Operação

- Acompanhe a sessão em **Gravações** na conta web ou no canal de avisos do bot. Use **Renomear sessão** na conta proprietária. O título informado antes da publicação é usado quando o worker inicia essa etapa. Edições posteriores atualizam o nome exibido no painel, no Discord e nos metadados do Drive.
- A fila inclui gravações já arquivadas das contas autorizadas. Ative somente as contas cujo acervo deve ser processado. O fluxo mantém o ZIP original no Drive e ignora gravações abaixo da duração mínima configurada.
- Mantenha uma instância do PIA Server por volume de gravações e um contêiner do worker com volume persistente. Falhas entram em nova tentativa após cinco minutos e preservam o trabalho intermediário. Consulte o log do serviço para o código de falha.


## Imagens do GitHub

Um push em `main` executa os testes e publica para Linux amd64 e arm64 em
`ghcr.io/oouo-diogo-perdigao/pia-podcast:main`. A retenção mantém a publicação
mais recente de cada um dos últimos cinco dias com publicação, pelo horário
de São Paulo. Tags externas ao pipeline e manifestos auxiliares do Docker são
preservados. O GitHub Actions precisa de acesso administrativo ao pacote para
remover versões antigas. Para compilar a partir do código local, use
`docker compose up -d --build`.
