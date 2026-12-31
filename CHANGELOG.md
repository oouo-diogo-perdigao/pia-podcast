# Changelog

Todas as alterações relevantes do `pia-podcast` serão documentadas neste arquivo.

## [Unreleased]

### Adicionado
- Suporte ao pipeline TravelRPG (`worker-k3s/travelrpg.py`) com despacho em `prepare` quando `travelrpg` está presente no payload, sem exigir `bucket` nem `campaign_details`.
- Suporte a faixas `.webm`, `.ogg`, `.opus`, `.wav`, `.flac` e `.mp3`, agrupamento por `participantId`, leitura de duração por decodificação FFmpeg, alinhamento por `offsetMs` (`adelay` na mixagem e soma antes de `map_time` na transcrição) e identificação de narrador por `role`.
- Geração dos 7 artefatos (`mp3`, `vtt`, `srt`, `txt`, `resumoJson`, `transcriptJson` v1 e `transcriptHtml` com texto escapado), resumo com `previousTitles` sem S3 e upload em fluxo (`PUT` HTTPS sem redirecionamento, até 3 tentativas).
- Carregamento de `travelrpg.py` por `worker-k3s/resumable.py`, só quando o job traz o bloco `travelrpg`, e inclusão do arquivo no ConfigMap `worker-k3s/templates/worker.yaml`.
- Suporte à flag `travelrpg.transcribe` (`false` para gerar e enviar apenas o MP3 sem carregar Whisper nem LLM, mantendo mixagem, corte de pausas e normalização).

### Corrigido
- Resposta `HTTP/1.1 100 Continue` em `worker-k3s/service.py` para requisições com cabeçalho `Expect: 100-continue`, preservando o fechamento da conexão na resposta final.
